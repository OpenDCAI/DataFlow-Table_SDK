"""Acquire hash-pinned upstream evaluator/tool sources, without benchmark data."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import tempfile
from urllib.request import Request, urlopen


def load_lock() -> dict:
    return json.loads(Path(__file__).with_name("upstream-lock.json").read_text(encoding="utf-8"))


def verify(root: Path, sources: dict) -> list[str]:
    errors = []
    for name, source in sources.items():
        for relative, expected in source["files"].items():
            path = _target(root, name, relative)
            if not path.is_file():
                errors.append(f"Missing: {name}/{relative}")
            elif hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                errors.append(f"Hash mismatch: {name}/{relative}")
    return errors


def _target(root: Path, name: str, relative: str) -> Path:
    parts = PurePosixPath(relative)
    if parts.is_absolute() or ".." in parts.parts or "\\" in relative:
        raise ValueError(f"Unsafe asset path: {relative!r}")
    path = root.joinpath(name, *parts.parts)
    path.resolve().relative_to(root.resolve())
    return path


def acquire(root: Path, sources: dict) -> None:
    """Never execute downloaded sources or replace an existing different file."""
    for name, source in sources.items():
        repository = source["repository"].removeprefix("https://github.com/")
        revision = source["revision"]
        for relative, expected in source["files"].items():
            target = _target(root, name, relative)
            if target.exists():
                if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                    raise ValueError(f"Refusing to replace modified asset: {target}")
                continue
            url = f"https://raw.githubusercontent.com/{repository}/{revision}/{relative}"
            request = Request(url, headers={"User-Agent": "TableFlow-benchmark-assets"})
            with urlopen(request, timeout=60) as response:
                content = response.read(8 * 1024 * 1024 + 1)
            if hashlib.sha256(content).hexdigest() != expected:
                raise ValueError(f"Downloaded asset hash mismatch: {name}/{relative}")
            target.parent.mkdir(parents=True, exist_ok=True)
            # Reserve the final path exclusively. Concurrent installers cannot
            # overwrite each other's files; interrupted writes remain verifiable.
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(content)
            try:
                with target.open("xb") as handle:
                    handle.write(temporary.read_bytes())
            finally:
                temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("packages/tableflow-bench/processing/data/third_party"))
    parser.add_argument("--source", choices=("all", "spreadsheetbench2", "sheetcopilot"), default="all")
    parser.add_argument("--verify", action="store_true", help="Check local files only; no network requests")
    args = parser.parse_args(argv)
    sources = load_lock()["sources"]
    if args.source != "all":
        sources = {args.source: sources[args.source]}
    if not args.verify:
        acquire(args.root.resolve(), sources)
    errors = verify(args.root.resolve(), sources)
    print(json.dumps({"verified": not errors, "errors": errors,
                      "revisions": {name: spec["revision"] for name, spec in sources.items()}}, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
