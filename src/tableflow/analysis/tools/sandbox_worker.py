"""Container-only worker. The host must never execute this on generated code."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import traceback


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
            # Reject NaN/Infinity, DataFrames and other non-JSON objects.
            encoded = json.dumps(value, allow_nan=False, ensure_ascii=False)
            if len(encoded.encode("utf-8")) > 16384:
                raise ValueError("result exceeds 16 KiB; return aggregate metrics")
            response.update(ok=True, result=json.loads(encoded))
    except BaseException as exc:
        response["error"] = {"type": type(exc).__name__, "message": str(exc)[:2000], "traceback": traceback.format_exc()[-4000:]}
    response.update(stdout=stdout.getvalue(), stderr=stderr.getvalue())
    return response


def main():
    root = Path("/inputs")
    response = evaluate(json.loads((root / "request.json").read_text()), root)
    sys.stdout.write(json.dumps(response, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
