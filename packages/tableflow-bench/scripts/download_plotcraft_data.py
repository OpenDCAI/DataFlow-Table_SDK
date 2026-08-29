"""Download the bounded PlotCraft runnable subset from public Kaggle data.

The official PlotCraft archive contains task descriptions and download_url.json
files, but it omits nearly all tabular inputs. This script queries each pinned
task directory's public Kaggle reference, excludes very large dataset archives,
and downloads only filenames named by the task documents. Data and the emitted
manifest remain under the ignored benchmark data directory.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from tableflow_bench.visualization.plotcraft import load_plotcraft


KAGGLE_API = "https://www.kaggle.com/api/v1"


def dataset_ref(directory: Path) -> str:
    payload = json.loads((directory / "download_url.json").read_text(encoding="utf-8"))
    url = str(payload["url"]).rstrip("/")
    if "/datasets/" not in url:
        raise ValueError(f"unsupported PlotCraft download URL: {url}")
    return url.split("/datasets/", 1)[1]


def dataset_inventory(ref: str, timeout_s: int) -> tuple[int, dict[str, str]]:
    response = requests.get(f"{KAGGLE_API}/datasets/view/{ref}", timeout=timeout_s)
    response.raise_for_status()
    size = int(response.json().get("totalBytes", 0) or 0)
    filenames: list[str] = []
    page_token = ""
    while True:
        params = {"pageToken": page_token} if page_token else None
        listing = requests.get(f"{KAGGLE_API}/datasets/list/{ref}", params=params, timeout=timeout_s)
        listing.raise_for_status()
        payload = listing.json()
        filenames.extend(str(item.get("name")) for item in payload.get("datasetFiles", []) if item.get("name"))
        page_token = str(payload.get("nextPageToken") or "")
        if not page_token:
            break
    by_basename: dict[str, str] = {}
    duplicates: set[str] = set()
    for filename in filenames:
        key = Path(filename).name.casefold()
        if key in by_basename and by_basename[key] != filename:
            duplicates.add(key)
        else:
            by_basename[key] = filename
    for key in duplicates:
        by_basename.pop(key, None)
    return size, by_basename


def unwrap_single_file_download(path: Path, requested_filename: str) -> bool:
    """Replace a Kaggle single-file ZIP response with its requested member."""
    if not zipfile.is_zipfile(path):
        return False
    with zipfile.ZipFile(path) as archive:
        members = [item for item in archive.infolist() if not item.is_dir()]
        matches = [item for item in members if Path(item.filename).name.casefold() == Path(requested_filename).name.casefold()]
        if len(matches) != 1:
            return False
        member = matches[0]
        with tempfile.NamedTemporaryFile(prefix=path.name + ".", suffix=".unwrapped", dir=path.parent, delete=False) as handle:
            replacement = Path(handle.name)
            try:
                with archive.open(member) as source:
                    shutil.copyfileobj(source, handle)
                handle.flush()
                os.fsync(handle.fileno())
            except Exception:
                replacement.unlink(missing_ok=True)
                raise
    replacement.replace(path)
    return True


def download_file(ref: str, source_filename: str, requested_filename: str, destination: Path, timeout_s: int) -> dict[str, Any]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and destination.stat().st_size > 0:
        unwrapped = unwrap_single_file_download(destination, requested_filename)
        return {"ref": ref, "filename": requested_filename, "source_filename": source_filename, "bytes": destination.stat().st_size, "status": "unwrapped" if unwrapped else "existing"}
    url = f"{KAGGLE_API}/datasets/download/{ref}/{quote(source_filename, safe='/')}"
    with tempfile.NamedTemporaryFile(prefix=destination.name + ".", suffix=".partial", dir=destination.parent, delete=False) as handle:
        partial = Path(handle.name)
        try:
            with requests.get(url, stream=True, timeout=timeout_s) as response:
                response.raise_for_status()
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        except Exception:
            partial.unlink(missing_ok=True)
            raise
    unwrapped = unwrap_single_file_download(partial, requested_filename)
    partial.replace(destination)
    return {"ref": ref, "filename": requested_filename, "source_filename": source_filename, "bytes": destination.stat().st_size, "status": "downloaded_unwrapped" if unwrapped else "downloaded"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", required=True, help="Extracted PlotCraft data directory containing task_*.md")
    parser.add_argument("--max-dataset-bytes", type=int, default=50_000_000)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--manifest", default=None)
    args = parser.parse_args()

    root = Path(args.data_root).resolve()
    rows = load_plotcraft(root, require_data=False)
    directories = sorted({Path(row["task_file"]).parent for row in rows})
    references = {directory: dataset_ref(directory) for directory in directories}
    sizes: dict[Path, int] = {}
    file_indexes: dict[Path, dict[str, str]] = {}
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        futures = {pool.submit(dataset_inventory, ref, args.timeout): directory for directory, ref in references.items()}
        for future in as_completed(futures):
            directory = futures[future]
            sizes[directory], file_indexes[directory] = future.result()
            print(json.dumps({"dataset": references[directory], "bytes": sizes[directory], "phase": "inventory"}), flush=True)

    eligible = {directory for directory, size in sizes.items() if 0 < size <= args.max_dataset_bytes}
    wanted: dict[tuple[Path, str], tuple[str, str]] = {}
    unresolved: list[dict[str, Any]] = []
    for row in rows:
        directory = Path(row["task_file"]).parent
        if directory not in eligible:
            continue
        ref = references[directory]
        for filename in row.get("data_filenames") or []:
            source_filename = file_indexes[directory].get(Path(filename).name.casefold())
            if source_filename:
                wanted[(directory, filename)] = (ref, source_filename)
            else:
                unresolved.append({"ref": ref, "filename": filename, "error": "file is absent or basename is ambiguous in current Kaggle release"})

    downloads: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        futures = {
            pool.submit(download_file, ref, source_filename, filename, directory / Path(filename).name, args.timeout): (directory, filename, ref)
            for (directory, filename), (ref, source_filename) in wanted.items()
        }
        for future in as_completed(futures):
            directory, filename, ref = futures[future]
            try:
                record = future.result()
                downloads.append(record)
                print(json.dumps({**record, "phase": "download"}, ensure_ascii=False), flush=True)
            except Exception as exc:
                record = {"ref": ref, "filename": filename, "error": f"{type(exc).__name__}: {exc}"}
                failures.append(record)
                print(json.dumps({**record, "phase": "download"}, ensure_ascii=False), flush=True)

    available = load_plotcraft(root, require_data=True)
    failures.extend(unresolved)
    manifest = {
        "source": "official PlotCraft download_url.json -> public Kaggle API",
        "max_dataset_bytes": args.max_dataset_bytes,
        "release_task_files": len(rows),
        "release_datasets": len(directories),
        "eligible_datasets": len(eligible),
        "excluded_large_datasets": len(directories) - len(eligible),
        "requested_files": len(wanted) + len(unresolved),
        "downloaded_or_existing_files": len(downloads),
        "download_failures": failures,
        "runnable_tasks": len(available),
        "runnable_by_difficulty": {
            difficulty: sum(row.get("difficulty") == difficulty for row in available)
            for difficulty in ("simple", "middle", "hard")
        },
        "dataset_sizes": {references[directory]: sizes[directory] for directory in directories},
    }
    manifest_path = Path(args.manifest) if args.manifest else root / "download_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2), flush=True)
    if any(manifest["runnable_by_difficulty"][difficulty] < 100 for difficulty in ("simple", "middle", "hard")):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
