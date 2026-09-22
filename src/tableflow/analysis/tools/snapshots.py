"""Bounded compressed snapshots for explicitly enabled local execution."""

import gzip
import hashlib
import shutil

from .executor import ExecutionLimit


class SnapshotWriter:
    def __init__(self, stream, limit):
        self.stream, self.limit = stream, limit
        self.size = 0

    def write(self, text):
        data = text.encode("utf-8") if isinstance(text, str) else text
        if self.size + len(data) > self.limit:
            raise ExecutionLimit("decoded input snapshot budget exceeded")
        self.size += len(data)
        return self.stream.write(data)


def write_snapshots(datasets, root, artifact, *, decoded_limit=256 * 1024**2, compressed_limit=64 * 1024**2):
    entries, metadata = [], {}
    decoded, compressed = 0, 0
    for index, (name, dataset) in enumerate(datasets.items()):
        filename = f"dataset-{index}.json.gz"
        path = root / filename
        with path.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=1, mtime=0) as zipped:
            writer = SnapshotWriter(zipped, decoded_limit - decoded)
            dataset.frame.to_json(writer, orient="table", index=False, date_format="iso", double_precision=15)
        decoded += writer.size
        compressed += path.stat().st_size
        if compressed > compressed_limit:
            raise ExecutionLimit("compressed input snapshot budget exceeded")
        with path.open("rb") as stream:
            sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        path.chmod(0o400)
        shutil.copyfile(path, artifact / filename)
        entries.append({"name": name, "file": filename})
        metadata[name] = {**dataset.metadata(), "snapshot_sha256": sha256,
                          "decoded_bytes": writer.size, "compressed_bytes": path.stat().st_size}
    return entries, metadata
