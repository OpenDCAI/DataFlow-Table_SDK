from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from .citbench_dataset import (
    CITBenchCase,
    citbench_public_digest,
    load_citbench_offline_cases,
    select_citbench_cases,
)


PILOT_ID = "citbench-style-source50-v1"
PILOT_SCORE_CONTRACT = "citbench.repository-construction-exact.v1"


def build_citbench_pilot(source_root: str | Path, output_root: str | Path) -> dict[str, Any]:
    source = Path(source_root).expanduser().resolve()
    target = Path(output_root).expanduser().resolve()
    manifest_path = target / "pilot_manifest.json"
    if manifest_path.is_file():
        manifest = _read_json(manifest_path)
        cases = load_citbench_offline_cases(target)
        if manifest.get("public_digest") != citbench_public_digest(cases):
            raise ValueError("Frozen CITBench pilot files changed after construction")
        return manifest
    if target.exists():
        raise FileExistsError(f"Pilot directory exists without a manifest: {target}")

    builders: tuple[
        tuple[str, str, str, Callable[[Path], tuple[str, list[pd.DataFrame], pd.DataFrame]]],
        ...,
    ] = (
        ("RT", "RT-S-E", "base-beers-abv", _base_beers),
        ("RT", "RT-S-H", "complex-airbnb-rules", _complex_airbnb),
        ("SA", "SA-M-E", "multi-input-invoice-augmentation", _multi_input_invoices),
        ("LT", "LT-S-H", "multi-step-spotify-summary", _multi_step_spotify),
    )
    source_files = {
        "Standard/beers.csv": source / "data" / "Standard" / "beers.csv",
        "Standard/airbnb.csv": source / "data" / "Standard" / "airbnb.csv",
        "Large/invoices.csv": source / "data" / "Large" / "invoices.csv",
        "Modest/spotify.csv": source / "data" / "Modest" / "spotify.csv",
    }
    missing = [name for name, path in source_files.items() if not path.is_file()]
    if missing:
        raise FileNotFoundError("Missing official CITBench source tables: " + ", ".join(missing))

    for category, template, instance, builder in builders:
        instruction, inputs, gold = builder(source)
        _write_case(target, category, template, instance, instruction, inputs, gold)
    cases = load_citbench_offline_cases(target)
    manifest = {
        "schema_version": "tableflow.processing.citbench-pilot-dataset.v1",
        "pilot_id": PILOT_ID,
        "official_paper_comparable": False,
        "purpose": "low-cost dataset-fit diagnostic before official frozen tasks are available",
        "construction": "deterministic human-authored rules over CITBench's released source tables",
        "official_elements_reused": [
            "released source tables",
            "offline category and difficulty structure",
            "task.json/src/input*.csv/src/gt.csv layout",
            "repository construction-time exact result comparison semantics",
        ],
        "case_count": len(cases),
        "task_uids": [case.uid for case in cases],
        "public_digest": citbench_public_digest(cases),
        "source_files": {
            name: {"path": str(path), "sha256": _sha256_file(path)}
            for name, path in source_files.items()
        },
    }
    _write_json(manifest_path, manifest)
    return manifest


def score_citbench_pilot_condition(
    dataset_root: str | Path,
    condition_root: str | Path,
) -> dict[str, Any]:
    condition = Path(condition_root).expanduser().resolve()
    manifest = _read_json(condition / "manifest.json")
    task_uids = manifest.get("task_uids")
    if not isinstance(task_uids, list) or not task_uids:
        raise ValueError("CITBench pilot run manifest has no frozen task order")
    cases = select_citbench_cases(
        load_citbench_offline_cases(dataset_root),
        task_uids=task_uids,
    )
    if manifest.get("dataset_public_digest") != citbench_public_digest(cases):
        raise ValueError("CITBench pilot dataset does not match the run manifest")
    rows: list[dict[str, Any]] = []
    for case in cases:
        prediction = condition / "results" / case.uid / "gt.csv"
        if not prediction.is_file():
            rows.append(
                {
                    "task_uid": case.uid,
                    "artifact": False,
                    "structure_match": False,
                    "exact_match": False,
                    "error": "No result artifact",
                }
            )
            continue
        result = compare_like_citbench_construction(case.gold_paths[0], prediction)
        rows.append({"task_uid": case.uid, "artifact": True, **result})
    total = len(rows)
    report = {
        "schema_version": "tableflow.processing.citbench-pilot-score.v1",
        "pilot_id": PILOT_ID,
        "backend": manifest.get("backend"),
        "model": manifest.get("model"),
        "sdk_variant": manifest.get("sdk_variant"),
        "task_count": total,
        "artifact_rate": sum(row["artifact"] for row in rows) / total,
        "structure_match_rate": sum(row["structure_match"] for row in rows) / total,
        "exact_completion_rate": sum(row["exact_match"] for row in rows) / total,
        "score_contract": PILOT_SCORE_CONTRACT,
        "official_paper_comparable": False,
        "paper_metric_missing": "The released repository does not include Level-Accuracy.",
        "rows": rows,
    }
    score_root = condition / "scores" / "construction-exact"
    _write_json(score_root / "report.json", report)
    return report


def compare_like_citbench_construction(
    gold_path: str | Path,
    prediction_path: str | Path,
) -> dict[str, Any]:
    try:
        gold = pd.read_csv(gold_path)
        result = pd.read_csv(prediction_path)
    except Exception as exc:
        return {
            "structure_match": False,
            "exact_match": False,
            "error": f"CSV read failed: {type(exc).__name__}: {exc}",
        }
    if set(gold.columns) != set(result.columns) or len(gold) != len(result):
        return {
            "structure_match": False,
            "exact_match": False,
            "error": "Row or column structure mismatch",
        }
    columns = sorted(gold.columns)
    try:
        gold = gold[columns].sort_values(by=columns).reset_index(drop=True)
        result = result[columns].sort_values(by=columns).reset_index(drop=True)
    except Exception:
        gold = gold[columns].reset_index(drop=True)
        result = result[columns].reset_index(drop=True)
    if gold.equals(result):
        return {"structure_match": True, "exact_match": True, "error": None}
    numeric = list(gold.select_dtypes(include=["float64", "float32"]).columns)
    non_numeric = [column for column in columns if column not in numeric]
    numeric_match = True
    if numeric:
        try:
            numeric_match = bool(
                ((gold[numeric] - result[numeric]).abs() < 1e-6).all().all()
            )
        except Exception:
            numeric_match = False
    non_numeric_match = not non_numeric or gold[non_numeric].equals(result[non_numeric])
    exact = bool(numeric_match and non_numeric_match)
    return {
        "structure_match": True,
        "exact_match": exact,
        "error": None if exact else "Table content mismatch",
    }


def _base_beers(root: Path) -> tuple[str, list[pd.DataFrame], pd.DataFrame]:
    source = pd.read_csv(root / "data" / "Standard" / "beers.csv").head(80)
    data = source[["id", "name", "style", "abv", "ibu", "ounces"]].copy()
    gold = data.copy()
    gold["abv_percent"] = (gold["abv"] * 100).round(2)
    instruction = (
        "I need a table processing code for a row-to-row transformation task.\n"
        "Input files: 1 .csv file named input.csv.\n"
        "Processing rules:\n"
        "1. Keep the columns id, name, style, abv, ibu, and ounces in that order.\n"
        "2. Add a final column named abv_percent equal to abv multiplied by 100, rounded to 2 decimal places. Preserve missing values.\n"
        "3. Preserve the input row order.\n"
        "Output file: gt.csv (with headers)."
    )
    return instruction, [data], gold


def _complex_airbnb(root: Path) -> tuple[str, list[pd.DataFrame], pd.DataFrame]:
    columns = [
        "rownames",
        "price",
        "rating",
        "reviews",
        "room_type",
        "accommodates",
        "neighborhood",
        "district",
    ]
    data = pd.read_csv(root / "data" / "Standard" / "airbnb.csv").head(160)[columns]
    gold = data[
        (data["rating"] >= 4.5)
        & (data["reviews"] >= 8)
        & (data["accommodates"] >= 2)
    ].copy()
    gold["price_per_guest"] = (gold["price"] / gold["accommodates"]).round(2)
    gold["quality_band"] = "Standard"
    premium = (gold["rating"] >= 5.0) & (gold["price_per_guest"] <= 30)
    value = (~premium) & (gold["rating"] >= 4.5) & (gold["price_per_guest"] <= 40)
    gold.loc[premium, "quality_band"] = "Premium"
    gold.loc[value, "quality_band"] = "Value"
    gold = gold[
        columns + ["price_per_guest", "quality_band"]
    ].sort_values(["quality_band", "price_per_guest", "rownames"], kind="stable")
    instruction = (
        "I need a table processing code for a complex-rule transformation task.\n"
        "Input files: 1 .csv file named input.csv.\n"
        "Processing rules:\n"
        "1. Keep rows where rating is at least 4.5, reviews is at least 8, and accommodates is at least 2.\n"
        "2. Add price_per_guest as price divided by accommodates, rounded to 2 decimal places.\n"
        "3. Add quality_band. Use Premium when rating is at least 5.0 and price_per_guest is at most 30; otherwise use Value when rating is at least 4.5 and price_per_guest is at most 40; use Standard for all remaining rows.\n"
        "4. Keep the original columns in their original order, followed by price_per_guest and quality_band.\n"
        "5. Sort ascending by quality_band, then price_per_guest, then rownames.\n"
        "Output file: gt.csv (with headers)."
    )
    return instruction, [data], gold


def _multi_input_invoices(root: Path) -> tuple[str, list[pd.DataFrame], pd.DataFrame]:
    source = pd.read_csv(root / "data" / "Large" / "invoices.csv").head(80)
    transactions = source[
        ["InvoiceId", "ProductId", "Quantity", "Sales", "Discount"]
    ].copy()
    products = pd.DataFrame({"ProductId": sorted(transactions["ProductId"].unique())})
    products["ProductGroup"] = products["ProductId"].map(lambda value: f"G{value % 4}")
    products["TargetSales"] = ((products["ProductId"] % 10) + 1) * 100000
    gold = transactions.merge(products, on="ProductId", how="left", validate="many_to_one")
    gold["NetSales"] = (gold["Sales"] * (1 - gold["Discount"])).round(2)
    gold["SalesVariance"] = (gold["NetSales"] - gold["TargetSales"]).round(2)
    gold = gold[
        [
            "InvoiceId",
            "ProductId",
            "ProductGroup",
            "Quantity",
            "Sales",
            "Discount",
            "TargetSales",
            "NetSales",
            "SalesVariance",
        ]
    ].sort_values("InvoiceId", kind="stable")
    instruction = (
        "I need a table processing code for a multi-input schema augmentation task.\n"
        "Input files: 2 .csv files named input1.csv and input2.csv. input1 is the transaction table and input2 is the product lookup table.\n"
        "Processing rules:\n"
        "1. Left join input1 with input2 on ProductId; each ProductId appears once in input2.\n"
        "2. Add NetSales as Sales multiplied by (1 - Discount), rounded to 2 decimal places.\n"
        "3. Add SalesVariance as NetSales minus TargetSales, rounded to 2 decimal places.\n"
        "4. Output columns in this exact order: InvoiceId, ProductId, ProductGroup, Quantity, Sales, Discount, TargetSales, NetSales, SalesVariance.\n"
        "5. Sort ascending by InvoiceId.\n"
        "Output file: gt.csv (with headers)."
    )
    return instruction, [transactions, products], gold


def _multi_step_spotify(root: Path) -> tuple[str, list[pd.DataFrame], pd.DataFrame]:
    columns = [
        "track_id",
        "title",
        "artist",
        "popularity",
        "genre",
        "energy",
        "danceability",
        "duration_ms",
    ]
    data = pd.read_csv(root / "data" / "Modest" / "spotify.csv").head(220)[columns]
    rows = data[
        (data["popularity"] >= 45)
        & data["duration_ms"].between(160000, 300000, inclusive="both")
    ].copy()
    rows["duration_min"] = (rows["duration_ms"] / 60000).round(2)
    rows["energy_class"] = "Low"
    rows.loc[rows["energy"] >= 50, "energy_class"] = "Medium"
    rows.loc[rows["energy"] >= 75, "energy_class"] = "High"
    gold = rows.groupby(["genre", "energy_class"], as_index=False).agg(
        track_count=("track_id", "size"),
        avg_popularity=("popularity", "mean"),
        avg_duration_min=("duration_min", "mean"),
    )
    gold = gold[gold["track_count"] >= 2].copy()
    gold["avg_popularity"] = gold["avg_popularity"].round(2)
    gold["avg_duration_min"] = gold["avg_duration_min"].round(2)
    gold = gold.sort_values(
        ["track_count", "genre", "energy_class"],
        ascending=[False, True, True],
        kind="stable",
    )
    instruction = (
        "I need a table processing code for a multi-step layout transformation task.\n"
        "Input files: 1 .csv file named input.csv.\n"
        "Processing rules:\n"
        "1. Keep rows with popularity at least 45 and duration_ms between 160000 and 300000 inclusive.\n"
        "2. Compute duration_min as duration_ms divided by 60000, rounded to 2 decimal places.\n"
        "3. Classify energy as High when energy is at least 75, Medium when it is at least 50 but below 75, and Low otherwise.\n"
        "4. Group by genre and energy_class. Calculate track_count, average popularity, and average duration_min. Round both averages to 2 decimal places.\n"
        "5. Keep only groups whose track_count is at least 2.\n"
        "6. Output columns genre, energy_class, track_count, avg_popularity, avg_duration_min in that order. Sort by track_count descending, genre ascending, and energy_class ascending.\n"
        "Output file: gt.csv (with headers)."
    )
    return instruction, [data], gold


def _write_case(
    root: Path,
    category: str,
    template: str,
    instance: str,
    instruction: str,
    inputs: list[pd.DataFrame],
    gold: pd.DataFrame,
) -> None:
    task = root / "output" / "task" / category / template / instance
    src = task / "src"
    src.mkdir(parents=True)
    _write_json(task / "task.json", {"task": {"target_en": instruction}})
    for index, frame in enumerate(inputs, start=1):
        name = "input.csv" if len(inputs) == 1 else f"input{index}.csv"
        frame.to_csv(src / name, index=False, encoding="utf-8", lineterminator="\n")
    gold.to_csv(src / "gt.csv", index=False, encoding="utf-8", lineterminator="\n")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected JSON object: {path}")
    return value


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)
