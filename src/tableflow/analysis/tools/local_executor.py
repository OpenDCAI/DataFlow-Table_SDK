"""Explicit opt-in host Python execution. This is NOT a security sandbox."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from .datasets import DatasetSession
from .executor import ExecutionLimit, SandboxUnavailable, run_bounded


class LocalAnalysisExecutor:
    """Run in a fresh process without credentials; host files/network remain accessible."""

    def __init__(self, artifact_root: Path, *, timeout: int = 60, max_calls: int = 3):
        if not 1 <= timeout <= 120 or not 1 <= max_calls <= 10:
            raise ValueError("invalid local execution timeout/call limit")
        self.artifact_root = Path(artifact_root)
        self.timeout, self.max_calls = timeout, max_calls
        self.calls = 0
        self._lock = threading.Lock()

    def preflight(self):
        if os.name != "posix":
            raise SandboxUnavailable("local execution requires POSIX process/resource controls")
        for module in ("pandas", "numpy", "scipy", "sklearn", "resource"):
            if importlib.util.find_spec(module) is None:
                raise SandboxUnavailable(f"local execution dependency missing: {module}")

    def execute(self, session: DatasetSession, code: str, bindings: dict[str, str]) -> dict:
        if not isinstance(code, str) or not code.strip() or len(code.encode()) > 32768:
            raise ValueError("code must contain 1..32768 UTF-8 bytes")
        if not bindings or len(bindings) > 8 or any(not re.fullmatch(r"[A-Za-z_]\w{0,63}", name) for name in bindings):
            raise ValueError("provide 1..8 datasets with simple binding names")
        datasets = {}
        for name, handle in bindings.items():
            if not isinstance(handle, str) or not handle.startswith("dataset://"):
                raise ValueError("open the data first and pass dataset:// handles")
            datasets[name] = session.load({"path": handle})
        self.preflight()
        with self._lock:
            if self.calls >= self.max_calls:
                raise ExecutionLimit("local execution call budget exhausted")
            self.calls += 1
        execution_id = "analysis-" + uuid.uuid4().hex
        artifact = self.artifact_root / execution_id
        artifact.mkdir(parents=True, mode=0o700)
        started = time.monotonic()
        record = {
            "execution_id": execution_id, "backend": "local", "security_isolation": False,
            "python": sys.executable, "timeout_s": self.timeout, "memory_bytes": 4 * 1024**3,
            "snapshot_format": "pandas-table-json", "float_decimal_places": 15,
            "code_sha256": hashlib.sha256(code.encode()).hexdigest(), "datasets": {},
        }
        (artifact / "code.py").write_text(code, encoding="utf-8")
        try:
            with tempfile.TemporaryDirectory(prefix="tableflow-local-exec-") as staging:
                root = Path(staging)
                request = {"code": code, "datasets": []}
                size = 0
                for index, (name, dataset) in enumerate(datasets.items()):
                    filename = f"dataset-{index}.json"
                    payload = dataset.frame.to_json(orient="table", index=False, date_format="iso", double_precision=15)
                    size += len(payload.encode())
                    if size > 64 * 1024**2:
                        raise ExecutionLimit("serialized input exceeds 64 MiB")
                    (root / filename).write_text(payload, encoding="utf-8")
                    (root / filename).chmod(0o400)
                    (artifact / filename).write_text(payload, encoding="utf-8")
                    request["datasets"].append({"name": name, "file": filename})
                    record["datasets"][name] = {
                        **dataset.metadata(), "snapshot_sha256": hashlib.sha256(payload.encode()).hexdigest(),
                    }
                encoded = json.dumps(request, ensure_ascii=False)
                (root / "request.json").write_text(encoded, encoding="utf-8")
                (artifact / "request.json").write_text(encoded, encoding="utf-8")
                (artifact / "manifest.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
                env = {
                    "PATH": os.defpath, "HOME": staging, "TMPDIR": staging, "LANG": "C.UTF-8",
                    "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
                    "NUMEXPR_NUM_THREADS": "1", "PYTHONDONTWRITEBYTECODE": "1",
                }
                rc, stdout, stderr = run_bounded(
                    [sys.executable, "-I", "-B", str(Path(__file__).with_name("sandbox_worker.py").resolve()),
                     staging, str(self.timeout)], timeout=self.timeout, env=env, cwd=root,
                )
                (artifact / "stdout.txt").write_bytes(stdout)
                (artifact / "stderr.txt").write_bytes(stderr)
                if rc:
                    outcome = {"ok": False, "error": {"type": "process_exit", "message": f"exit={rc}; {stderr.decode(errors='replace')[-1000:]}"}}
                else:
                    try:
                        outcome = json.loads(stdout, parse_constant=lambda v: (_ for _ in ()).throw(ValueError(v)))
                        if not isinstance(outcome, dict) or type(outcome.get("ok")) is not bool:
                            raise ValueError("invalid worker response")
                        if outcome["ok"] and not isinstance(outcome.get("result"), (dict, list)):
                            raise ValueError("invalid result type")
                    except (ValueError, UnicodeError) as exc:
                        outcome = {"ok": False, "error": {"type": "invalid_output", "message": str(exc)[:500]}}
        except (ExecutionLimit, subprocess.TimeoutExpired) as exc:
            outcome = {"ok": False, "error": {"type": "execution_limit", "message": str(exc)[:500]}}
        except OSError as exc:
            (artifact / "failure.json").write_text(json.dumps({"type": type(exc).__name__, "message": str(exc)[:500]}))
            raise SandboxUnavailable("local execution process failed to start or persist artifacts") from exc
        (artifact / "outcome.json").write_text(json.dumps(outcome, ensure_ascii=False, indent=2), encoding="utf-8")
        result = {
            "ok": outcome["ok"], "result": outcome.get("result"), "error": outcome.get("error"),
            "stdout": str(outcome.get("stdout", ""))[:8192], "execution_id": execution_id,
            "artifact_path": str(artifact), "backend": "local", "security_isolation": False,
            "code_sha256": record["code_sha256"], "duration_ms": int((time.monotonic() - started) * 1000),
            "verification": "executed_not_independently_verified",
        }
        if len(json.dumps(result, ensure_ascii=False).encode()) > 30000:
            return {"ok": False, "error": {"type": "output_limit", "message": "return fewer metrics"},
                    "execution_id": execution_id, "artifact_path": str(artifact)}
        return result
