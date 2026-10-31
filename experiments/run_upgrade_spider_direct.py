"""Official CLI entrypoint for Windows spawn; shared campaign spend stop."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from run_upgrade_crossbench import ROOT, credentials, read, write


def main():
    shared = ROOT / "runs/upgrade_crossbench_20261029_r2"
    output = ROOT / "runs/upgrade_spider_20261029_r3"
    output.mkdir(exist_ok=False)
    credentials()
    os.environ["NO_PROXY"] = ",".join(filter(None, [os.environ.get("NO_PROXY", ""), "127.0.0.1", "localhost", "39.96.222.203"]))
    script = ROOT / "packages/tableflow-bench/extraction/scripts/run_spider2_module_trial.py"
    spec = importlib.util.spec_from_file_location("spider_direct_quota", script.with_name("run_spider2_module_paired.py"))
    quota = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(quota)
    tasks = ["activity001", "airport001", "f1001", "movie_recomm001"]
    jobs = [{"task": task, "arm": arm, "phase": "preflight"} for task in tasks for arm in ("legacy", "adaptive_evidence")]
    write(output / "plan.json", {"tasks": tasks, "arms": ["legacy", "adaptive_evidence"],
        "shared_cost_window": str(shared / "initial_quota.json"), "observed_combined_stop_usd": 5,
        "source_root": str(shared / "source"), "model_steps": 20, "workers": 2,
        "automatic_model_retry": False, "selection": "Diagnostic mechanism subset, not representative accuracy"})
    active, finished, stopped = [], [], None
    initial = read(shared / "initial_quota.json")
    latest, checked = initial, 0
    while jobs or active:
        if time.monotonic() - checked > 30:
            try:
                latest = quota.quota_snapshot(os.environ["BIRD_API_BASE"], os.environ["BIRD_API_KEY"])
            except Exception as exc:
                stopped = "quota_unverified_" + type(exc).__name__
            checked = time.monotonic()
            if initial["total_available"] - latest["total_available"] >= 2500000:
                stopped = "shared_observed_usd5_stop"
        if (shared / "stop-requested").exists() or (output / "stop-requested").exists():
            stopped = stopped or "external_stop"
        if stopped:
            jobs.clear()
            write(shared / "stop-requested", {"reason": stopped})
            for item in active:
                write(item["folder"] / "stop-requested", {"reason": stopped})
        while not stopped and jobs and len(active) < 2:
            job = jobs.pop(0)
            folder = output / (job["task"] + "__" + job["arm"]) / job["phase"]
            folder.mkdir(parents=True, exist_ok=True)
            command = [sys.executable, str(script), "--root", str(ROOT / "external/spider2-upstream/spider2-dbt"),
                "--source-root", str(shared / "source"), "--output", str(folder), "--profile", "enhanced",
                "--task-id", job["task"], "--dbt-executable", str(ROOT / ".venv-spider-dbt/Scripts/dbt.exe"),
                "--module-repair-policy-mode", job["arm"], "--max-model-steps", "20",
                "--module-generation-mode", "contract_first", "--module-project-strategy", "public_worklist_first",
                "--module-provided-relation-mode", "initial_snapshot", "--provided-completion-mode", "all_missing",
                "--scorer-timeout-seconds", "360"]
            if job["phase"] == "preflight":
                command.append("--preflight")
            else:
                command += ["--preflight-proof", str(folder.parent / "preflight/preflight.json")]
            log = (folder.parent / (job["phase"] + ".log")).open("wb")
            process = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            active.append({"job": job, "folder": folder, "process": process, "log": log, "started": time.monotonic()})
        for item in list(active):
            process, job, folder = item["process"], item["job"], item["folder"]
            if process.poll() is None and time.monotonic() - item["started"] > 1800:
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
            if process.poll() is None:
                continue
            item["log"].close()
            active.remove(item)
            if job["phase"] == "preflight" and process.returncode == 0 and (folder / "preflight.json").exists() and read(folder / "preflight.json").get("ready_for_model"):
                jobs.insert(0, {**job, "phase": "paid"})
            else:
                record = {**job, "returncode": process.returncode, "folder": str(folder)}
                if (folder / "summary.json").exists():
                    summary = read(folder / "summary.json")
                    record.update(score=summary["score"], requests=summary["requests"], errors=summary["errors"], unknown=summary["unknown_usage"])
                    if summary["errors"] or summary["unknown_usage"]:
                        stopped = "paid_transport_failure_no_retry"
                elif job["phase"] == "paid":
                    stopped = "paid_worker_failure_no_retry"
                finished.append(record)
                write(output / "finished.json", finished)
                print(json.dumps(record), flush=True)
        write(output / "progress.json", {"state": "stopping" if stopped else "running", "stop_reason": stopped,
            "active": [{"job": item["job"], "pid": item["process"].pid} for item in active], "finished": finished,
            "observed_shared_cost_usd": (initial["total_available"] - latest["total_available"]) / 500000})
        time.sleep(1)
    write(output / "closed.json", {"state": "stopped" if stopped else "completed", "stop_reason": stopped, "finished": finished})


if __name__ == "__main__":
    main()
