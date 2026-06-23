"""Merge multiple results-roots (e.g. main run + rerun) into a single dir.

Later sources win: if the same flag exists in both inputs, the entry from the
last source on the command line is kept.
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Any, Dict, List


def merge(sources: List[str], dest: str) -> Dict[str, Any]:
    out_root = Path(dest)
    out_root.mkdir(parents=True, exist_ok=True)
    seen: Dict[str, str] = {}
    for src in sources:
        src_root = Path(src)
        if not src_root.exists():
            continue
        for flag_dir in sorted(src_root.glob("flag-*")):
            target = out_root / flag_dir.name
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(flag_dir, target)
            seen[flag_dir.name] = str(src_root)
    summary = {"flag_count": len(seen), "source_for_flag": seen, "dest": str(out_root)}
    (out_root / "merge_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description="Merge dataflow_analysis result dirs")
    parser.add_argument("--sources", nargs="+", required=True)
    parser.add_argument("--dest", required=True)
    args = parser.parse_args()
    summary = merge(args.sources, args.dest)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":  # pragma: no cover
    main()
