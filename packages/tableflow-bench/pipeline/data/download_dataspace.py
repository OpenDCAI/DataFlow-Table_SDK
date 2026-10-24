"""Download and unpack the pinned DataSpace-Benchmark release.

The benchmark archive is provisioned externally; the source URL is not
committed to the repository. Provide it via --url or DS_DATASPACE_URL.

Examples:
  python download_dataspace.py --url https://<provisioned-host>/DataSpace-Benchmark.zip
  DS_DATASPACE_URL=... python download_dataspace.py --dest /path/to/data

The archive is verified against the pinned SHA-256 before unpacking, and the
unpacked root must contain input/ before the script reports success.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

PINNED_SHA256 = "68f221fafcf0b50396eca55f8298af1ad73d586a6cac6995916afca535a560af"
ARCHIVE_NAME = "DataSpace-Benchmark.zip"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download(url: str, archive: Path) -> None:
    # curl -C - resumes a partial download; safe to re-run.
    subprocess.run(
        ["curl", "-L", "-C", "-", "-o", str(archive), url],
        check=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url",
        default=os.environ.get("DS_DATASPACE_URL", ""),
        help="Provisioned download URL for DataSpace-Benchmark.zip (or env DS_DATASPACE_URL)",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Directory that receives the archive and the unpacked DataSpace-Benchmark/",
    )
    parser.add_argument(
        "--keep-zip",
        action="store_true",
        help="Keep the archive after successful unpacking",
    )
    args = parser.parse_args()

    if not args.url:
        parser.error("no download URL: pass --url or set DS_DATASPACE_URL")
    dest = args.dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest / ARCHIVE_NAME

    _download(args.url, archive)

    actual = _sha256(archive)
    if actual != PINNED_SHA256:
        print(f"sha256 mismatch: expected {PINNED_SHA256}, got {actual}", file=sys.stderr)
        return 2
    print(f"sha256 verified: {actual}")

    unpacked = dest / "DataSpace-Benchmark"
    if not unpacked.is_dir():
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(dest)

    if not (unpacked / "input").is_dir():
        print(f"unpacked root is invalid (no input/): {unpacked}", file=sys.stderr)
        return 3

    if not args.keep_zip:
        archive.unlink()

    print(f"benchmark ready: {unpacked}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
