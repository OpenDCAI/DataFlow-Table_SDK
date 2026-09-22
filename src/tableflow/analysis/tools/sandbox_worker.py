"""Execution worker for Docker or explicitly opted-in, non-isolated local runs."""

from __future__ import annotations

import contextlib
import io
import json
import math
from pathlib import Path
import sys
import traceback


def normalize_result(value):
    """Preserve data types and missingness instead of silently stringifying objects."""
    import numpy as np
    import pandas as pd

    notes = {"nonfinite_to_null": 0, "missing_to_null": 0, "numpy_scalars": 0,
             "keyed_mappings": 0, "nonfinite_paths": []}
    seen = set()
    visited = 0

    def convert(item, path, depth=0):
        nonlocal visited
        visited += 1
        if depth > 32 or visited > 20000:
            raise ValueError("result nesting/item limit exceeded; return compact metrics")
        if item is pd.NA or item is pd.NaT:
            notes["missing_to_null"] += 1
            return None
        if isinstance(item, np.generic):
            notes["numpy_scalars"] += 1
            converted = item.item()
            if isinstance(converted, np.generic):
                raise TypeError(f"unsupported numpy scalar {type(item).__name__}")
            return convert(converted, path, depth + 1)
        if isinstance(item, float) and not math.isfinite(item):
            notes["nonfinite_to_null"] += 1
            if len(notes["nonfinite_paths"]) < 16:
                notes["nonfinite_paths"].append(path)
            return None
        if item is None or isinstance(item, (str, bool, int, float)):
            return item
        if isinstance(item, (pd.Timestamp,)):
            return item.isoformat()
        if isinstance(item, (dict, list, tuple, np.ndarray, pd.Series)):
            identity = id(item)
            if identity in seen:
                raise ValueError("cyclic result is not supported")
            seen.add(identity)
            try:
                if isinstance(item, pd.Series):
                    if not item.index.is_unique:
                        raise ValueError("Series result index must be unique; return explicit index/value records")
                    return convert(item.to_dict(), path, depth + 1)
                if isinstance(item, np.ndarray):
                    if item.size > 20000:
                        raise ValueError("result item limit exceeded")
                    return convert(item.tolist(), path, depth + 1)
                if isinstance(item, dict):
                    if all(isinstance(k, str) for k in item):
                        return {k: convert(v, f"{path}.{k}", depth + 1) for k, v in item.items()}
                    # A typed entry list preserves tuple/numeric keys without
                    # collisions such as integer 1 versus string "1".
                    notes["keyed_mappings"] += 1
                    return {"__type__": "keyed_entries", "entries": [
                        {"key": convert(k, f"{path}.key", depth + 1),
                         "value": convert(v, f"{path}[{i}]", depth + 1)}
                        for i, (k, v) in enumerate(item.items())]}
                return [convert(v, f"{path}[{i}]", depth + 1) for i, v in enumerate(item)]
            finally:
                seen.remove(identity)
        raise TypeError(f"unsupported result type {type(item).__name__}; return aggregate metrics")

    result = convert(value, "result")
    return result, notes


class LimitedText(io.StringIO):
    def write(self, text):
        if self.tell() + len(text) > 8192:
            raise ValueError("captured output exceeded 8192 characters; return compact metrics")
        return super().write(text)


def evaluate(request, root):
    import pandas as pd

    stdout, stderr = LimitedText(), LimitedText()
    response = {"ok": False, "result": None, "error": None}
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            tables = {
                item["name"]: pd.read_json(root / item["file"], orient="table")
                for item in request["datasets"]
            }
            namespace = {"tables": tables, "pd": pd, "__name__": "__analysis__"}
            if len(tables) == 1:
                namespace["df"] = next(iter(tables.values()))
            exec(compile(request["code"], "analysis.py", "exec"), namespace)
            if "result" not in namespace:
                raise ValueError("assign the final JSON-compatible metrics to result")
            value = namespace["result"]
            if not isinstance(value, (dict, list)):
                raise ValueError("result must be a JSON object or array")
            value, normalization = normalize_result(value)
            encoded = json.dumps(value, allow_nan=False, ensure_ascii=False)
            if len(encoded.encode("utf-8")) > 16384:
                raise ValueError("result exceeds 16 KiB; return aggregate metrics")
            response.update(ok=True, result=json.loads(encoded), normalization=normalization)
    except BaseException as exc:
        response["error"] = {"type": type(exc).__name__, "message": str(exc)[:2000], "traceback": traceback.format_exc()[-4000:]}
    response.update(stdout=stdout.getvalue(), stderr=stderr.getvalue())
    return response


def main():
    root = Path("/inputs")
    if len(sys.argv) > 1:
        import resource

        root = Path(sys.argv[1])
        cpu_seconds = int(sys.argv[2])
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
        resource.setrlimit(resource.RLIMIT_AS, (4 * 1024**3, 4 * 1024**3))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
        resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024**2, 64 * 1024**2))
    response = evaluate(json.loads((root / "request.json").read_text()), root)
    sys.stdout.write(json.dumps(response, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
