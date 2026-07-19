from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import csv
import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from processing_sdk_cc.internal.runtime.code_hygiene import review_generated_script
from processing_sdk_cc.internal.runtime.csv_public_finalizer import finalize_public_csv_output
from processing_sdk_cc.internal.runtime.standalone_runner import _build_public_profile, _copy_inputs
from processing_sdk_cc.internal.runtime.workbook_public_finalizer import finalize_public_workbook_output
from processing_sdk_cc.internal.sandbox.python_runner import run_solution_script
from processing_sdk_cc.internal.config import ProcessingClaudeSDKConfig

from .run_benchmark_smoke import (
    DEFAULT_RIT_ROOT,
    DEFAULT_SB_BENCH_ROOT,
    DEFAULT_SHEET_ROOT,
    list_tasks,
    load_task_meta,
    load_task_text,
    raw_inputs,
    resolve_path,
    score_rit,
    score_spreadsheet,
    write_json,
)


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUT_ROOT = ROOT / "artifacts" / "autogen_baseline"


SYSTEM_MESSAGE = """You are an AutoGen table-processing coding agent.
Generate one complete Python script and nothing else except a fenced python code block.
The script will be executed as:

python solution.py --input <input_dir> --output_path_dir <output_dir>

Rules:
- Use only public input files under --input.
- Never read evaluator, eval.py, gold, answer, hidden, ground_truth, parent directories, repository files, or network.
- Obey the staged workbook `sheet_role_policy`: answer/template/example role values are masked and must not be recovered or used as value/formula-copy sources.
- For CSV tasks, write --output_path_dir/gt.csv with a header.
- For workbook tasks, write --output_path_dir/output.xlsx.
- Preserve source workbook sheets/styles when possible.
- Include directory creation and assertions that the final artifact exists.

Stable table-coding guide for every task:
1. Start from the public files under --input. Enumerate file names, suffixes, columns, dtypes, row counts, and sample values before deciding the transformation.
2. Treat the natural-language task as an ordered data workflow. Preserve the lifecycle of derived columns: when a rule creates a mapped key, later joins or groupby operations should use the derived key if the text refers to that standardized field.
3. Bind requested output columns to the final artifact exactly. If the task names output columns, create those columns in that order and avoid leaking helper columns such as temporary join keys, normalized strings, suffix artifacts, or index columns.
4. For CSV tasks, always write gt.csv with a header. For workbook tasks, always write output.xlsx. Create the output directory before writing and assert that the expected artifact exists.
5. For joins, identify left table, right table, join keys, and join type from the task text. Use left_on/right_on when equivalent public key columns have different names. Normalize only when the task requires matching messy names or when public samples show harmless whitespace/case variation. Do not drop rows unless the task calls for an inner match or filter.
6. For mapping tables, preserve the source table row order unless a later rule requests sorting. A mapping operation usually transforms values in an existing column and should not change row count.
7. For append/concat tasks, align columns by name, preserve requested derived columns on appended rows when later rules depend on them, and avoid filling unrelated fields with guessed values.
8. For groupby aggregation, keep the exact grain requested by the group keys. Use named aggregation so final column names match the task. When the task asks for count, use size unless it clearly asks to count non-null values in a specific column.
9. For pivot tasks, keep non-pivot requested metrics or grouping columns. Do not collapse multiple requested aggregates into one pivoted metric unless the task explicitly asks for only that pivot output.
10. For sort/top-k tasks, apply all sort keys and directions in order. If top/bottom/highest/lowest is requested, sort before taking head/tail. Keep stable row order only when no sort is requested.
11. For numeric transformations, distinguish sum, mean, weighted mean, ratio, percentage, z-score, min-max normalization, rank, and cumulative operations. Do not substitute one definition for another. When rounding is explicitly requested, round only the named final output columns.
12. For string formatting, avoid literal nan/None/null text in formatted output unless the task asks for it. If a required component is missing and no fallback is specified, use an empty string or preserve the original field according to the task.
13. For missing values, follow the public rule. Do not use broad fillna, dropna, drop_duplicates, or groupby.first as a shortcut unless the task explicitly specifies that policy.
14. For workbook tasks, load and save the workbook with openpyxl. Preserve sheets and styles unless the task says to create a new workbook. Only edit the requested sheet/range/cells. Preserve formulas unless the task asks to replace them.
15. For formulas, write valid Excel formulas with leading = when required. For values, write values rather than formulas. If the task asks for formatting, copy or set the corresponding style properties.
16. Keep code deterministic: no randomness, no network, no current date unless the task asks for it. Avoid absolute source paths except values provided through --input and --output_path_dir.
17. Use pandas and openpyxl APIs that are widely available. Avoid optional packages, deprecated APIs, or engine-specific behavior unless needed for the input file type.
18. Add small assertions for final artifact existence, expected output columns, and non-empty output when the task implies rows should remain. Assertions should catch code-hygiene mistakes without using gold answers.
19. Do not inspect evaluator files, hidden answers, ground truth, or parent directories. Offline scoring happens after finalization and is not part of runtime.
20. Prefer clear, compact code. The final response should contain only the script in one fenced python block.
"""

CACHE_STABLE_SYSTEM_EXTENSION = """
Reusable implementation patterns:
- CSV input discovery: use Path(args.input).iterdir() only inside the input directory. Prefer explicit file names when the task says input1.csv, input2.csv, etc. When file order matters, sort file names naturally and keep a manifest comment.
- CSV reading: use pandas.read_csv with default inference first. If a column looks like an identifier, preserve it as string when the task asks for exact codes, zip codes, account IDs, SKUs, country codes, or labels.
- Header discipline: never write pandas indexes unless the task explicitly asks for an index column. Always pass index=False for gt.csv.
- Output projection discipline: create output_cols from the task text, then build out = df[output_cols].copy(). If a requested column is missing because of suffixes, explicitly resolve it before final projection.
- Helper column discipline: temporary columns should start with _tmp_ or _join_ and must be removed before final output unless requested.
- Merge suffix discipline: after pandas merge, inspect columns ending in _x, _y, _left, _right, or custom suffixes. If the final task expects the left payload value, choose the left column. If it expects the right payload value, rename the right column intentionally.
- Mapping discipline: mapping tables often have source labels and target labels. Use dict(zip(source, target)) or merge with left_on/right_on. Preserve row count and original order after mapping unless the task includes filtering or sorting.
- Normalization discipline: normalize keys with str.strip and casefold only for matching, not for final display, unless the task asks to standardize display values.
- Composite key discipline: if the text names multiple match columns, merge on all of them. Do not merge on the first obvious id if another named key disambiguates entities.
- Join direction discipline: "keep all rows from A" means left join with A as left. "matched records" usually means inner join. "add fields from B" usually keeps A rows unless the text says matched only.
- Join validation discipline: before writing code mentally check expected row count: left joins should not shrink left rows; inner joins with unique keys should not exceed the smaller side; many-to-many joins can expand and should only be used when public text implies expansion.
- Filter discipline: apply filters after the rule that creates the filtered field. Avoid filtering earlier just because a column exists in a raw table.
- Sort discipline: sort before top-k or bottom-k. Use ascending=False for highest/largest/descending/top and ascending=True for lowest/smallest/ascending/bottom.
- Tie-break discipline: if the task gives secondary sort keys, apply all keys in one sort_values call with matching ascending flags.
- Groupby discipline: use as_index=False or reset_index so group keys remain ordinary columns. Use named aggregation to avoid MultiIndex columns.
- Aggregation naming: output aliases in the task should become final column names. avg/average/mean are mean; total/sum are sum; count/number are size unless a specific non-null column count is requested.
- Ratio discipline: check denominator from text. Percentages usually multiply by 100 only when the task asks for percent or percentage; otherwise keep fractions.
- Z-score discipline: use the requested ddof when specified. If unspecified, pandas std default ddof=1 may differ from population definitions; infer carefully from task wording.
- Rounding discipline: only round named final numeric columns when the task requests decimals, precision, or rounded output. Avoid rounding intermediate values unless specified.
- Null discipline: broad fillna can hide errors. Use fill values only when task text gives a fallback. Do not replace missing numeric values with zero unless explicitly requested.
- Dedup discipline: drop_duplicates only when the task asks for unique records or deduplication. Do not use dedup as a join-error patch.
- Cumulative discipline: for cumulative sum/rank/window operations, sort by the specified temporal or ordered key before computing the cumulative value.
- Date discipline: parse dates only for date operations. Preserve original date formatting in final output unless a formatted date output is requested.
- String formatting discipline: build formatted strings from validated components. Strip trailing separators when optional parts are absent.
- Case conversion discipline: lower/title/upper final display only when task asks for it. Key normalization should not leak into final display.
- Pivot discipline: pivot only the requested measure and keep requested index columns. Flatten columns deterministically when pivot creates MultiIndex columns.
- Melt/unpivot discipline: preserve identifier columns and rename variable/value columns to task-specified names.
- Workbook load discipline: openpyxl.load_workbook should use data_only=False when preserving formulas or writing formulas. Use data_only=True only for read-only value inspection when formulas are not being rewritten.
- Workbook save discipline: save to output/output.xlsx, not over raw input. Preserve workbook metadata and sheets by editing a loaded copy when possible.
- Workbook range discipline: target ranges should be interpreted with 1-based Excel coordinates. Do not shift row/column offsets by pandas zero-based assumptions.
- Workbook style discipline: for style tasks, copy fonts, fills, borders, alignment, number_format, and protection when preserving or extending styled regions.
- Workbook formula discipline: write formulas as strings beginning with "=" and avoid evaluating them in Python unless the task asks for values. Excel COM may recalc later; the script should still create valid formulas.
- Workbook value discipline: when the task asks to place computed values, write Python-computed values and not formulas.
- Multi-sheet discipline: inspect sheet names and edit only the requested sheet. If no sheet is specified, infer from target range and preview but avoid modifying unrelated sheets.
- Binary file discipline: do not treat .xlsx as CSV. Use openpyxl for workbook tasks and pandas only for CSV/table inputs unless pandas.read_excel is clearly appropriate.
- File path discipline: always use Path(args.input) and Path(args.output_path_dir). Do not embed local absolute paths from the prompt.
- Assertion discipline: assert output file exists, expected columns exist, and no helper columns leak. Assertions should never compare to hidden/gold values.
- Exception discipline: fail loudly on missing public columns rather than silently guessing an unrelated column.
- Code hygiene discipline: import only standard library, pandas, numpy when needed, and openpyxl for workbook tasks. Avoid obscure dependencies.
- Determinism discipline: stable sorts should use kind="mergesort" only when preserving tie order matters. Avoid random sampling or nondeterministic set ordering in output.
- Performance discipline: prefer vectorized pandas operations for table transforms. Loops are acceptable for small workbook cell ranges.
- Encoding discipline: use UTF-8 defaults and preserve Unicode strings. Do not encode/decode text manually unless fixing a public encoding issue.
- Boolean discipline: when filtering by text categories, use exact public category strings after strip unless task asks for contains/regex matching.
- Contains discipline: use str.contains only when task says contains/includes/matches pattern. Escape regex or set regex=False when matching literal substrings.
- Rank discipline: understand whether rank 1 is highest or lowest from task wording. Use method specified or deterministic tie handling.
- Top per group discipline: sort within group and groupby.head(k) for top-k per group. Global top-k is different from per-group top-k.
- Window discipline: rolling/expanding operations need explicit order and window size. Do not infer a time window without task evidence.
- Unit conversion discipline: apply conversion factors exactly from public task text or public mapping table. Preserve units in output names when requested.
- Schema drift discipline: if raw columns have whitespace or capitalization differences, strip column names once at load time only when needed, and keep a mapping to original names.
- Public-profile discipline: use sample rows and unique counts to disambiguate columns, but do not infer expected answer values from evaluator files.
- Final response discipline: return only code, because the harness extracts and runs the fenced script.
"""

FULL_SYSTEM_MESSAGE = SYSTEM_MESSAGE + "\n" + CACHE_STABLE_SYSTEM_EXTENSION


PROMPT_STABLE_PREFIX = """Generate exactly one complete Python script for a table-processing task.
The script will be executed as:

python solution.py --input <input_dir> --output_path_dir <output_dir>

Use only public input files under --input.
Never read evaluator, eval.py, gold, answer, hidden, ground_truth, parent directories, repository files, or network.
CSV/RITBench-style tasks must write --output_path_dir/gt.csv with a header.
Workbook tasks must write --output_path_dir/output.xlsx.
Include directory creation and assertions that the final artifact exists.
Return exactly one complete Python script in a fenced python block.
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


def public_finalizer_mode(value: str) -> str:
    mode = (value or "contract_only").strip().lower()
    if mode in {"legacy", "legacy_semantic", "semantic", "semantic_repair"}:
        return "legacy_semantic"
    if mode in {"off", "none", "disabled"}:
        return "off"
    return "contract_only"


def semantic_finalizer_skip_report(mode: str) -> dict[str, Any]:
    return {
        "schema_version": "dataflow.sdk_public_finalizer.v1",
        "status": "skipped",
        "mode": public_finalizer_mode(mode),
        "reason": "semantic_mutating_public_finalizers_disabled_for_general_capability",
        "claim_boundary": (
            "Contract-only runs do not use deterministic benchmark-specific CSV/workbook semantic repair. "
            "Use legacy_semantic only for historical reproduction."
        ),
    }


def extract_code(text: str) -> str:
    blocks = re.findall(r"```(?:python|py)?\s*(.*?)```", text, flags=re.IGNORECASE | re.DOTALL)
    if blocks:
        return blocks[-1].strip()
    return text.strip()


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
        PROMPT_STABLE_PREFIX
        + "\nTask objective:\n"
        + task_text
        + "\n\nPublic input files:\n"
        + json.dumps(public_manifest, ensure_ascii=False, indent=2)
        + "\n\nCompact public table/workbook profile:\n"
        + json.dumps(profile, ensure_ascii=False, indent=2)[:18000]
    )


def install_prompt_cache_patch(client: Any, *, cache_key: str, cache_retention: str) -> list[dict[str, Any]]:
    usage_events: list[dict[str, Any]] = []
    if not cache_key:
        return usage_events
    messages_resource = getattr(getattr(client, "_client", None), "messages", None)
    original_create = getattr(messages_resource, "create", None)
    if messages_resource is None or original_create is None:
        return usage_events

    async def create_with_cache(*args: Any, **kwargs: Any) -> Any:
        extra_body = dict(kwargs.pop("extra_body", {}) or {})
        extra_headers = dict(kwargs.pop("extra_headers", {}) or {})
        extra_body.setdefault("prompt_cache_key", cache_key)
        extra_body.setdefault("prompt_cache_retention", cache_retention)
        extra_headers.setdefault("anthropic-beta", "prompt-caching-2024-07-31")
        try:
            response = await original_create(*args, **kwargs, extra_body=extra_body, extra_headers=extra_headers)
        except Exception as exc:
            # Some Anthropic-compatible proxies reject non-Anthropic extension fields.
            # Fall back without the extra body so cache wiring never breaks the baseline run.
            if "prompt_cache" not in repr(exc) and "extra_body" not in repr(exc) and "unknown" not in repr(exc).lower():
                raise
            response = await original_create(*args, **kwargs)
            usage_events.append({"cache_patch": "fallback_without_extra_body", "error": repr(exc)})
            return response
        usage = getattr(response, "usage", None)
        usage_events.append(
            {
                "cache_patch": "extra_body_prompt_cache_key",
                "input_tokens": getattr(usage, "input_tokens", None),
                "output_tokens": getattr(usage, "output_tokens", None),
                "cache_creation_input_tokens": getattr(usage, "cache_creation_input_tokens", None),
                "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", None),
            }
        )
        return response

    try:
        setattr(messages_resource, "create", create_with_cache)
    except Exception as exc:
        usage_events.append({"cache_patch": "install_failed", "error": repr(exc)})
    return usage_events


async def call_autogen(
    *,
    model: str,
    api_key: str,
    base_url: str,
    prompt: str,
    max_tokens: int,
    temperature: float,
    timeout_sec: int,
    cache_key: str,
    cache_retention: str,
) -> dict[str, Any]:
    from autogen_agentchat.agents import AssistantAgent
    from autogen_ext.models.anthropic import AnthropicChatCompletionClient

    client = AnthropicChatCompletionClient(
        model=model,
        api_key=api_key,
        base_url=base_url,
        max_tokens=max_tokens,
        temperature=temperature,
        timeout=timeout_sec,
        max_retries=0,
        default_headers={"anthropic-beta": "prompt-caching-2024-07-31"} if cache_key else None,
        model_info={
            "vision": False,
            "function_calling": False,
            "json_output": False,
            "family": "claude",
            "structured_output": False,
        },
    )
    cache_usage_events = install_prompt_cache_patch(client, cache_key=cache_key, cache_retention=cache_retention)
    agent = AssistantAgent(
        "table_coder",
        model_client=client,
        system_message=FULL_SYSTEM_MESSAGE,
        model_client_stream=False,
    )
    try:
        result = await asyncio.wait_for(agent.run(task=prompt), timeout=timeout_sec)
        messages = []
        for message in result.messages:
            messages.append(
                {
                    "type": type(message).__name__,
                    "source": getattr(message, "source", ""),
                    "content": getattr(message, "content", ""),
                }
            )
        final_text = ""
        for message in reversed(messages):
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                final_text = content
                break
        return {"ok": True, "text": final_text, "messages": messages, "cache_usage_events": cache_usage_events}
    finally:
        await client.close()


def run_one(
    *,
    dataset: str,
    dataset_root: Path,
    task_id: str,
    out_root: Path,
    model: str,
    api_key: str,
    base_url: str,
    max_tokens: int,
    temperature: float,
    request_timeout: int,
    exec_timeout: int,
    cache_key: str,
    cache_retention: str,
    finalizer_mode: str,
    spreadsheetbench_data_root: Path,
    spreadsheetbench_eval_path: Path,
    excel_recalc: bool,
) -> dict[str, Any]:
    task_dir = dataset_root / task_id
    run_dir = (out_root / dataset / task_id).resolve()
    workspace_dir = run_dir / "workspace"
    attempt_dir = run_dir / "attempt_1"
    output_dir = attempt_dir / "output"
    started = time.time()
    task_text = load_task_text(task_dir)
    manifest = _copy_inputs(
        raw_inputs(task_dir),
        workspace_dir,
        task_objective=task_text,
        isolation_report_path=run_dir / "sheet_role_isolation_report.json",
    )
    profile = _build_public_profile(manifest, task_text)
    prompt = build_prompt(task_text, manifest, profile)
    write_json(
        run_dir / "prompt_manifest.json",
        {"system": FULL_SYSTEM_MESSAGE, "prompt": prompt, "prompt_sha256": sha256_text(prompt)},
    )
    try:
        response = asyncio.run(
            call_autogen(
                model=model,
                api_key=api_key,
                base_url=base_url,
                prompt=prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout_sec=request_timeout,
                cache_key=cache_key,
                cache_retention=cache_retention,
            )
        )
        raw_text = str(response.get("text") or "")
        code = extract_code(raw_text)
    except Exception as exc:
        response = {"ok": False, "error": repr(exc), "messages": []}
        raw_text = ""
        code = ""
    attempt_dir.mkdir(parents=True, exist_ok=True)
    (attempt_dir / "raw_response.txt").write_text(raw_text, encoding="utf-8")
    script_path = attempt_dir / "solution.py"
    script_path.write_text(code, encoding="utf-8")
    hygiene_path = attempt_dir / "solution.hygiene.py"
    hygiene = review_generated_script(
        script_path,
        raw_paths=[Path(item["workspace_path"]) for item in manifest],
        task_objective=task_text,
        patched_script_path=hygiene_path,
    )
    execution_script = hygiene_path if hygiene_path.exists() else script_path
    execution = run_solution_script(
        script_path=execution_script,
        input_dir=workspace_dir,
        output_dir=output_dir,
        timeout_sec=exec_timeout,
    )
    mode = public_finalizer_mode(finalizer_mode)
    if mode == "legacy_semantic":
        finalizer_reports = [
            finalize_public_csv_output(
                task_objective=task_text,
                processed_files=execution.output_files,
                raw_paths=[Path(item["workspace_path"]) for item in manifest],
            ),
            finalize_public_workbook_output(
                task_objective=task_text,
                processed_files=execution.output_files,
                raw_paths=[Path(item["workspace_path"]) for item in manifest],
                workbook_task_contract={},
            ),
        ]
        for report in finalizer_reports:
            if isinstance(report, dict):
                report.setdefault("mode", "legacy_semantic")
                report.setdefault(
                    "claim_boundary",
                    "Legacy semantic finalizer mutates outputs and must not be counted as pure prompt/general capability.",
                )
    else:
        finalizer_reports = [semantic_finalizer_skip_report(mode)]
    output_files = [str(path) for path in output_dir.rglob("*") if path.is_file()]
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
        "schema_version": "processing_sdk_cc.internal.autogen_baseline.row.v1",
        "created_at": utc_now(),
        "framework": "autogen",
        "dataset": dataset,
        "task_id": task_id,
        "model": model,
        "public_finalizer_mode": mode,
        "prompt_cache_key": cache_key,
        "runtime_success": execution.returncode == 0 and bool(output_files),
        "offline_success": bool(benchmark.get("success")),
        "offline_score": float(benchmark.get("score") or 0.0),
        "elapsed_sec": time.time() - started,
        "run_dir": str(run_dir),
        "raw_response_path": str(attempt_dir / "raw_response.txt"),
        "script_path": str(execution_script),
        "output_files": output_files,
        "autogen_response": response,
        "hygiene_report": hygiene.to_dict(),
        "execution_result": execution.to_dict(),
        "finalizer_reports": finalizer_reports,
        "benchmark_report": benchmark,
    }
    write_json(run_dir / "autogen_row.json", row)
    return row


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fields = [
        "framework",
        "dataset",
        "task_id",
        "model",
        "public_finalizer_mode",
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
    parser = argparse.ArgumentParser(description="Run an AutoGen one-shot coding baseline with aligned sandbox/scoring.")
    parser.add_argument("--dataset", choices=["ritbench", "spreadsheetbench"], required=True)
    parser.add_argument("--dataset-root", default="")
    parser.add_argument("--tasks", nargs="*", default=[])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--output-root", default=str(DEFAULT_OUT_ROOT / utc_now().replace(":", "").replace("+", "Z")))
    parser.add_argument("--model", default=os.getenv("DF_PROCESSING_SDK_MODEL", "claude-sonnet-4-6-thinking"))
    parser.add_argument("--base-url", default=default_config.base_url or "http://127.0.0.1:18080")
    parser.add_argument("--api-key", default=default_config.api_key)
    parser.add_argument("--max-workers", type=int, default=1)
    parser.add_argument("--max-tokens", type=int, default=12000)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--request-timeout", type=int, default=240)
    parser.add_argument("--exec-timeout", type=int, default=600)
    parser.add_argument("--prompt-cache-key", default=os.getenv("DF_PROMPT_CACHE_KEY", "dataflow-table-autogen-baseline-v1"))
    parser.add_argument("--prompt-cache-retention", default=os.getenv("DF_PROMPT_CACHE_RETENTION", "24h"))
    parser.add_argument(
        "--public-finalizer-mode",
        choices=["contract_only", "legacy_semantic", "off"],
        default=default_config.public_finalizer_mode,
        help="Use contract_only for general-capability baselines; legacy_semantic is historical reproduction only.",
    )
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
                api_key=args.api_key,
                base_url=args.base_url,
                max_tokens=args.max_tokens,
                temperature=args.temperature,
                request_timeout=args.request_timeout,
                exec_timeout=args.exec_timeout,
                cache_key=args.prompt_cache_key,
                cache_retention=args.prompt_cache_retention,
                finalizer_mode=args.public_finalizer_mode,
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
                        "framework": "autogen",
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
        "schema_version": "processing_sdk_cc.internal.autogen_baseline.summary.v1",
        "created_at": utc_now(),
        "framework": "autogen",
        "dataset": args.dataset,
        "task_count": len(rows),
        "offline_success": success,
        "offline_accuracy": success / len(rows) if rows else 0.0,
        "runtime_success": sum(1 for row in rows if row.get("runtime_success")),
        "model": args.model,
        "public_finalizer_mode": public_finalizer_mode(args.public_finalizer_mode),
        "general_capability_boundary": (
            "contract_only/off summaries do not use semantic-mutating public finalizers; "
            "legacy_semantic summaries are historical reproduction diagnostics only."
        ),
        "output_root": str(out_root),
        "rows": rows,
    }
    write_json(out_root / args.dataset / "summary.json", summary)
    write_csv(out_root / args.dataset / "summary.csv", rows)
    print(json.dumps({k: v for k, v in summary.items() if k != "rows"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
