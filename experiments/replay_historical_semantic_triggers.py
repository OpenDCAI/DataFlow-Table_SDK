"""Check new triggers on two archived SQLs and their original public sources."""

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch

import duckdb
import pandas as pd

from tableflow.extraction.core.semantic_observations import inspect_sql_activity

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    output = parser.parse_args().output
    if output.exists():
        raise ValueError("Historical replay needs a fresh evidence path")
    results = []
    with patch("requests.sessions.Session.request", side_effect=AssertionError("Offline historical audit")):
        plan = read(ROOT / "runs/bird_sql_20261026/source_pair_r2/plan.json")
        record_file = ROOT / "runs/bird_sql_20261026/source_pair_r2/trials/current/89/record.json"
        record = read(record_file)
        database = Path(plan["data_root"]) / "dev_databases/financial/financial.sqlite"
        assert digest(database) == plan["database_sha256"]["financial"]
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            samples = {name: pd.read_sql_query('SELECT * FROM "' + name + '" LIMIT 128', connection)
                       for name in ("account", "district")}
        report = inspect_sql_activity(record["predicted_sql"], samples)
        results.append({"task": "BIRD-SQL/89", "record_sha256": digest(record_file),
                        "public_database_hash_verified": True, "activity": report})
        canonical = read(ROOT / "runs/spider33_20261027/ordering_fixed62_infra_once_r1/combined_report.json")
        job = next(job for job in canonical["jobs"] if job["task_id"] == "movie_recomm001")
        summary = Path(job["segment"]) / "paid_controller" / job["id"] / "trial/summary.json"
        assert digest(summary) == job["summary_sha256"]
        call = read(summary)["record"]["metadata"]["extraction_module_calls"][-1]
        database = ROOT / "external/spider2-upstream/spider2-dbt/examples/movie_recomm001/movie_recomm.duckdb"
        expected = read(ROOT / "runs/spider33_20261028/movie_regex_public_probe_r1/report.json")
        assert digest(database) == expected["public_database_sha256"]
        with duckdb.connect(str(database), read_only=True) as connection:
            samples = {"movielens_movies": connection.execute("SELECT * FROM movielens_movies LIMIT 128").fetchdf()}
        report = inspect_sql_activity(call["last_sql"], samples)
        results.append({"task": "Spider/movie_recomm001", "record_sha256": digest(summary),
                        "public_database_hash_verified": True, "activity": report})
    result = {"model_calls": 0, "official_scores_changed": False, "queries_or_databases_modified": False,
              "scope": "Trigger coverage on public-input samples, NOT proof that the full task is repaired", "cases": results}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps([{ "task": row["task"], "review_required": row["activity"]["review_required"],
                        "observations": row["activity"]["observations"]} for row in results]))


if __name__ == "__main__":
    main()
