"""TableFlow harness (ours): run the DataFlowSystem router on a DataSpace task.

The system is used through its public entry (`DataFlowSystem.run`) exactly as a
product caller would: natural-language task + input paths. The router decides
which stages to invoke. We then locate the produced tabular artifact and copy
it out as prediction.csv.

Env for the gateway: DF_API_URL/DF_API_KEY/DF_MODEL are consumed by
tableflow.core.config (the unified resolver added in the architecture
unification), which also feeds Claude-CLI subprocesses spawned by stages.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

from ..config import (
    GATEWAY_API_KEY,
    GATEWAY_BASE_URL,
    MODEL_NAME,
    REPO_ROOT,
    TASK_TIMEOUT_SEC,
)
from ..task_sampling import TaskPaths, build_task_prompt
from .base import HarnessResult, InfraFailure

_SRC = str(REPO_ROOT / "src")
_PIPELINE_ROOT = REPO_ROOT / "packages" / "tableflow-bench" / "pipeline"


def _stage_time_breakdown(result: dict) -> tuple[float, float]:
    """Extract (retry_sec, productive_sec) from stage latency data when present."""
    retry_sec = 0.0
    for key in ("latency_breakdown", "latency"):
        block = result.get(key) if isinstance(result, dict) else None
        if isinstance(block, dict):
            retry_sec += float(block.get("api_retry_sec") or block.get("retry_sec") or 0.0)
    return retry_sec, 0.0


class TableFlowHarness:
    system = "ours"

    def __init__(self) -> None:
        # In proxy mode, start the local OpenAI→Anthropic proxy ONCE for the
        # whole batch (here, in the long-lived harness process) instead of
        # inside each short-lived driver subprocess. A driver-owned proxy
        # dies with the driver; with concurrency>1 the surviving drivers
        # would then point at a dead port (race measured conceptually: first
        # driver starts proxy on 127.0.0.1:18080, second reuses it, first
        # exits -> port closed mid-batch).
        if os.environ.get("DS_GATEWAY_MODE", "").strip().lower() == "openai":
            try:
                sys.path.insert(0, _SRC)
                from tableflow.core.openai_anthropic_proxy import (
                    ensure_local_proxy_running,
                )

                ensure_local_proxy_running()
            except Exception as exc:  # fall back to direct connection
                print(f"[harness] proxy pre-start failed, falling back: {exc}", flush=True)

    def run(self, task: TaskPaths, work_root: Path) -> HarnessResult:
        run_dir = (work_root / task.task_id).resolve()
        if run_dir.exists():
            shutil.rmtree(run_dir)
        run_dir.mkdir(parents=True)
        workspace = (run_dir / "workspace").resolve()
        workspace.mkdir(parents=True)
        # Copy context files into the workspace (stages receive real paths).
        # Also drop task.json beside the workspace so the answer-contract
        # checker can read the ORIGINAL question verbatim.
        task_json_src = task.task_dir / "task.json"
        if task_json_src.is_file():
            shutil.copyfile(task_json_src, run_dir / "task.json")
        context_files = sorted(
            p for p in task.context_dir.rglob("*") if p.is_file()
        )
        rel_inputs = []
        for src in context_files:
            dest = workspace / src.relative_to(task.context_dir)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            rel_inputs.append(str(dest))

        question = json.loads((task.task_dir / "task.json").read_text(encoding="utf-8")).get("question", "")
        # A Bash-first prompt for the router agent: explicit python recipe +
        # verification step. The generic prompt lets the model "describe" the
        # result instead of materializing the file.
        prompt = (
            "Data analysis task. Input files are in the current working directory "
            "(subdirectories csv/ json/ db/ doc/ may exist; SQLite databases are in db/).\n\n"
            f"Question: {question}\n\n"
            "You MUST produce the file `prediction.csv` in the current working directory:\n"
            "1. Explore the files first (list them, check schemas) — quick looks via Bash are fine.\n"
            "2. Route the DATA WORK to the stage modules instead of hand-writing the solution:\n"
            "   - run_extraction to pull/query rows or tables from CSV/SQLite/Parquet/images;\n"
            "   - run_processing to compute the deliverable (filter/aggregate/reshape/format) from\n"
            "     raw files or the upstream extraction — chain stages when needed.\n"
            "   Only if a stage cannot do the job after adjusting its inputs, fall back to your own Python via Bash.\n"
            "3. Make sure the final deliverable table ends up as `prediction.csv` (UTF-8, header row\n"
            "   first, ALL result rows) — copy the stage output there with Bash if needed.\n"
            "4. Verify with `ls -la prediction.csv && head -3 prediction.csv` that the file exists "
            "and is non-trivial before answering.\n"
            "5. Before answering, re-read the question and self-check against the actual data:\n"
            "   - SOURCE: does the answer come from the source the question designates (the displayed\n"
            "     document/video, or the table/field the workspace's knowledge.md maps the concept to)?\n"
            "   - UNIVERSE: do the rows match the question's exact scope (displayed records only,\n"
            "     distinct entities, tied cutoffs included, every group)?\n"
            "   - SHAPE: are the columns exactly those the question asks for?\n"
            "   Re-count key numbers with an independent method. Fix prediction.csv if any check fails.\n"
            "Do not just describe the answer — the deliverable is the CSV file itself."
        )
        if os.environ.get("DS_NO_STAGES") == "1":
            # Composition-plane ablation: the router gets an empty stage
            # registry, so the prompt must not promise stage tools.
            prompt = (
                "Data analysis task. Input files are in the current working directory "
                "(subdirectories csv/ json/ db/ doc/ may exist; SQLite databases are in db/).\n\n"
                f"Question: {question}\n\n"
                "No workflow stage modules are available in this configuration. Solve the "
                "task directly with Python via Bash and standard local tools.\n"
                "You MUST produce the file `prediction.csv` in the current working directory:\n"
                "1. Explore the files first (list them, check schemas).\n"
                "2. Compute the answer with your own Python code and write the complete table\n"
                "   to `prediction.csv` (UTF-8, header row first, ALL result rows).\n"
                "3. Verify with `ls -la prediction.csv && head -3 prediction.csv`.\n"
                "4. Re-read the question and self-check SOURCE, ROW UNIVERSE and SHAPE against\n"
                "   the actual data; re-count key numbers independently and fix the file if needed.\n"
                "Do not just describe the answer — the deliverable is the CSV file itself."
            )

        # Isolate the SDK subprocesses from the user's global ~/.claude/
        # settings.json (whose env block would hijack the endpoint).
        #
        # Two gateway flavors:
        # - "anthropic" (default): the gateway serves the native /v1/messages
        #   protocol correctly, so the SDK connects directly.
        # - "openai": the gateway only serves chat/completions reliably. Some
        #   such gateways emit a malformed Anthropic stream when tools are
        #   active (measured: an extra trailing content_block_stop with no
        #   matching start — the SDK dies with "Content block not found" on
        #   the FIRST router turn, 3/5 retry tasks). For those, point the SDK
        #   at the LOCAL OpenAI→Anthropic proxy, which talks chat/completions
        #   upstream (verified clean) and rebuilds a well-formed Anthropic
        #   stream downstream.
        gateway_mode = os.environ.get("DS_GATEWAY_MODE", "anthropic").strip().lower()
        if gateway_mode == "openai":
            sdk_base = "http://127.0.0.1:18080"
        else:
            sdk_base = GATEWAY_BASE_URL.rstrip("/").removesuffix("/v1")
        settings = {
            "env": {
                "ANTHROPIC_BASE_URL": sdk_base,
                "ANTHROPIC_AUTH_TOKEN": GATEWAY_API_KEY,
                "ANTHROPIC_API_KEY": "",
                "ANTHROPIC_MODEL": MODEL_NAME,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            },
            "model": MODEL_NAME,
        }
        settings_path = (run_dir / "tableflow_claude_settings.json").resolve()
        settings_path.write_text(json.dumps(settings), encoding="utf-8")

        env = os.environ.copy()
        env.pop("ANTHROPIC_BASE_URL", None)
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
        env.pop("ANTHROPIC_API_KEY", None)
        env.update(
            {
                "DF_API_URL": GATEWAY_BASE_URL,
                "DF_API_KEY": GATEWAY_API_KEY,
                "DF_MODEL": MODEL_NAME,
                "DF_ROUTER_MODEL": MODEL_NAME,
                "DF_CLAUDE_SETTINGS": str(settings_path),
                "DF_CLAUDE_SETTING_SOURCES": "none",
                # Extraction hybrid pipeline needs an OpenAI-compatible fast
                # path; both gateway flavors serve chat/completions.
                "EXTRACTION_FAST_API_BASE": GATEWAY_BASE_URL,
                "EXTRACTION_FAST_API_KEY": GATEWAY_API_KEY,
                "EXTRACTION_FAST_MODEL": MODEL_NAME,
                # The local OpenAI→Anthropic proxy defaults non-claude models
                # to gpt-4.1; pin the real model so proxy-mode runs work.
                "OPENAI_TARGET_MODEL": MODEL_NAME,
                "TABLEFLOW_PROXY_OPENAI_MODEL": MODEL_NAME,
                # In proxy mode the SDK targets localhost:18080; the embedded
                # proxy forwards to the real gateway over chat/completions.
                "TABLEFLOW_PROXY_OPENAI_API_BASE": GATEWAY_BASE_URL,
                "TABLEFLOW_PROXY_OPENAI_API_KEY": GATEWAY_API_KEY,
                "TABLEFLOW_PROXY_HOST": "127.0.0.1",
                "TABLEFLOW_PROXY_PORT": "18080",
                "PYTHONPATH": _SRC + os.pathsep + env.get("PYTHONPATH", ""),
                # Driver-level switches must survive into the subprocess even
                # when the parent shell lost them (nohup/env quirks): forward
                # explicitly from the harness process environment.
                "DS_ANSWER_CONTRACT": os.environ.get("DS_ANSWER_CONTRACT", ""),
                "DS_SELF_CHECK": os.environ.get("DS_SELF_CHECK", "1"),
                "DS_NO_STAGES": os.environ.get("DS_NO_STAGES", ""),
                "DS_PIPELINE_ROOT": os.environ.get("DS_PIPELINE_ROOT", str(_PIPELINE_ROOT)),
            }
        )

        driver = (run_dir / "driver.py").resolve()
        driver.write_text(_DRIVER_SOURCE, encoding="utf-8")
        import subprocess

        started = time.monotonic()
        try:
            proc = subprocess.run(
                [sys.executable, str(driver), str(workspace), prompt, json.dumps(rel_inputs)],
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                timeout=TASK_TIMEOUT_SEC + 240,
            )
        except subprocess.TimeoutExpired:
            return HarnessResult(
                task_id=task.task_id,
                system=self.system,
                ok=False,
                error=f"wall-clock timeout after {TASK_TIMEOUT_SEC}s",
                wall_time_sec=TASK_TIMEOUT_SEC,
                productive_time_sec=TASK_TIMEOUT_SEC,
            )
        elapsed = time.monotonic() - started

        (run_dir / "stdout.log").write_text(proc.stdout, encoding="utf-8", errors="replace")
        (run_dir / "stderr.log").write_text(proc.stderr, encoding="utf-8", errors="replace")

        combined = proc.stdout + "\n" + proc.stderr
        lower = combined.lower()
        infra_markers = (
            "overloaded", "rate limit", "connection error", "econnreset",
            "etimedout", "fetch failed", "ssl", "529", "api_error",
            "api error", "model_not_found", "no available channel",
            "there's an issue with the selected model",
        )
        # Quota exhaustion is fatal-batch infrastructure, not a task outcome:
        # measured (main-v4 tail + retry batch): a 403 pre-deduction failure
        # kills EVERY subsequent request while the batch keeps burning tasks
        # and shipping "Failed to authenticate..." as predictions. Fail fast
        # so the runner can retry after the operator recharges.
        # Gateway-wide fatal conditions (quota, auth) are infrastructure, not
        # task outcomes: measured twice now — a 403 quota window (main-v4 tail)
        # and a 401 invalid-token window (main-v5 tail) each shipped error text
        # as predictions for 3+ tasks while the batch kept burning. Fail fast.
        quota_markers = (
            "预扣费额度失败",
            "insufficient credit",
            "insufficient balance",
            "quota exceeded",
            "billing hard limit",
            "invalid token",
            "failed to authenticate",
            "Failed to authenticate",
            "invalid api key",
            # Measured 2026-11-16: the gateway exhausts the prepaid balance
            # mid-run and returns 403 with this wording; without these markers
            # the error text was written as prediction.csv and finalized as a
            # normal wrong answer instead of an infrastructure failure.
            "token quota is not enough",
            "pre_consume_token_quota_failed",
            "token remain quota",
            "quota is not enough",
        )
        if any(m in combined for m in quota_markers):
            raise InfraFailure(f"gateway quota exhausted — recharge before rerunning: {combined[:400]}")
        if proc.returncode != 0 and any(m in lower for m in infra_markers):
            raise InfraFailure(f"tableflow infra failure: {combined[:800]}")

        payload: dict = {}
        try:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError, ValueError):
            pass

        # The driver exits 0 even when the SDK result is an error; a gateway
        # 503 model_not_found (measured 2026-11-16) would otherwise be written
        # as the fallback prediction and scored as a wrong answer.
        payload_error = str(payload.get("error") or "")
        if payload_error and any(m in payload_error.lower() for m in infra_markers):
            raise InfraFailure(f"tableflow infra failure: {payload_error[:800]}")

        usage = payload.get("usage") or {}
        prediction_src = payload.get("prediction_csv") or ""
        ok = bool(prediction_src) and Path(prediction_src).is_file()
        if ok:
            shutil.copyfile(prediction_src, run_dir / "prediction.csv")

        retry_sec = float(payload.get("retry_sec") or 0.0)
        return HarnessResult(
            task_id=task.task_id,
            system=self.system,
            ok=ok,
            prediction_csv=str(run_dir / "prediction.csv") if ok else "",
            error="" if ok else (payload.get("error") or f"rc={proc.returncode}; tail={combined[-500:]}"),
            productive_time_sec=max(0.0, elapsed - retry_sec),
            retry_time_sec=retry_sec,
            wall_time_sec=elapsed,
            usage=usage,
            details={
                "returncode": proc.returncode,
                "router_result_keys": sorted(payload.keys()),
                "contract_issues": payload.get("contract_issues"),
                "contract_repaired": payload.get("contract_repaired"),
            },
        )


_DRIVER_SOURCE = r'''
import json
import sys
import time as _time
from pathlib import Path

_RUN_START_UNIX = _time.time()

workspace = Path(sys.argv[1])
prompt = sys.argv[2]
rel_inputs = json.loads(sys.argv[3])

# The bare question (from task.json) for the answer-contract checker; the
# full prompt contains harness scaffolding the checker should not see.
_PROMPT_QUESTION = ""
_tj_candidates = [
    workspace.parent / "task.json",
    workspace / "task.json",
    Path("task.json"),
]
for _tj in _tj_candidates:
    if _tj.is_file():
        try:
            _PROMPT_QUESTION = str(
                json.loads(_tj.read_text(encoding="utf-8")).get("question") or ""
            )
            break
        except Exception:
            pass
if not _PROMPT_QUESTION:
    import re as _re

    _m = _re.search(r"Question:\s*(.+?)\n\nYou MUST", prompt, _re.S)
    _PROMPT_QUESTION = _m.group(1).strip() if _m else prompt

import os as _os

from tableflow.system.system import DataFlowSystem

_deep = _os.environ.get("DS_DEEP_THINKING") == "1"
# Deep mode orchestrates whole pipelines through the router, so it needs a
# much larger turn budget than the default. 50 (not 20): the proxy/chat-
# completions gateway path serializes tool calls (one per turn), so manual
# Bash/Read exploration burns turns ~2x faster than the native path.
system = DataFlowSystem(work_dir=str(workspace), max_turns=60 if _deep else 50)
if _os.environ.get("DS_NO_STAGES") == "1":
    # Composition-plane ablation: replace the populated registry with an
    # empty one so the router has no stage tools and must solve directly.
    from tableflow.system.registry import StageRegistry as _StageRegistry

    system.registry = _StageRegistry()
if _deep:
    import asyncio as _asyncio

    result = _asyncio.run(
        system.run_async(task=prompt, inputs={"input_paths": rel_inputs}, deep_thinking=True)
    )
else:
    result = system.run(task=prompt, inputs={"input_paths": rel_inputs})

payload = {
    "error": str(result.get("error") or ""),
    "final_text": str(result.get("final_text") or result.get("summary") or "")[:2000],
    "plan": str(result.get("plan") or "")[:2000],
    "routing": result.get("routing") or {},
    "tool_calls": [
        {"name": c.get("name"), "input": c.get("input")}
        for c in (result.get("tool_calls") or [])
    ][:12],
}


def _pick_csv(paths):
    """Newest CSV among the given files/dirs."""
    files = []
    for p in paths:
        p = Path(p)
        if p.is_file() and p.suffix.lower() == ".csv":
            files.append(p)
        elif p.is_dir():
            files.extend(q for q in p.rglob("*.csv") if q.is_file())
    files = [f for f in files if f.name != "prediction.csv"]
    if not files:
        return None
    return max(files, key=lambda f: f.stat().st_mtime)


# 1. The deliverable written by the router agent itself.
direct = workspace / "prediction.csv"
if direct.is_file() and direct.stat().st_size > 0:
    payload["prediction_csv"] = str(direct)
else:
    # 2. Explicit stage products (extracted csv / processing output dir).
    stage_products = []
    block = result.get("products")
    if isinstance(block, dict):
        stage_products.extend(str(v) for v in block.values() if v)
    for stage_name, stage_result in (result.get("stage_results") or {}).items():
        if not isinstance(stage_result, dict):
            continue
        for k in ("extracted_csv", "processed_folder", "output_csv", "selected_output_dir"):
            v = stage_result.get(k)
            if v:
                stage_products.append(str(v))
    payload["stage_products"] = stage_products
    picked = _pick_csv(stage_products)
    # 3. Any CSV produced under the workspace after the run started.
    if picked is None:
        picked = _pick_csv(
            [
                q
                for q in workspace.rglob("*.csv")
                if q.stat().st_mtime >= _RUN_START_UNIX
                and q.parent.name not in ("csv", "json")
            ]
        )
    if picked is not None:
        payload["prediction_csv"] = str(picked)
    else:
        # 4. Text fallback.
        text = payload["final_text"]
        if text.strip():
            direct.write_text(
                "answer" + "\n" + text.replace('"', '""') + "\n", encoding="utf-8"
            )
            payload["prediction_csv"] = str(direct)

usage = {}
for key in ("usage", "sdk_usage", "total_usage"):
    block = result.get(key)
    if isinstance(block, dict) and block:
        usage = block
        break
payload["usage"] = usage

# == Answer-contract loop ==============================================
# One cheap structured check of the deliverable's SHAPE against the
# question's own contract, plus at most one enforced rewrite. Catches
# extra columns / missing aggregation / table dumps — the 75% bucket of
# measured failures — without any gold knowledge.
if _os.environ.get("DS_ANSWER_CONTRACT") == "1":
    try:
        import urllib.request
        import sys as _sys

        _here = Path(_os.environ.get("DS_PIPELINE_ROOT", ".")).resolve()
        if (_here / "dataspace_pipeline" / "answer_contract.py").is_file():
            _sys.path.insert(0, str(_here))
            from dataspace_pipeline import answer_contract as _ac
            from dataspace_pipeline.config import (
                GATEWAY_API_KEY,
                GATEWAY_BASE_URL,
                MODEL_NAME,
            )

            _pred = payload.get("prediction_csv")
            if _pred and Path(_pred).is_file() and _PROMPT_QUESTION:
                # 1. extract the contract (single non-agent LLM call)
                _body = json.dumps(
                    {
                        "model": MODEL_NAME,
                        "max_tokens": 700,
                        "messages": _ac.build_contract_prompt(_PROMPT_QUESTION),
                    }
                ).encode()
                _req = urllib.request.Request(
                    GATEWAY_BASE_URL.rstrip("/") + "/chat/completions",
                    data=_body,
                    headers={
                        "Authorization": "Bearer " + GATEWAY_API_KEY,
                        "Content-Type": "application/json",
                    },
                )
                # The contract-extraction call is a tiny non-agent request, but
                # the gateway has intermittent windows where even small calls
                # time out (measured: 3/10 verify tasks hit this — the SAME
                # window that killed their main session also killed this check,
                # silently skipping the junk guard and shipping API-Error text
                # as the prediction). Retry with backoff; only give up after 3.
                _data = None
                for _attempt in range(3):
                    try:
                        with urllib.request.urlopen(_req, timeout=60) as _resp:
                            _data = json.loads(_resp.read())
                        break
                    except Exception as _exc:
                        payload.setdefault("contract_errors", []).append(str(_exc)[:120])
                        if _attempt == 2:
                            raise
                        import time as _time

                        _time.sleep(3 * (_attempt + 1))
                _text = (
                    (_data.get("choices") or [{}])[0].get("message") or {}
                ).get("content", "")
                _contract = _ac.parse_contract(_text)
                payload["contract"] = _contract
                if _contract:
                    _shape = _ac.read_delivery_shape(Path(_pred))
                    _issues = _ac.check_delivery(_contract, _shape)
                    payload["contract_issues"] = _issues
                    if _issues:
                        # 2. one enforced rewrite through the router session.
                        # Resume the ORIGINAL session so the agent sees its own
                        # prior exploration and prediction instead of
                        # re-solving from scratch (measured: a fresh-session
                        # repair round costs ~92% of the main session because
                        # it re-explores everything; a resumed session only
                        # pays the incremental turns).
                        _feedback = _ac.build_repair_feedback(_issues, _contract)
                        _sid = str(result.get("session_id") or "")
                        if _sid:
                            _second = system.run(
                                task=_feedback
                                + "\n\nAll input files are still in the current working directory.",
                                inputs={"input_paths": rel_inputs},
                                resume_session_id=_sid,
                            )
                            payload["contract_repair_resumed"] = True
                        else:
                            _second = system.run(
                                task=_feedback
                                + "\n\nAll input files are still in the current working directory.",
                                inputs={"input_paths": rel_inputs},
                            )
                        if direct.is_file() and direct.stat().st_size > 0:
                            payload["prediction_csv"] = str(direct)
                            payload["contract_repaired"] = True
                        _u2 = _second.get("usage") or {}
                        if isinstance(_u2, dict):
                            for _k in (
                                "input_tokens",
                                "cache_read_input_tokens",
                                "cache_creation_input_tokens",
                                "output_tokens",
                            ):
                                usage[_k] = usage.get(_k, 0) + int(_u2.get(_k) or 0)
    except Exception as _exc:
        payload["contract_error"] = str(_exc)[:300]

# == Semantic self-check round =========================================
# The contract loop above validates the deliverable's SHAPE. This second
# resumed round validates the CONTENT: source fidelity (knowledge.md /
# designated document or video), row universe (scope words), entity
# distinctness, tie inclusion, group completeness, and an independent
# re-count. That bucket is invisible to the shape check and was 26/43 of
# the measured v2 failures. Runs on the SAME session, so it only pays the
# incremental turns (measured resume cost: 45-92% below a fresh session).
if _os.environ.get("DS_SELF_CHECK", "1") == "1" and _PROMPT_QUESTION:
    _sid = str(result.get("session_id") or "")
    _pred0 = str(payload.get("prediction_csv") or "")
    if _sid and _pred0 and Path(_pred0).is_file():
        try:
            _ac = None
            try:
                import sys as _sys

                _here = Path(_os.environ.get("DS_PIPELINE_ROOT", ".")).resolve()
                if (_here / "dataspace_pipeline" / "answer_contract.py").is_file():
                    _sys.path.insert(0, str(_here))
                    from dataspace_pipeline import answer_contract as _ac
            except Exception:
                _ac = None
            if _ac is not None:
                _before = Path(_pred0).read_bytes()
                # ±1 column-count questions go to the self-check (not the
                # hard repair): the contract extractor is noisy by one column
                # in both directions, so a hard repair at |diff|==1 breaks as
                # many deliveries as it fixes.
                _soft = []
                _contract_sc = payload.get("contract")
                if _contract_sc:
                    try:
                        _soft = _ac.soft_shape_questions(
                            _contract_sc, _ac.read_delivery_shape(Path(_pred0))
                        )
                    except Exception:
                        _soft = []
                _sc_prompt = _ac.build_self_check_prompt(
                    _PROMPT_QUESTION, delivered_path=_pred0, soft_questions=_soft
                )
                _sc_result = system.run(
                    task=_sc_prompt
                    + "\n\nAll input files are still in the current working directory.",
                    inputs={"input_paths": rel_inputs},
                    resume_session_id=_sid,
                )
                payload["self_check_done"] = True

                def _sc_usage(_r):
                    _u = _r.get("usage") or {}
                    if isinstance(_u, dict):
                        for _k in (
                            "input_tokens",
                            "cache_read_input_tokens",
                            "cache_creation_input_tokens",
                            "output_tokens",
                        ):
                            usage[_k] = usage.get(_k, 0) + int(_u.get(_k) or 0)

                _sc_usage(_sc_result)

                # Evidence gate: the model must have run code AND shown the
                # EVIDENCE line. Measured in path2-verify: without this gate
                # every self-check round rubber-stamps with "VERIFIED" and
                # fixes nothing (12/12 rounds, 0 modifications).
                _sc_text = str(_sc_result.get("final_text") or "")
                _sc_calls = _sc_result.get("tool_calls") or []
                _has_evidence = (
                    "EVIDENCE" in _sc_text.upper()
                    and isinstance(_sc_calls, list)
                    and len(_sc_calls) > 0
                )
                payload["self_check_evidence"] = _has_evidence
                if not _has_evidence:
                    payload["self_check_enforced"] = True
                    _sc2 = system.run(
                        task=_ac.build_enforced_check_prompt()
                        + "\n\nAll input files are still in the current working directory.",
                        inputs={"input_paths": rel_inputs},
                        resume_session_id=_sid,
                    )
                    _sc_usage(_sc2)
                    _sc_text = str(_sc2.get("final_text") or "")
                payload["self_check_verdict"] = _sc_text[-160:]

                # AUDITOR ROLE ENFORCEMENT: the self-check round reports
                # problems; it must not silently re-derive the answer. When
                # it re-parsed sources and rewrote prediction.csv (measured:
                # task_337 — a CORRECT chain answer overwritten by a sloppy
                # regex re-parse that shipped 10 wrong rows while its own
                # verdict text stated the right one), revert to the audited
                # file and route the reported issues through a proper repair
                # round on the main session instead.
                if direct.is_file() and direct.stat().st_size > 0:
                    payload["prediction_csv"] = str(direct)
                _pred1 = str(payload.get("prediction_csv") or "")
                _after = (
                    Path(_pred1).read_bytes()
                    if _pred1 and Path(_pred1).is_file()
                    else b""
                )
                _modified = _after != _before
                payload["self_check_modified"] = _modified
                _reported_issues = "FINAL: ISSUES" in _sc_text.upper()
                payload["self_check_reported_issues"] = _reported_issues
                if _modified and _reported_issues:
                    # It rewrote the file AND reported problems: distrust the
                    # rewrite. Restore the pre-check bytes and let the repair
                    # round below act on the reported issues instead.
                    Path(_pred1).write_bytes(_before)
                    payload["self_check_rewrite_reverted"] = True
                    payload["self_check_modified"] = False

                # Route reported issues through ONE repair round on the main
                # session — the same machinery the contract loop uses. The
                # repair prompt asks for a MINIMAL fix of the specific
                # reported problems; it may re-run stages, but that is the
                # agent's own full-capability path, not a hand-rolled
                # re-parse inside the audit round.
                if _reported_issues:
                    _issue_body = _sc_text
                    _repair_task = (
                        "The verification round reported problems with your "
                        "prediction.csv:\n\n"
                        + _issue_body[-1500:]
                        + "\n\nFix the prediction NOW with MINIMAL changes: "
                        "address exactly the reported problems. If the answer "
                        "needs recomputing, re-run the appropriate stage or "
                        "code path you trust — do not hand-roll a quick "
                        "re-parse of source documents. Keep everything the "
                        "problems do not mention."
                    )
                    _fix = system.run(
                        task=_repair_task
                        + "\n\nAll input files are still in the current working directory.",
                        inputs={"input_paths": rel_inputs},
                        resume_session_id=_sid,
                    )
                    _sc_usage(_fix)
                    payload["self_check_repair_ran"] = True
                    if direct.is_file() and direct.stat().st_size > 0:
                        payload["prediction_csv"] = str(direct)
                elif payload["self_check_modified"] and _contract_sc:
                    # Mechanical in-place edit (allowed narrow exception):
                    # re-validate the SHAPE deterministically (no new LLM
                    # call — reuse the contract) and run ONE final shape
                    # repair if broken.
                    _issues_sc = _ac.check_delivery(
                        _contract_sc, _ac.read_delivery_shape(Path(_pred1))
                    )
                    payload["post_self_check_issues"] = _issues_sc
                    if _issues_sc:
                        _third = system.run(
                            task=_ac.build_repair_feedback(_issues_sc, _contract_sc)
                            + "\n\nAll input files are still in the current working directory.",
                            inputs={"input_paths": rel_inputs},
                            resume_session_id=_sid,
                        )
                        if direct.is_file() and direct.stat().st_size > 0:
                            payload["prediction_csv"] = str(direct)
                            payload["final_shape_repair"] = True
                        _u3 = _third.get("usage") or {}
                        if isinstance(_u3, dict):
                            for _k in (
                                "input_tokens",
                                "cache_read_input_tokens",
                                "cache_creation_input_tokens",
                                "output_tokens",
                            ):
                                usage[_k] = usage.get(_k, 0) + int(_u3.get(_k) or 0)
        except Exception as _exc:
            payload["self_check_error"] = str(_exc)[:300]

print(json.dumps(payload, ensure_ascii=False))
'''
