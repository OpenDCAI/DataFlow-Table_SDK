from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any


PUBLIC_FIELDS = {
    "id",
    "instruction",
    "instruction_type",
    "spreadsheet_path",
    "answer_position",
    "answer_sheet",
    "data_position",
}


def build_spreadsheetbench_processing_dataset(
    *,
    source_root: str | Path,
    output_root: str | Path,
    limit: int | None = None,
    task_ids: list[str] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    source = Path(source_root).expanduser().resolve()
    output = Path(output_root).expanduser().resolve()
    dataset_json = source / "dataset.json"
    if not dataset_json.is_file():
        raise FileNotFoundError(f"SpreadsheetBench dataset.json not found: {dataset_json}")
    if output.exists() and any(output.iterdir()) and not overwrite:
        raise FileExistsError(f"output_root already exists and is not empty: {output}")
    if overwrite and output.exists():
        _safe_clear_output_root(output)
    output.mkdir(parents=True, exist_ok=True)

    records = json.loads(dataset_json.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise ValueError("SpreadsheetBench dataset.json must be a list of records")
    selected = _select_records(records, limit=limit, task_ids=task_ids)
    tasks = []
    skipped = []
    for record in selected:
        try:
            task = _materialize_task(record, source=source, output=output)
            tasks.append(task)
        except Exception as exc:
            skipped.append({"id": record.get("id"), "error": repr(exc)})

    manifest = {
        "schema_version": "p5.spreadsheetbench_processing_adapter.v1",
        "source_root": str(source),
        "output_root": str(output),
        "task_count": len(tasks),
        "skipped_count": len(skipped),
        "tasks": tasks,
        "skipped": skipped,
        "guardrails": {
            "copies_init_workbook_only": True,
            "copies_golden_workbook": False,
            "creates_eval_script": False,
            "reads_official_outputs": False,
            "reads_answer_values": False,
            "uses_public_target_location_metadata": True,
        },
    }
    (output / "adapter_manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return manifest


def _select_records(
    records: list[dict[str, Any]],
    *,
    limit: int | None,
    task_ids: list[str] | None,
) -> list[dict[str, Any]]:
    id_filter = {str(item) for item in task_ids or []}
    selected = [
        record
        for record in records
        if isinstance(record, dict) and (not id_filter or str(record.get("id")) in id_filter)
    ]
    if limit is not None:
        selected = selected[: max(0, limit)]
    return selected


def _materialize_task(record: dict[str, Any], *, source: Path, output: Path) -> dict[str, Any]:
    task_id = str(record.get("id") or "").strip()
    if not task_id:
        raise ValueError("record is missing id")
    spreadsheet_path = str(record.get("spreadsheet_path") or "").strip()
    if not spreadsheet_path:
        raise ValueError(f"record {task_id} is missing spreadsheet_path")
    workbook_dir = (source / spreadsheet_path).resolve()
    if not _is_relative_to(workbook_dir, source):
        raise ValueError(f"record {task_id} spreadsheet_path escapes source root")
    init_workbook = _find_init_workbook(workbook_dir)
    task_dir = output / _safe_task_dir_name(task_id)
    raw_dir = task_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    copied_workbook = raw_dir / "input.xlsx"
    shutil.copy2(init_workbook, copied_workbook)
    task_meta = _task_meta(record, copied_workbook.name)
    (task_dir / "task_meta.json").write_text(
        json.dumps(task_meta, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return {
        "task_id": task_id,
        "task_dir": str(task_dir),
        "raw_files": [copied_workbook.name],
        "source_init_workbook": str(init_workbook),
        "input_sha256": _file_sha256(copied_workbook),
        "instruction_type": record.get("instruction_type"),
    }


def _task_meta(record: dict[str, Any], workbook_name: str) -> dict[str, Any]:
    public_record = {key: record.get(key) for key in sorted(PUBLIC_FIELDS) if key in record}
    answer_sheet = record.get("answer_sheet")
    answer_position = record.get("answer_position")
    data_position = record.get("data_position")
    target = str(record.get("instruction") or "").strip()
    location_hint = []
    if answer_sheet:
        location_hint.append(f"Target sheet: {answer_sheet}.")
    if answer_position:
        location_hint.append(f"Target range: {answer_position}.")
    if data_position:
        location_hint.append(f"Relevant data range hint: {data_position}.")
    if location_hint:
        target = "\n".join([target, *location_hint])
    return {
        "target_en": target,
        "score_rule": (
            "SpreadsheetBench public adapter task. Produce an updated workbook under the output directory. "
            "Official SpreadsheetBench scoring is isolated in BenchmarkReporter and must not drive repair."
        ),
        "source_format": "SpreadsheetBench dataset.json/spreadsheet converted for DataFlow-Table processing CLI.",
        "raw_files": [workbook_name],
        "spreadsheetbench_public_meta": public_record,
        "guardrails": {
            "contains_answer_values": False,
            "contains_golden_workbook_path": False,
            "official_evaluator_available_to_agent": False,
        },
    }


def _find_init_workbook(workbook_dir: Path) -> Path:
    if not workbook_dir.is_dir():
        raise FileNotFoundError(f"spreadsheet directory not found: {workbook_dir}")
    candidates = sorted(
        path
        for path in workbook_dir.iterdir()
        if path.is_file()
        and path.suffix.lower() in {".xlsx", ".xlsm", ".xls"}
        and "init" in path.stem.lower()
        and "gold" not in path.stem.lower()
        and "answer" not in path.stem.lower()
    )
    if not candidates:
        raise FileNotFoundError(f"no init workbook found under {workbook_dir}")
    return candidates[0]


def _safe_task_dir_name(task_id: str) -> str:
    return "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in task_id)


def _safe_clear_output_root(output: Path) -> None:
    resolved = output.resolve()
    if not resolved.name or resolved.anchor == str(resolved):
        raise ValueError(f"refusing to clear unsafe output root: {resolved}")
    for item in resolved.iterdir():
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Convert SpreadsheetBench public records to processing task dirs.")
    parser.add_argument("--source-root", required=True)
    parser.add_argument("--output-root", required=True)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--task-id", action="append", default=[])
    parser.add_argument("--overwrite", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    manifest = build_spreadsheetbench_processing_dataset(
        source_root=args.source_root,
        output_root=args.output_root,
        limit=args.limit,
        task_ids=args.task_id or None,
        overwrite=args.overwrite,
    )
    print(json.dumps(manifest, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
