from __future__ import annotations

import argparse
import json
import textwrap
import urllib.request
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUT = ROOT / "artifacts" / "real_table_smoke_20260620" / "tasks"
CARS_URL = "https://raw.githubusercontent.com/vega/vega-datasets/main/data/cars.json"
COVID_VACCINE_URL = "https://ourworldindata.org/grapher/share-people-fully-vaccinated-covid.csv"


EVAL_TEMPLATE = r'''
from __future__ import annotations

from pathlib import Path
import pandas as pd
from pandas.testing import assert_frame_equal


def _pick_output_csv(output_files):
    for raw in output_files or []:
        path = Path(raw)
        if path.name.lower() == "gt.csv" and path.is_file():
            return path
    for raw in output_files or []:
        path = Path(raw)
        if path.suffix.lower() == ".csv" and path.is_file():
            return path
    return None


def evaluate(output_files) -> float:
    pred_path = _pick_output_csv(output_files)
    if pred_path is None:
        return 0.0
    gold_path = Path(__file__).resolve().parent / "gold" / "gt.csv"
    try:
        pred = pd.read_csv(pred_path)
        gold = pd.read_csv(gold_path)
        pred.columns = [str(col).lstrip("\ufeff") for col in pred.columns]
        gold.columns = [str(col).lstrip("\ufeff") for col in gold.columns]
    except Exception:
        return 0.0
    if list(pred.columns) != list(gold.columns) or pred.shape != gold.shape:
        return 0.0
    try:
        assert_frame_equal(pred, gold, check_dtype=False, check_exact=False, rtol=1e-6, atol=1e-6)
    except AssertionError:
        return 0.0
    return 1.0
'''


def download(url: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.stat().st_size > 0:
        return
    request = urllib.request.Request(url, headers={"User-Agent": "DataFlow-Table real-table-smoke/1.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        path.write_bytes(response.read())


def write_task(task_dir: Path, task_text: str, raw_files: list[Path], gold: pd.DataFrame) -> None:
    (task_dir / "raw").mkdir(parents=True, exist_ok=True)
    (task_dir / "gold").mkdir(parents=True, exist_ok=True)
    for source in raw_files:
        target = task_dir / "raw" / source.name
        if source.resolve() != target.resolve():
            target.write_bytes(source.read_bytes())
    gold.to_csv(task_dir / "gold" / "gt.csv", index=False)
    (task_dir / "eval.py").write_text(EVAL_TEMPLATE.strip() + "\n", encoding="utf-8")
    (task_dir / "task_meta.json").write_text(
        json.dumps(
            {
                "target_en": task_text,
                "score_rule": "Return 1.0 only when gt.csv matches the generated public-task gold exactly.",
                "source_format": "Real public tabular smoke task generated for tableflow.processing.internal.",
                "raw_files": [path.name for path in raw_files],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def build_tasks(out_dir: Path) -> None:
    source_dir = out_dir / "_sources"
    cars_path = source_dir / "cars.csv"
    cars_json_path = source_dir / "cars_vega.json"
    vaccine_path = source_dir / "share_people_fully_vaccinated_covid.csv"
    download(CARS_URL, cars_json_path)
    download(COVID_VACCINE_URL, vaccine_path)

    cars = pd.read_json(cars_json_path)
    cars = cars.rename(
        columns={
            "Name": "name",
            "Miles_per_Gallon": "economy (mpg)",
            "Cylinders": "cylinders",
            "Displacement": "displacement (cc)",
            "Horsepower": "power (hp)",
            "Weight_in_lbs": "weight (lb)",
            "Acceleration": "0-60 mph (s)",
            "Year": "year",
            "Origin": "origin",
        }
    )
    cars["year"] = pd.to_datetime(cars["year"]).dt.year
    cars.to_csv(cars_path, index=False)
    power_col = "power (hp)"
    economy_col = "economy (mpg)"
    origin_col = "origin"
    year_col = "year"

    region_map = pd.DataFrame(
        [
            {"origin": "USA", "region_class": "domestic"},
            {"origin": "Europe", "region_class": "imported"},
            {"origin": "Japan", "region_class": "imported"},
        ]
    )
    region_path = source_dir / "origin_region_map.csv"
    region_map.to_csv(region_path, index=False)

    filtered = cars[(cars[power_col].notna()) & (cars[economy_col].notna()) & (cars[power_col] >= 100)].copy()
    filtered["efficiency_score"] = filtered[economy_col] / filtered["cylinders"]
    gold1 = (
        filtered.groupby(origin_col, as_index=False)
        .agg(
            car_count=("name", "count"),
            avg_efficiency_score=("efficiency_score", "mean"),
            max_horsepower=(power_col, "max"),
        )
        .assign(avg_efficiency_score=lambda df: df["avg_efficiency_score"].round(3))
        .sort_values(["avg_efficiency_score", origin_col], ascending=[False, True])
        .reset_index(drop=True)
    )
    write_task(
        out_dir / "cars_efficiency_by_origin",
        textwrap.dedent(
            """
            Use the public cars.csv table. Keep rows with non-missing economy and power where power (hp) is at least 100.
            Add efficiency_score = economy (mpg) / cylinders. Group by origin and output:
            origin, car_count, avg_efficiency_score rounded to 3 decimals, max_horsepower.
            Sort by avg_efficiency_score descending, then origin ascending. Write gt.csv with a header.
            """
        ).strip(),
        [cars_path],
        gold1,
    )

    cars_with_region = cars.merge(region_map, on="origin", how="left")
    gold2 = (
        cars_with_region[cars_with_region[economy_col].notna()]
        .groupby(["region_class", year_col], as_index=False)
        .agg(avg_mpg=(economy_col, "mean"), car_count=("name", "count"))
        .assign(avg_mpg=lambda df: df["avg_mpg"].round(2))
        .sort_values(["region_class", year_col], ascending=[True, True])
        .reset_index(drop=True)
    )
    write_task(
        out_dir / "cars_region_year_join",
        textwrap.dedent(
            """
            Use cars.csv and origin_region_map.csv. Join cars.csv with the mapping table by origin.
            For rows with non-missing economy (mpg), group by region_class and year.
            Output region_class, year, avg_mpg rounded to 2 decimals, and car_count.
            Sort by region_class ascending and year ascending. Write gt.csv with a header.
            """
        ).strip(),
        [cars_path, region_path],
        gold2,
    )

    vaccine = pd.read_csv(vaccine_path)
    date_col = next((col for col in ["Day", "Date", "Year"] if col in vaccine.columns), "Year")
    value_col = [col for col in vaccine.columns if col not in {"Entity", "Code", date_col}][0]
    vaccine = vaccine[vaccine["Code"].notna() & ~vaccine["Code"].astype(str).str.startswith("OWID_")].copy()
    vaccine = vaccine[vaccine[value_col].notna()].copy()
    vaccine[date_col] = pd.to_datetime(vaccine[date_col])
    latest = vaccine.sort_values(["Entity", date_col]).groupby(["Entity", "Code"], as_index=False).tail(1)
    gold3 = (
        latest[["Entity", "Code", date_col, value_col]]
        .rename(columns={"Entity": "country", "Code": "iso_code", date_col: "latest_date", value_col: "fully_vaccinated_share"})
        .assign(
            latest_date=lambda df: df["latest_date"].dt.strftime("%Y-%m-%d"),
            fully_vaccinated_share=lambda df: df["fully_vaccinated_share"].round(2),
        )
        .sort_values(["fully_vaccinated_share", "country"], ascending=[False, True])
        .head(15)
        .reset_index(drop=True)
    )
    write_task(
        out_dir / "owid_vaccine_latest_top15",
        textwrap.dedent(
            """
            Use the public COVID vaccination CSV. Ignore aggregate rows whose Code starts with OWID_ and rows with missing Code.
            For each country, keep the latest non-missing vaccination share record.
            Output country, iso_code, latest_date in YYYY-MM-DD format, and fully_vaccinated_share rounded to 2 decimals.
            Sort by fully_vaccinated_share descending, then country ascending, and keep the top 15 rows.
            Write gt.csv with a header.
            """
        ).strip(),
        [vaccine_path],
        gold3,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Build real public table smoke tasks.")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUT))
    args = parser.parse_args()
    out_dir = Path(args.output_dir)
    build_tasks(out_dir)
    print(json.dumps({"output_dir": str(out_dir), "tasks": sorted(path.name for path in out_dir.iterdir() if path.is_dir() and not path.name.startswith("_"))}, indent=2))


if __name__ == "__main__":
    main()
