from __future__ import annotations

import argparse
import json
from pathlib import Path

from .citbench_dataset import inspect_citbench_release


def _project_root() -> Path:
    return Path(__file__).resolve().parents[5]


def default_data_root() -> Path:
    return _project_root().parent / "CITBench-main"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Official-release gate for CITBench Processing evaluation"
    )
    parser.add_argument("--data-root", type=Path, default=default_data_root())
    args = parser.parse_args(argv)
    report = inspect_citbench_release(args.data_root)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "ready" else 2


if __name__ == "__main__":
    raise SystemExit(main())
