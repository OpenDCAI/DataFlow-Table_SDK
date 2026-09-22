"""Frozen historical-error sample and opt-in single-trial local-execution probe."""

from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import subprocess
import urllib.error
import urllib.request

from tableflow_bench.analysis.common import load_jsonl, write_jsonl
from tableflow_bench.analysis.evaluation import EVALUATION_PROTOCOL
from tableflow_bench.analysis.preflight import ApiConfig, api_config_from_env
from tableflow_bench.analysis.runner import run
from tableflow_bench.analysis.scorer import SCORING_VERSION, aggregate


REPO = Path(__file__).resolve().parents[3]
MODEL = "claude-sonnet-5"


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def select_errors(rows, size=50, seed=20260922):
    grouped = defaultdict(list)
    for row in rows:
        grouped[str(row["task_id"])].append(row)
    candidates = [task_id for task_id, trials in grouped.items()
                  if len(trials) == 3 and {r["trial_index"] for r in trials} == {1, 2, 3}
                  and all(r.get("valid_trial") is not False and not r.get("failure_type")
                          and r.get("score_status") == "scored" and r.get("exact_match") == 0 for r in trials)]
    if len(candidates) < size:
        raise ValueError(f"only {len(candidates)} eligible historical errors; need {size}")
    selected = sorted(candidates, key=lambda task_id: hashlib.sha256(f"{seed}:{task_id}".encode()).hexdigest())[:size]
    return selected, len(candidates)


def prepare(source: Path, output: Path, size=50, seed=20260922):
    files = {agent: source / "analysis" / "dabench" / agent / MODEL / "results.jsonl"
             for agent in ("our", "claude", "codex")}
    rows = {agent: load_jsonl(path) for agent, path in files.items()}
    for agent_rows in rows.values():
        if not agent_rows or any(r.get("scoring_version") != SCORING_VERSION or r.get("evaluation_protocol") != EVALUATION_PROTOCOL
                                 or r.get("model") != MODEL for r in agent_rows):
            raise ValueError("historical baselines must use the current scorer/protocol and the same model")
    selected, candidate_count = select_errors(rows["our"], size, seed)
    baselines = {agent: [r for r in agent_rows if str(r["task_id"]) in selected] for agent, agent_rows in rows.items()}
    for agent, agent_rows in baselines.items():
        pairs = {(str(r["task_id"]), r["trial_index"]) for r in agent_rows}
        if len(agent_rows) != size * 3 or pairs != {(task_id, trial) for task_id in selected for trial in (1, 2, 3)}:
            raise ValueError(f"incomplete/duplicate historical baseline: {agent}")
        if any(r.get("valid_trial") is False or r.get("score_status") != "scored" for r in agent_rows):
            raise ValueError(f"invalid/unscorable historical baseline: {agent}")
    manifest = {
        "model": MODEL, "sample_size": size, "trials": 1, "concurrency": 50, "seed": seed,
        "selection": "Our Sonnet wrong in all three historical valid scored trials, no runtime failures; SHA256(seed:task_id) ranking",
        "candidate_count": candidate_count, "selected_ids": selected,
        "source": str(source.resolve()), "source_hashes": {agent: digest(path) for agent, path in files.items()},
        "scoring_version": SCORING_VERSION, "evaluation_protocol": EVALUATION_PROTOCOL,
        "execution_backend": "local", "security_isolation": False,
        "execution_timeout_s": 60, "execution_max_calls_per_attempt": 3,
        "route_budgets": "unchanged", "max_turns_outer": 26,
        "limitations": ["selected historical-error subset, not full benchmark accuracy",
                       "single new trial, no repeatability estimate", "historical baselines are not contemporaneous",
                       "other SDK repairs since historical runs confound execution-only attribution"],
    }
    path = output / "sample_manifest.json"
    sample_path = output / "selected_tasks.jsonl"
    expected_sample = [{"id": task_id} for task_id in selected]
    if path.exists():
        if json.loads(path.read_text()) != manifest or load_jsonl(sample_path) != expected_sample:
            raise ValueError("existing frozen sample differs; use a new output directory")
        return manifest, baselines
    output.mkdir(parents=True, exist_ok=False)
    write_jsonl(sample_path, expected_sample)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    for agent, agent_rows in baselines.items():
        write_jsonl(output / f"historical_{agent}.jsonl", agent_rows)
    return manifest, baselines


def preflight(api=None, wire_model=MODEL):
    api = api or api_config_from_env()
    payload = {"model": wire_model, "messages": [{"role": "user", "content": "Reply OK."}], "max_tokens": 32}
    request = urllib.request.Request(api.openai_base_url + "/chat/completions", data=json.dumps(payload).encode(),
                                    headers={"Authorization": f"Bearer {api.key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            data = json.load(response)
            choices = data.get("choices") or []
            ready = bool(choices and choices[0].get("message", {}).get("content")) and not data.get("error")
            return {"ready": ready, "status": response.status, "model": MODEL, "wire_model": wire_model,
                    "returned_model": data.get("model"), "usage": data.get("usage")}
    except urllib.error.HTTPError as exc:
        return {"ready": False, "status": exc.code, "model": MODEL, "wire_model": wire_model,
                "error": "API preflight HTTP error; no batch launched"}
    except (OSError, ValueError) as exc:
        return {"ready": False, "model": MODEL, "wire_model": wire_model, "error_type": type(exc).__name__}


def choose_gateway(output):
    """Select once per run, never silently mix gateways in an existing result set."""
    previous_path = output / "gateway_manifest.json"
    previous = json.loads(previous_path.read_text()) if previous_path.exists() else None
    probes = []
    for name, url_var, key_var, wire_model in (
        ("zcloud", "ZCLOUD_API_URL", "ZCLOUD_API_KEY", MODEL),
        ("oneapi", "ONEAPI_API_URL", "OPENAI_API_KEY", "Claude Sonnet 5"),
    ):
        if previous and previous["gateway"] != name:
            continue
        url, key = os.environ.get(url_var, "").strip().rstrip("/"), os.environ.get(key_var, "").strip()
        if url.endswith("/chat/completions"):
            url = url[:-len("/chat/completions")]
        if not url or not key:
            probes.append({"gateway": name, "ready": False, "error": "missing environment variables"})
            continue
        api = ApiConfig(url, key, MODEL)
        probe = {"gateway": name, **preflight(api, wire_model)}
        probes.append(probe)
        if not probe["ready"]:
            continue
        identity = {"gateway": name, "url_env": url_var, "key_env": key_var,
                    "base_url_sha256": hashlib.sha256(api.openai_base_url.encode()).hexdigest(),
                    "canonical_model": MODEL, "wire_model": wire_model}
        if previous and identity != previous:
            raise ValueError("gateway changed since launch; use a new output directory")
        previous_path.write_text(json.dumps(identity, indent=2), encoding="utf-8")
        (output / "api_preflight.json").write_text(json.dumps({"ready": True, "probes": probes}, indent=2), encoding="utf-8")
        os.environ.update({"TABLE_API_URL": api.openai_base_url, "TABLE_API_KEY": key,
                           "TABLEFLOW_PROXY_OPENAI_API_BASE": api.openai_base_url,
                           "TABLEFLOW_PROXY_OPENAI_API_KEY": key, "OPENAI_TARGET_MODEL": wire_model})
        print(json.dumps({"gateway": name, "wire_model": wire_model, "ready": True}), flush=True)
        return identity
    (output / "api_preflight.json").write_text(json.dumps({"ready": False, "probes": probes}, indent=2), encoding="utf-8")
    raise RuntimeError("no authorized gateway passed readiness; no batch launched")


def summarize(output, baselines):
    result_path = output / "analysis" / "dabench" / "our" / MODEL / "results.jsonl"
    new_rows = load_jsonl(result_path) if result_path.exists() else []
    expected = {str(row["task_id"]) for row in baselines["our"]}
    pairs = {(str(row["task_id"]), row["trial_index"]) for row in new_rows}
    if len(pairs) != len(new_rows) or any(task_id not in expected or trial != 1 for task_id, trial in pairs):
        raise ValueError("unexpected/duplicate new task trials")
    historical = {}
    for agent, rows in baselines.items():
        by_trial = [aggregate([r for r in rows if r["trial_index"] == trial]) for trial in (1, 2, 3)]
        historical[agent] = {"aggregate": aggregate(rows), "trials": by_trial,
                             "accuracy_range": max(r["accuracy"] for r in by_trial) - min(r["accuracy"] for r in by_trial)}
    complete = len(new_rows) == len(expected)
    summary = {"new_trials": len(new_rows), "expected_trials": len(expected), "complete": complete,
               "historical": historical, "our_new": aggregate(new_rows) if new_rows else None}
    gateway_path = output / "gateway_manifest.json"
    if gateway_path.exists():
        summary["gateway"] = json.loads(gateway_path.read_text())
    if complete:
        score = summary["our_new"]["accuracy"]
        summary["exceeds_historical_mean"] = {agent: score > historical[agent]["aggregate"]["accuracy"] for agent in ("claude", "codex")}
        summary["exceeds_historical_best_trial"] = {agent: score > max(r["accuracy"] for r in historical[agent]["trials"]) for agent in ("claude", "codex")}
    manifests = list((output / "analysis").glob("**/executions/**/manifest.json"))
    outcomes = list((output / "analysis").glob("**/executions/**/outcome.json"))
    summary["python_execution_calls"] = len(manifests)
    summary["python_execution_successes"] = sum(json.loads(p.read_text()).get("ok") is True for p in outcomes)
    (output / "comparison.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    text = ["## DABench Code Execution Probe", "", f"Model: `{MODEL}`. New trials: {len(new_rows)}/{len(expected)}; concurrency: 50.", "",
            "Frozen subset: Our was wrong in all three historical trials; runtime failures excluded. Selection did not use competitor scores.", "",
            "| Agent | Trials per task | Exact accuracy | Field accuracy | Mean latency (s) | Cost/trial (USD) |",
            "|---|---:|---:|---:|---:|---:|"]
    for name, metrics, trials in [(f"{agent} historical", values["aggregate"], 3) for agent, values in historical.items()] + ([('Our local execution', summary['our_new'], 1)] if new_rows else []):
        text.append(f"| {name} | {trials} | {metrics['accuracy']:.2%} | {metrics['answer_accuracy']:.2%} | {(metrics['latency_ms_mean'] or 0)/1000:.2f} | {metrics['cost_usd']/metrics['tasks']:.6f} |")
    text += ["", "Historical accuracy by trial:", ""]
    for agent, values in historical.items():
        text.append(f"- {agent}: " + ", ".join(f"{r['accuracy']:.2%}" for r in values["trials"]) + f"; range {values['accuracy_range']:.2%}.")
    text += ["", "New run has one trial per task: no three-run mean/range or stability claim. Partial results are not compared to full historical subsets.", "",
             "These are historical-error subset results, not full DABench rankings. Historical baselines are non-contemporaneous; other SDK repairs confound causal attribution to Python execution alone.", "",
             "Local execution is opt-in and NOT a security sandbox. Host files/network remain accessible. Environment filtering and resource limits are safeguards, not isolation.", "",
             f"Python calls recorded: {summary['python_execution_calls']}; successful: {summary['python_execution_successes']}.", "",
             "Exact accuracy = fully correct scored tasks / scored trials; field accuracy = mean per-task matched-answer fraction. Latency uses completed SDK trials. Cost/trial = recorded valid-trial API cost / valid trials; API-failed attempts and preflight usage must be reported separately."]
    if not new_rows:
        text += ["", "Status: no new model evaluation result. Inspect api_preflight.json for readiness."]
    if "gateway" in summary:
        text += ["", f"Gateway: {summary['gateway']['gateway']}; API model: `{summary['gateway']['wire_model']}`.",
                 "Gateway routing differs from historical baselines; matching model labels do not establish identical backend versions. Reported costs use the historical comparison rate card, not verified new-gateway billing."]
    (output / "report.md").write_text("\n".join(text) + "\n", encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=REPO / "runs/analysis-rescore-v2-20260921-final")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run", action="store_true", help="explicitly authorize local execution and model API calls")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--gateway", choices=("table", "auto"), default="table",
                        help="auto prefers ZCLOUD, falling back to ONEAPI before launch")
    args = parser.parse_args()
    args.output = args.output.resolve()
    manifest, baselines = prepare(args.source, args.output)
    summarize(args.output, baselines)
    if args.run:
        if args.gateway == "auto":
            choose_gateway(args.output)
        else:
            if (args.output / "gateway_manifest.json").exists():
                raise ValueError("use --gateway auto to retain the recorded gateway")
            readiness = preflight()
            (args.output / "api_preflight.json").write_text(json.dumps(readiness, indent=2), encoding="utf-8")
            if not readiness["ready"]:
                print(json.dumps(readiness), flush=True)
                raise SystemExit(2)
        os.environ["INSIGHT_EXECUTION_BACKEND"] = "local"
        os.environ["TABLE_ANALYSIS_MAX_TURNS"] = "26"
        tracked = subprocess.check_output(["git", "ls-files", "src/tableflow/analysis", "packages/tableflow-bench"], cwd=REPO, text=True).splitlines()
        files = [p for p in tracked if (REPO / p).is_file() and p.endswith(".py")]
        files += [str(p.relative_to(REPO)) for p in (REPO / "src/tableflow/analysis").rglob("*.py") if str(p.relative_to(REPO)) not in files]
        code = {"head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip(),
                "files": {p: digest(REPO / p) for p in files}, "script_sha256": digest(__file__)}
        code_path = args.output / "code_manifest.json"
        if code_path.exists() and json.loads(code_path.read_text()) != code:
            raise ValueError("code changed since launch; use a new output directory")
        code_path.write_text(json.dumps(code, indent=2), encoding="utf-8")
        try:
            run(argparse.Namespace(agent="our", benchmark="dabench", model=MODEL,
                                   data_root=str(REPO / "packages/tableflow-bench/analysis/data/raw"),
                                   output_root=str(args.output / "analysis"), sample_size=None,
                                   task_ids_from_sample=str(args.output / "selected_tasks.jsonl"), seed=manifest["seed"],
                                   concurrency=50, trials=1, max_api_attempts=3, resume=args.resume))
        finally:
            summary = summarize(args.output, baselines)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(json.dumps({"sample_size": 50, "candidate_count": manifest["candidate_count"], "output": str(args.output)}))


if __name__ == "__main__":
    main()
