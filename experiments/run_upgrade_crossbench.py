"""Bounded fresh paired checks; no task retries or historical answer unions."""

import argparse
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
MODEL = "claude-sonnet-5"


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    temporary.replace(path)


def load(name, path):
    if name == "upgrade_spider_trial":
        from importlib import import_module
        sys.path.insert(0, str(Path(path).parent))
        return import_module(Path(path).stem)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def credentials():
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / "config.local.py"))
    import requests
    original = requests.Session.__init__
    def direct(session, *args, **kwargs):
        original(session, *args, **kwargs)
        session.trust_env = False
    requests.Session.__init__ = direct


def prepare(output):
    output.mkdir(parents=True, exist_ok=False)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    for name in ("extraction", "core"):
        shutil.copytree(ROOT / "src/tableflow" / name, output / "source/tableflow" / name, ignore=ignore)
    shutil.copytree(ROOT / "packages/tableflow-bench/extraction/src/extraction", output / "harness/extraction", ignore=ignore)
    runtime = output / "runtime"
    runtime.mkdir()
    scripts = ROOT / "packages/tableflow-bench/extraction/scripts"
    for name in ("run_extraction_baseline.py", "run_spider2_module_trial.py", "run_spider2_module_paired.py"):
        shutil.copy2(scripts / name, runtime / name)
    for name in ("worklist_first_generator.py", "public_model_worklist.py"):
        shutil.copy2(ROOT / "experiments/spider33" / name, runtime / name)
    shutil.copy2(__file__, runtime / "campaign.py")
    archived = ROOT / "runs/extraction_goal52_20261019/relational_grain60/run_config.json"
    if archived.exists():
        tasks = read(archived)["tasks"]
    else:
        # A clean checkout has no ignored historical runs. Keep only public IDs.
        from stable_development_cohort import task_ids
        tasks = task_ids()
    assert len(tasks) == 60 and len(set(tasks)) == 60
    jobs = []
    for kind, selected in (("light", tasks), ("spider", ["activity001", "airport001", "f1001", "movie_recomm001"])):
        for index, identity in enumerate(selected):
            for arm in (("legacy", "adaptive_evidence") if index % 2 == 0 else ("adaptive_evidence", "legacy")):
                jobs.append({"kind": kind, "task": identity, "arm": arm,
                             "id": kind + "__" + identity.replace("/", "__") + "__" + arm})
    prior = ROOT / "runs/upgrade_crossbench_20261029_r2"
    continuation = int(output.name.rsplit("_r", 1)[-1]) >= 4
    if continuation:
        started = set()
        for job in jobs:
            folders = ([prior / "jobs" / job["id"]] if job["kind"] == "light" else [
                ROOT / "runs/upgrade_spider_20261029_r3" / (job["task"] + "__" + job["arm"]) / "paid"])
            if any(any(file.stat().st_size for file in (folder / "attempt-starts").glob("*.jsonl")) for folder in folders):
                started.add(job["id"])
        jobs = [job for job in jobs if job["id"] not in started]
    manifest = {"model": MODEL, "jobs": jobs, "light_tasks": tasks,
        "spider_tasks": ["activity001", "airport001", "f1001", "movie_recomm001"],
        "spider_selection": "Two ordinary tasks plus calculation/regex mechanism tasks; diagnostic, not representative accuracy",
        "workers_per_kind": 2, "maximum_workers_total": 4, "actual_model_call_limit_per_job": 20,
        "observed_account_stop_usd": 5, "account_reserve_usd": 50,
        "automatic_retry": False, "historical_answers_merged": False,
        "bird_state": "awaiting_route_clarification_no_model_dispatch", "prior_started_jobs_not_retried": continuation,
        "comparison": "Same current source and common profile; upgrade policy off/on. Not historical52 versus a different gateway.",
        "light_data_sha256": {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                              for path in (ROOT / "packages/tableflow-bench/extraction/data/hdrbench_baseline15").rglob("*")
                              if path.is_file()},
        "source_sha256": {file.relative_to(output).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
                           for directory in (output / "source", output / "harness", runtime)
                           for file in directory.rglob("*.py")}}
    write(output / "manifest.json", manifest)
    return manifest


def worker(output, identity, phase):
    manifest = read(output / "manifest.json")
    if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != manifest["source_sha256"]["runtime/campaign.py"]:
        raise ValueError("Worker changed after experiment freeze")
    job = next(job for job in manifest["jobs"] if job["id"] == identity)
    for name, expected in manifest["source_sha256"].items():
        if hashlib.sha256((output / name).read_bytes()).hexdigest() != expected:
            raise ValueError("Frozen source changed before dispatch")
    source, runtime = output / "source", output / "runtime"
    sys.path.insert(0, str(output / "harness"))
    scripts = ROOT / "packages/tableflow-bench/extraction/scripts"
    folder = output / "jobs" / identity
    folder.mkdir(parents=True, exist_ok=True)
    if job["kind"] == "light" and phase == "preflight":
        journal = load("upgrade_light_preflight", runtime / "run_extraction_baseline.py")
        journal.activate_source_root(str(source))
        from tableflow.extraction import ExtractionEntry
        from tableflow_bench.extraction.hdrbench import load_case, build_datasource_specs
        case_id, level = job["task"].split("/")
        case = load_case(ROOT / "packages/tableflow-bench/extraction/data/hdrbench_baseline15" / case_id / "variants/A", level)
        entry = ExtractionEntry(model_name=MODEL, fast_model_name=MODEL, repair_policy_mode=job["arm"],
            fast_api_base="http://offline.invalid/v1", fast_api_key="offline")
        write(folder / "preflight/preflight.json", {"ready_for_model": bool(build_datasource_specs(case)),
            "model_calls": 0, "policy": entry.config.repair_policy_mode})
        return
    if job["kind"] == "spider":
        trial = load("upgrade_spider_trial", scripts / "run_spider2_module_trial.py")
        sys.path.insert(0, str(output / "harness"))
        sys.path.insert(0, str(runtime))
        original_factory = trial.configured_generator
        def factory(args, source, **kwargs):
            generator = original_factory(args, source, **kwargs)
            generator.module_repair_policy_mode = job["arm"]
            generator.runtime_metadata["upgrade_campaign_policy"] = job["arm"]
            return generator
        trial.configured_generator = factory
        destination = folder / ("preflight" if phase == "preflight" else "paid")
        sys.argv = [str(scripts / "run_spider2_module_trial.py"),
            "--root", str(ROOT / "external/spider2-upstream/spider2-dbt"), "--source-root", str(source),
            "--output", str(destination), "--profile", "enhanced", "--task-id", job["task"],
            "--model", MODEL, "--dbt-executable", str(ROOT / ".venv-spider-dbt/Scripts/dbt.exe"),
            "--max-model-steps", "20", "--module-max-output-tokens", "8192",
            "--module-quality-preset", "profile", "--module-generation-mode", "contract_first",
            "--module-project-strategy", "public_worklist_first", "--module-context-mode", "prefix",
            "--module-provided-relation-mode", "initial_snapshot", "--provided-completion-mode", "all_missing",
            "--scorer-timeout-seconds", "360", "--project-request-timeout-seconds", "90"]
        if phase == "preflight":
            sys.argv.append("--preflight")
        else:
            credentials()
            sys.argv.extend(["--preflight-proof", str(folder / "preflight/preflight.json")])
        trial.main()
        if phase == "paid":
            summary = read(destination / "summary.json")
            record = summary["record"]
            valid = (not summary.get("unknown_usage") and not summary.get("errors")
                     and record.get("error_class") != "infra_failure" and not summary["score"].get("scorer_error")
                     and not any(row.get("error") for row in summary["score"].get("rows", [])))
            write(folder / "outcome.json", {**job, "valid": valid, "correct": summary["score"].get("correct") == 1,
                "submitted": summary["score"].get("submitted", 0), "summary": str(destination / "summary.json")})
        return
    credentials()
    journal = load("upgrade_light_journal", runtime / "run_extraction_baseline.py")
    journal.activate_source_root(str(source))
    os.environ.update(EXTRACTION_DEV_CAPTURE_REQUESTS="1", EXTRACTION_DEV_CAPTURE_COMPLETIONS="1")
    journal.initialize(MODEL, str(folder), "format_adaptive", stop_on_transport_error=True)
    journal._task_key = identity
    trial = load("upgrade_light_budget", runtime / "run_spider2_module_trial.py")
    budget = trial.install_budget(20, SimpleNamespace(runtime_metadata={}), folder)
    from tableflow.extraction import ExtractionEntry
    from tableflow_bench.extraction.hdrbench import load_case, build_datasource_specs, compare_result
    case_id, level = job["task"].split("/")
    case = load_case(ROOT / "packages/tableflow-bench/extraction/data/hdrbench_baseline15" / case_id / "variants/A", level)
    entry = ExtractionEntry(model_name=MODEL, fast_model_name=MODEL, settings_path=None, pipeline_mode="hybrid",
        fast_context_mode="format_adaptive", fast_column_alignment=True, fast_role_bridge=True,
        fast_singular_grain=True, fast_descriptive_binding=True, repair_policy_mode=job["arm"],
        repair_max_evidence_calls=2, repair_max_submissions=2,
        fast_api_base=os.environ["BIRD_API_BASE"], fast_api_key=os.environ["BIRD_API_KEY"])
    started = time.monotonic()
    result = entry.extract(question=case["question"], datasource_specs=build_datasource_specs(case),
                           required_columns=case["deliverable_spec"].get("required_columns") or [])
    score = compare_result((result.get("query_result_data") or {}).get("data") or [], case["gold_csv"], case["deliverable_spec"])
    write(folder / "product_result.json", result)
    receipts = [json.loads(line) for file in (folder / "usage-ledger").glob("*.jsonl")
                for line in file.read_text(encoding="utf-8").splitlines() if line.strip()]
    write(folder / "outcome.json", {**job, "correct": bool(result.get("success") and score["match"]),
        "valid": bool(receipts) and all(row.get("http_status") == 200 and row.get("usage_known") for row in receipts)
                 and not (folder / "stop-requested").exists(),
        "execution_success": bool(result.get("success")), "score": score, "calls": budget["used"],
        "seconds": time.monotonic() - started, "escalated": (result.get("hybrid_metrics") or {}).get("escalated")})


def controller(output):
    manifest = prepare(output)
    if shutil.disk_usage(ROOT).free < 8 * 1024**3:
        raise ValueError("Less than8GiB free; no paid task dispatched")
    credentials()
    quota = load("upgrade_campaign_quota", ROOT / "packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py")
    for attempt in range(3):
        try:
            current = quota.quota_snapshot(os.environ["BIRD_API_BASE"], os.environ["BIRD_API_KEY"])
            break
        except Exception as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            delay = max(120, int(response.headers.get("retry-after", "120"))) if response is not None else 120
            write(output / "progress.json", {"state": "waiting_initial_quota", "http_status": status,
                "retry_after_seconds": delay, "model_calls_dispatched": 0, "attempt": attempt + 1})
            if status not in {429, 500, 502, 503, 504, None} or attempt == 2 or delay > 600:
                raise
            time.sleep(delay + 1)
    initial = (read(ROOT / "runs/upgrade_crossbench_20261029_r2/initial_quota.json")
               if int(output.name.rsplit("_r", 1)[-1]) >= 4 else current)
    write(output / "initial_quota.json", initial)
    if initial["total_available"] < 25000000:
        raise ValueError("Account reserve reached")
    pending = list(manifest["jobs"])
    active, finished = [], []
    latest, checked, stopped = current, time.monotonic(), None
    quota_paused, quota_failures = False, 0
    quota_interval = 120
    try:
        while pending or active:
            if time.monotonic() - checked > quota_interval:
                try:
                    latest = quota.quota_snapshot(os.environ["BIRD_API_BASE"], os.environ["BIRD_API_KEY"])
                    quota_paused, quota_failures = False, 0
                    quota_interval = 120
                except Exception as exc:
                    quota_paused, quota_failures = True, quota_failures + 1
                    response = getattr(exc, "response", None)
                    quota_interval = max(120, int(response.headers.get("retry-after", "120"))) if response is not None else 120
                    write(output / "quota_read_error.json", {"error_type": type(exc).__name__,
                        "http_status": getattr(getattr(exc, "response", None), "status_code", None),
                        "in_flight_cancelled": False, "new_dispatch_paused": True})
                    if quota_failures >= 3:
                        stopped = "quota_unverified_after_three_spaced_reads"
                checked = time.monotonic()
                if initial["total_available"] - latest["total_available"] >= 2500000:
                    stopped = "observed_usd5_stop"
                if latest["total_available"] < 25000000:
                    stopped = "account_reserve"
            if stopped or (output / "stop-requested").exists():
                stopped = stopped or "external_stop"
                if stopped not in {"quota_unverified_after_three_spaced_reads"}:
                    for item in active:
                        folder = output / "jobs" / item["job"]["id"]
                        write((folder / "paid" if item["job"]["kind"] == "spider" else folder) / "stop-requested", {"reason": stopped})
                pending.clear()
            for kind in ("light", "spider"):
                while not stopped and not quota_paused and sum(item["job"]["kind"] == kind for item in active) < 2:
                    job = next((job for job in pending if job["kind"] == kind), None)
                    if job is None:
                        break
                    pending.remove(job)
                    folder = output / "jobs" / job["id"]
                    phase = job.pop("next_phase", "preflight")
                    folder.mkdir(parents=True, exist_ok=True)
                    log = (folder / (phase + ".log")).open("wb")
                    command = [sys.executable, str(ROOT / "experiments/run_upgrade_crossbench.py"), "worker",
                               "--output", str(output), "--job", job["id"], "--phase", phase]
                    process = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                    active.append({"job": job, "phase": phase, "process": process, "log": log, "started": time.monotonic()})
            for item in list(active):
                process, job = item["process"], item["job"]
                if process.poll() is None and time.monotonic() - item["started"] > 1800:
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
                if process.poll() is None:
                    continue
                item["log"].close()
                active.remove(item)
                folder = output / "jobs" / job["id"]
                proof = folder / "preflight/preflight.json"
                if item["phase"] == "preflight" and process.returncode == 0 and proof.exists() and read(proof).get("ready_for_model"):
                    pending.insert(0, {**job, "next_phase": "paid"})
                    continue
                outcome = folder / "outcome.json"
                row = read(outcome) if outcome.exists() else {**job, "valid": False, "correct": False,
                    "failure": "worker_or_preflight_failed", "returncode": process.returncode, "phase": item["phase"]}
                finished.append(row)
                write(output / "finished.json", finished)
                if item["phase"] == "paid" and not row["valid"]:
                    stopped = "paid_infrastructure_or_accounting_failure"
                print(json.dumps({"done": len(finished), "kind": job["kind"], "task": job["task"],
                                  "arm": job["arm"], "valid": row["valid"], "correct": row["correct"]}), flush=True)
            progress = {"state": "stopping" if stopped else "quota_paused" if quota_paused else "running", "stop_reason": stopped,
                "completed": len(finished), "planned": len(manifest["jobs"]),
                "active": [{"job": item["job"], "phase": item["phase"], "pid": item["process"].pid} for item in active],
                "observed_account_delta_usd": (initial["total_available"] - latest["total_available"]) / 500000,
                "balance_usd": latest["total_available"] / 500000, "updated_utc": datetime.now(timezone.utc).isoformat()}
            write(output / "progress.json", progress)
            time.sleep(1)
    finally:
        try:
            latest = quota.quota_snapshot(os.environ["BIRD_API_BASE"], os.environ["BIRD_API_KEY"])
        except Exception:
            pass
        write(output / "closed.json", {"completed": len(finished), "planned": len(manifest["jobs"]),
            "stop_reason": stopped, "initial_quota": initial, "last_quota": latest,
            "observed_account_delta_usd": (initial["total_available"] - latest["total_available"]) / 500000,
            "outcomes": finished})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["run", "worker"])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--job")
    parser.add_argument("--phase", choices=["preflight", "paid"], default="paid")
    args = parser.parse_args()
    if args.command == "run":
        controller(args.output.resolve())
    else:
        worker(args.output.resolve(), args.job, args.phase)
