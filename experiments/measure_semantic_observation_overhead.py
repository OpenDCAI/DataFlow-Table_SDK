"""Offline warm observation overhead; excludes source loading and model latency."""

import argparse
import json
from pathlib import Path
import statistics
import time
from unittest.mock import patch

import pandas as pd

from tableflow.extraction.core.semantic_observations import inspect_sql_activity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    output = parser.parse_args().output
    output.parent.mkdir(parents=True, exist_ok=True)
    samples = {"items": pd.DataFrame({"region": ["east Bohemia", "Prague"] * 64,
                                    "title": ["Movie (2000)", "Already clean"] * 64})}
    cases = {"ordinary_projection": "SELECT region FROM items",
             "supported_filter_variant": "SELECT COUNT(*) AS n FROM items WHERE region='East Bohemia'",
             "regex_escape": r"SELECT regexp_replace(title, ' \\([0-9]{4}\\)$', '') AS title FROM items"}
    report = {"model_calls": 0, "source_rows_per_table": 128,
              "scope": "Warm observer only; excludes datasource construction, profiling, SQL execution and model time", "cases": {}}
    with patch("requests.sessions.Session.request", side_effect=AssertionError("Offline measurement")):
        for name, sql in cases.items():
            inspect_sql_activity(sql, samples)
            times = []
            for _ in range(20):
                started = time.perf_counter()
                observed = inspect_sql_activity(sql, samples)
                times.append((time.perf_counter() - started) * 1000)
            report["cases"][name] = {"repetitions": len(times), "median_ms": statistics.median(times),
                "maximum_ms": max(times), "review_required": observed["review_required"], "samples_ms": times}
    output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({name: {key: values[key] for key in ("median_ms", "maximum_ms", "review_required")}
                      for name, values in report["cases"].items()}))


if __name__ == "__main__":
    main()
