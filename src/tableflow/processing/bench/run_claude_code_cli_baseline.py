from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from processing_sdk_cc.internal.config import ProcessingClaudeSDKConfig
from processing_sdk_cc.internal.runtime.standalone_runner import _build_public_profile, _copy_inputs

from .run_benchmark_smoke import (
    DEFAULT_RIT_ROOT,
    DEFAULT_SB_BENCH_ROOT,
    DEFAULT_SHEET_ROOT,
    list_tasks,
    load_task_text,
    raw_inputs,
    resolve_path,
    score_rit,
    score_spreadsheet,
    write_json,
)


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUT_ROOT = ROOT / "artifacts" / "claude_code_cli_baseline"


SYSTEM_PROMPT = """You are Claude Code running a table-processing benchmark task inside an isolated workspace.
Use only public files copied into this workspace.
Do not read parent directories, repository files, evaluator, eval.py, gold, answer, hidden, or ground_truth files.
Do not use the network.
Obey the staged workbook `sheet_role_policy`: answer/template/example role values are masked and must not be recovered or used as value/formula-copy sources.

You may inspect files, write small helper scripts, run Python, and create the final artifact.
For CSV/RITBench-style tasks, write output/gt.csv with a header.
For SpreadsheetBench workbook tasks, write output/output.xlsx.
Keep the solution reproducible inside this workspace and stop after the final artifact exists.
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_prompt(task_text: str, manifest: list[dict[str, Any]], profile: dict[str, Any]) -> str:
    public_manifest = [
        {
            "local_name": item.get("local_name"),
            "suffix": item.get("suffix"),
            "sha256": item.get("sha256"),
        }
        for item in manifest
    ]
    return (
        "Workspace layout:\n"
        + "- Public raw inputs are in ./raw\n"
        + "- Final outputs must be written under ./output\n"
        + "- You may create temporary scripts/files under ./work\n\n"
        + "Task objective:\n"
        + task_text
        + "\n\nPublic input files:\n"
        + json.dumps(public_manifest, ensure_ascii=False, indent=2)
        + "\n\nCompact public table/workbook profile:\n"
        + json.dumps(profile, ensure_ascii=False, indent=2)[:18000]
        + "\n\nNow inspect the public files as needed, solve the task, and create the final artifact."
    )


def find_claude_executable(explicit_path: str = "") -> str:
    if explicit_path:
        return explicit_path
    found = shutil.which("claude")
    if found:
        return found
    candidates = [
        Path.home()
        / "AppData"
        / "Local"
        / "Microsoft"
        / "WinGet"
        / "Packages"
        / "Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe"
        / "claude.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return "claude"


def output_candidates(workspace_dir: Path) -> list[Path]:
    output_dir = workspace_dir / "output"
    preferred = [
        output_dir / "gt.csv",
        output_dir / "output.xlsx",
        output_dir / "output.xlsm",
    ]
    files: list[Path] = []
    for path in preferred:
        if path.is_file():
            files.append(path)
    if output_dir.exists():
        for path in sorted(output_dir.rglob("*")):
            if path.is_file() and path not in files:
                files.append(path)
    if not files:
        raw_dir = workspace_dir / "raw"
        for path in sorted(workspace_dir.rglob("*")):
            if not path.is_file():
                continue
            if raw_dir in path.parents:
                continue
            if path.name in {"gt.csv", "output.xlsx"} or path.suffix.lower() in {".xlsx", ".xlsm"}:
                files.append(path)
    return files


def artifact_hashes(paths: list[Path]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in paths:
        if path.is_file():
            hashes[str(path)] = sha256_file(path)
    return hashes


def run_claude_code(
    *,
    claude_executable: str,
    workspace_dir: Path,
    prompt: str,
    model: str,
    effort: str,
    api_key: str,
    base_url: str,
    timeout_sec: int,
    max_budget_usd: float,
    bare: bool,
    betas: list[str],
) -> dict[str, Any]:
    command = [
        claude_executable,
        "--print",
        "--output-format",
        "json",
        "--model",
        model,
        "--effort",
        effort,
        "--append-system-prompt",
        SYSTEM_PROMPT,
        "--exclude-dynamic-system-prompt-sections",
        "--dangerously-skip-permissions",
        "--no-session-persistence",
        "--add-dir",
        str(workspace_dir),
    ]
    if bare:
        command.insert(1, "--bare")
    for beta in betas:
        if beta:
            command.extend(["--betas", beta])
    if max_budget_usd > 0:
        command.extend(["--max-budget-usd", str(max_budget_usd)])
    env = dict(os.environ)
    env["ANTHROPIC_API_KEY"] = api_key or env.get("ANTHROPIC_API_KEY", "")
    env["ANTHROPIC_AUTH_TOKEN"] = api_key or env.get("ANTHROPIC_AUTH_TOKEN", "")
    env["ANTHROPIC_BASE_URL"] = base_url or env.get("ANTHROPIC_BASE_URL", "")
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    try:
        completed = subprocess.run(
            command,
            cwd=str(workspace_dir),
            input=prompt,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout_sec,
            env=env,
        )
        parsed: Any = None
        try:
            parsed = json.loads(completed.stdout) if completed.stdout.strip() else None
        except Exception:
            parsed = None
        return {
            "ok": completed.returncode == 0,
            "returncode": completed.returncode,
            "stdout": completed.stdout[-100000:],
            "stderr": completed.stderr[-100000:],
            "parsed_json": parsed,
            "command": [command[0], *command[1:]],
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "returncode": None,
            "stdout": (exc.stdout or "")[-100000:] if isinstance(exc.stdout, str) else "",
            "stderr": (exc.stderr or "")[-100000:] if isinstance(exc.stderr, str) else "",
            "timeout": True,
            "error": repr(exc),
            "command": [command[0], *command[1:]],
        }
    except Exception as exc:
        return {
            "ok": False,
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "error": repr(exc),
            "command": [command[0], *command[1:]],
        }


def run_one(
    *,
    dataset: str,
    dataset_root: Path,
    task_id: str,
    out_root: Path,
    model: str,
    effort: str,
    api_key: str,
    base_url: str,
    claude_executable: str,
    request_timeout: int,
    max_budget_usd: float,
    bare: bool,
    betas: list[str],
    spreadsheetbench_data_root: Path,
    spreadsheetbench_eval_path: Path,
    excel_recalc: bool,
) -> dict[str, Any]:
    task_dir = dataset_root / task_id
    run_dir = (out_root / dataset / task_id).resolve()
    workspace_dir = run_dir / "workspace"
    raw_dir = workspace_dir / "raw"
    (workspace_dir / "output").mkdir(parents=True, exist_ok=True)
    (workspace_dir / "work").mkdir(parents=True, exist_ok=True)
    started = time.time()
    task_text = load_task_text(task_dir)
    manifest = _copy_inputs(
        raw_inputs(task_dir),
        raw_dir,
        task_objective=task_text,
        isolation_report_path=run_dir / "sheet_role_isolation_report.json",
    )
    profile = _build_public_profile(manifest, task_text)
    prompt = build_prompt(task_text, manifest, profile)
    write_json(
        run_dir / "prompt_manifest.json",
        {
            "system_prompt": SYSTEM_PROMPT,
            "prompt": prompt,
            "prompt_sha256": sha256_text(prompt),
            "model": model,
            "effort": effort,
        },
    )
    result = run_claude_code(
        claude_executable=claude_executable,
        workspace_dir=workspace_dir,
        prompt=prompt,
        model=model,
        effort=effort,
        api_key=api_key,
        base_url=base_url,
        timeout_sec=request_timeout,
        max_budget_usd=max_budget_usd,
        bare=bare,
        betas=betas,
    )
    (run_dir / "claude_stdout.txt").write_text(str(result.get("stdout") or ""), encoding="utf-8")
    (run_dir / "claude_stderr.txt").write_text(str(result.get("stderr") or ""), encoding="utf-8")
    write_json(run_dir / "claude_result.json", result)
    outputs = output_candidates(workspace_dir)
    output_files = [str(path) for path in outputs]
    if dataset == "spreadsheetbench":
        benchmark = score_spreadsheet(
            task_dir,
            output_files,
            spreadsheetbench_data_root=spreadsheetbench_data_root,
            spreadsheetbench_eval_path=spreadsheetbench_eval_path,
            excel_recalc=excel_recalc,
        )
    else:
        benchmark = score_rit(task_dir, output_files)
    row = {
        "schema_version": "processing_sdk_cc.internal.claude_code_cli_baseline.row.v1",
        "created_at": utc_now(),
        "framework": "claude_code_cli",
        "dataset": dataset,
        "task_id": task_id,
        "model": model,
        "effort": effort,
        "cache_mode": {
            "bare": bare,
            "exclude_dynamic_system_prompt_sections": not bare,
            "betas": betas,
        },
        "runtime_success": bool(result.get("ok")) and bool(output_files),
        "offline_success": bool(benchmark.get("success")),
        "offline_score": float(benchmark.get("score") or 0.0),
        "elapsed_sec": time.time() - started,
        "run_dir": str(run_dir),
        "workspace_dir": str(workspace_dir),
        "output_files": output_files,
        "artifact_hashes": artifact_hashes(outputs),
        "claude_result_path": str(run_dir / "claude_result.json"),
        "benchmark_report": benchmark,
    }
    write_json(run_dir / "claude_code_cli_row.json", row)
    return row


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fields = [
        "framework",
        "dataset",
        "task_id",
        "model",
        "effort",
        "runtime_success",
        "offline_success",
        "offline_score",
        "elapsed_sec",
        "run_dir",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field) for field in fields})


def build_parser() -> argparse.ArgumentParser:
    default_config = ProcessingClaudeSDKConfig()
    parser = argparse.ArgumentParser(description="Run a Claude Code CLI direct table-processing baseline.")
    parser.add_argument("--dataset", choices=["ritbench", "spreadsheetbench"], required=True)
    parser.add_argument("--dataset-root", default="")
    parser.add_argument("--tasks", nargs="*", default=[])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--output-root", default=str(DEFAULT_OUT_ROOT / utc_now().replace(":", "").replace("+", "Z")))
    parser.add_argument("--model", default=os.getenv("DF_PROCESSING_SDK_MODEL", "claude-sonnet-4-6-thinking"))
    parser.add_argument("--effort", default=os.getenv("DF_PROCESSING_SDK_EFFORT", "low"))
    parser.add_argument("--base-url", default=default_config.base_url or "http://127.0.0.1:18080")
    parser.add_argument("--api-key", default=default_config.api_key)
    parser.add_argument("--claude-executable", default=os.getenv("CLAUDE_CODE_EXE", ""))
    parser.add_argument("--max-workers", type=int, default=1)
    parser.add_argument("--request-timeout", type=int, default=600)
    parser.add_argument("--max-budget-usd", type=float, default=0.0)
    parser.add_argument("--bare", action="store_true")
    parser.add_argument("--betas", nargs="*", default=[])
    parser.add_argument(
        "--spreadsheetbench-data-root",
        default=str(DEFAULT_SB_BENCH_ROOT / "SpreadsheetBench_data" / "spreadsheetbench_verified_400"),
    )
    parser.add_argument(
        "--spreadsheetbench-eval-path",
        default=str(DEFAULT_SB_BENCH_ROOT / "SpreadsheetBench-main" / "evaluation" / "evaluation.py"),
    )
    parser.add_argument("--no-excel-recalc", action="store_true")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    dataset_root = resolve_path(args.dataset_root) if args.dataset_root else (
        DEFAULT_RIT_ROOT if args.dataset == "ritbench" else DEFAULT_SHEET_ROOT
    )
    task_ids = list(args.tasks) if args.tasks else list_tasks(dataset_root, args.dataset, limit=args.limit)
    out_root = Path(args.output_root)
    claude_executable = find_claude_executable(args.claude_executable)
    rows: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.max_workers)) as pool:
        futures = [
            pool.submit(
                run_one,
                dataset=args.dataset,
                dataset_root=dataset_root,
                task_id=task_id,
                out_root=out_root,
                model=args.model,
                effort=args.effort,
                api_key=args.api_key,
                base_url=args.base_url,
                claude_executable=claude_executable,
                request_timeout=args.request_timeout,
                max_budget_usd=args.max_budget_usd,
                bare=args.bare,
                betas=args.betas,
                spreadsheetbench_data_root=Path(args.spreadsheetbench_data_root),
                spreadsheetbench_eval_path=Path(args.spreadsheetbench_eval_path),
                excel_recalc=not args.no_excel_recalc,
            )
            for task_id in task_ids
        ]
        for future in concurrent.futures.as_completed(futures):
            rows.append(future.result())
            row = rows[-1]
            print(
                json.dumps(
                    {
                        "framework": "claude_code_cli",
                        "dataset": row["dataset"],
                        "task_id": row["task_id"],
                        "runtime_success": row["runtime_success"],
                        "offline_success": row["offline_success"],
                        "offline_score": row["offline_score"],
                        "elapsed_sec": round(float(row["elapsed_sec"]), 2),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
    rows.sort(key=lambda item: str(item.get("task_id")))
    success = sum(1 for row in rows if row.get("offline_success"))
    summary = {
        "schema_version": "processing_sdk_cc.internal.claude_code_cli_baseline.summary.v1",
        "created_at": utc_now(),
        "framework": "claude_code_cli",
        "dataset": args.dataset,
        "task_count": len(rows),
        "offline_success": success,
        "offline_accuracy": success / len(rows) if rows else 0.0,
        "runtime_success": sum(1 for row in rows if row.get("runtime_success")),
        "model": args.model,
        "effort": args.effort,
        "output_root": str(out_root),
        "rows": rows,
    }
    write_json(out_root / args.dataset / "summary.json", summary)
    write_csv(out_root / args.dataset / "summary.csv", rows)
    print(json.dumps({k: v for k, v in summary.items() if k != "rows"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
