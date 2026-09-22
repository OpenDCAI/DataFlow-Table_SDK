"""Opt-in Docker execution for generated analysis code; no host fallback."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

from .datasets import DatasetSession


class SandboxUnavailable(RuntimeError):
    pass


class ExecutionLimit(RuntimeError):
    pass


_SLOTS = threading.BoundedSemaphore(2)
_IMAGE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._/:-]*@sha256:[a-f0-9]{64}\Z|sha256:[a-f0-9]{64}\Z")


def run_bounded(argv: list[str], *, timeout: float, output_limit: int = 65536, env: dict[str, str], cwd: Path | None = None) -> tuple[int, bytes, bytes]:
    """Read pipes incrementally so a noisy process cannot exhaust host memory."""
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=env, cwd=cwd, start_new_session=True)
    buffers = [bytearray(), bytearray()]
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            for index, stream in enumerate((process.stdout, process.stderr)):
                selector.register(stream, selectors.EVENT_READ, index)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ExecutionLimit("execution deadline exceeded")
                for key, _ in selector.select(min(remaining, 0.1)):
                    chunk = os.read(key.fileobj.fileno(), 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    buffers[key.data].extend(chunk)
                    if sum(map(len, buffers)) > output_limit:
                        raise ExecutionLimit("execution output limit exceeded")
            process.wait(timeout=max(0.01, deadline - time.monotonic()))
        return process.returncode, bytes(buffers[0]), bytes(buffers[1])
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        process.stdout.close()
        process.stderr.close()


class DockerAnalysisExecutor:
    def __init__(self, image: str, artifact_root: Path, *, timeout: int = 60, max_calls: int = 3):
        if not _IMAGE.fullmatch(image):
            raise ValueError("sandbox image must be pinned by sha256 digest or local sha256 image ID")
        if not 1 <= timeout <= 120 or not 1 <= max_calls <= 10:
            raise ValueError("invalid sandbox timeout/call limit")
        self.image, self.artifact_root = image, Path(artifact_root)
        self.timeout, self.max_calls = timeout, max_calls
        self.calls = 0
        self._lock = threading.Lock()
        self._ready = False
        self._cleanup_failed = False
        self.docker = shutil.which("docker")

    def _cli(self, args: list[str], timeout: float = 10, *, config: str) -> tuple[int, bytes, bytes]:
        if not self.docker:
            raise SandboxUnavailable("Docker executable is not installed")
        # The fresh config and explicit local socket bypass user contexts,
        # remote endpoints, credential helpers and inherited API credentials.
        return run_bounded(
            [self.docker, "--config", config, "--host", "unix:///var/run/docker.sock", *args],
            timeout=timeout,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"},
        )

    def preflight(self):
        with tempfile.TemporaryDirectory(prefix="tableflow-docker-config-") as config:
            try:
                code, stdout, stderr = self._cli(["info", "--format", "{{json .}}"], config=config)
                if code:
                    raise SandboxUnavailable("Docker daemon unavailable: " + stderr.decode(errors="replace")[-500:])
                info = json.loads(stdout)
                if not all(info.get(key) for key in ("MemoryLimit", "PidsLimit", "CpuCfsQuota", "SwapLimit")):
                    raise SandboxUnavailable("Docker daemon lacks required memory/pids/cpu/swap controls")
                if not any("seccomp" in str(v) for v in info.get("SecurityOptions", [])):
                    raise SandboxUnavailable("Docker daemon does not advertise seccomp support")
                code, stdout, _ = self._cli(["image", "inspect", self.image], config=config)
                if code:
                    raise SandboxUnavailable("Pinned sandbox image is not installed locally; no automatic pull")
                image = json.loads(stdout)[0]
                image_config = image.get("Config") or {}
                if image_config.get("Volumes"):
                    raise SandboxUnavailable("Sandbox image must not declare VOLUME mounts")
            except (OSError, ValueError, KeyError, IndexError, ExecutionLimit, subprocess.TimeoutExpired) as exc:
                raise SandboxUnavailable(f"sandbox preflight failed: {type(exc).__name__}: {str(exc)[:400]}") from exc
        self._ready = True

    def create_args(self, name: str, input_root: Path) -> list[str]:
        if "," in str(input_root):
            raise ValueError("sandbox staging path cannot contain commas")
        return [
            "create", "--pull", "never", "--name", name, "--label", "tableflow.analysis=true",
            "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges=true", "--user", "65534:65534",
            "--memory", "1g", "--memory-swap", "1g", "--cpus", "1",
            "--pids-limit", "64", "--ulimit", "nofile=128:128", "--ulimit", "core=0:0",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=128m,mode=1777",
            "--shm-size", "16m", "--log-driver", "none",
            "--mount", f"type=bind,src={input_root},dst=/inputs,readonly",
            "--workdir", "/tmp", "--entrypoint", "/usr/bin/env", self.image,
            "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "LANG=C.UTF-8",
            "OPENBLAS_NUM_THREADS=1", "OMP_NUM_THREADS=1", "PYTHONDONTWRITEBYTECODE=1",
            "timeout", "--signal=KILL", f"{self.timeout}s", "python", "-I", "-B", "/inputs/worker.py",
        ]

    def execute(self, session: DatasetSession, code: str, bindings: dict[str, str]) -> dict:
        if self._cleanup_failed:
            raise SandboxUnavailable("executor disabled after a container cleanup failure")
        if not isinstance(code, str) or not code.strip() or len(code.encode()) > 32768:
            raise ValueError("code must contain 1..32768 UTF-8 bytes")
        if not bindings or len(bindings) > 8 or any(not re.fullmatch(r"[A-Za-z_]\w{0,63}", name) for name in bindings):
            raise ValueError("provide 1..8 datasets with simple binding names")
        datasets = {}
        for name, handle in bindings.items():
            if not isinstance(handle, str) or not handle.startswith("dataset://"):
                raise ValueError("open the data first and pass dataset:// handles")
            datasets[name] = session.load({"path": handle})
        if not self._ready:
            self.preflight()
        with self._lock:
            if self.calls >= self.max_calls:
                raise ExecutionLimit("sandbox call budget exhausted")
            self.calls += 1
        if not _SLOTS.acquire(timeout=5):
            raise ExecutionLimit("sandbox concurrency limit reached")
        execution_id = "analysis-" + uuid.uuid4().hex
        artifact = self.artifact_root / execution_id
        started = time.monotonic()
        try:
            artifact.mkdir(parents=True, mode=0o700)
            request = {"code": code, "datasets": []}
            record = {"execution_id": execution_id, "backend": "docker", "image": self.image,
                      "snapshot_format": "pandas-table-json", "float_decimal_places": 15,
                      "timeout_s": self.timeout, "memory_bytes": 1073741824, "pids_limit": 64,
                      "code_sha256": hashlib.sha256(code.encode()).hexdigest(), "datasets": {}}
            (artifact / "code.py").write_text(code, encoding="utf-8")
            with tempfile.TemporaryDirectory(prefix="tableflow-analysis-exec-") as staging:
                stage = Path(staging)
                inputs = stage / "inputs"
                inputs.mkdir(mode=0o755)
                size = 0
                for index, (name, dataset) in enumerate(datasets.items()):
                    filename = f"dataset-{index}.json"
                    payload = dataset.frame.to_json(orient="table", index=False, date_format="iso", double_precision=15)
                    size += len(payload.encode())
                    if size > 64 * 1024 * 1024:
                        raise ExecutionLimit("serialized input exceeds 64 MiB")
                    (inputs / filename).write_text(payload, encoding="utf-8")
                    (artifact / filename).write_text(payload, encoding="utf-8")
                    record["datasets"][name] = {**dataset.metadata(), "snapshot_sha256": hashlib.sha256(payload.encode()).hexdigest()}
                    request["datasets"].append({"name": name, "file": filename})
                (inputs / "request.json").write_text(json.dumps(request), encoding="utf-8")
                (artifact / "request.json").write_text(json.dumps(request), encoding="utf-8")
                shutil.copyfile(Path(__file__).with_name("sandbox_worker.py"), inputs / "worker.py")
                for path in inputs.iterdir():
                    path.chmod(0o444)
                (artifact / "manifest.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
                created = False
                try:
                    # Cleanup by our unique name also covers create timeouts.
                    created = True
                    rc, _, stderr = self._cli(self.create_args(execution_id, inputs), config=staging)
                    if rc:
                        raise SandboxUnavailable("container create failed: " + stderr.decode(errors="replace")[-500:])
                    rc, stdout, stderr = self._cli(["start", "--attach", execution_id], timeout=self.timeout + 2, config=staging)
                    (artifact / "stdout.txt").write_bytes(stdout)
                    (artifact / "stderr.txt").write_bytes(stderr)
                    inspect_rc, state_bytes, _ = self._cli(["inspect", "--format", "{{json .State}}", execution_id], config=staging)
                    if inspect_rc:
                        raise SandboxUnavailable("cannot inspect completed container state")
                    state = json.loads(state_bytes)
                    if state.get("Running"):
                        raise SandboxUnavailable("container remained running after attach completed")
                    if rc or state.get("ExitCode") != 0 or state.get("OOMKilled"):
                        kind = "execution_limit" if state.get("ExitCode") in {124, 137} or state.get("OOMKilled") else "container_exit"
                        outcome = {"ok": False, "result": None, "error": {"type": kind, "message": f"exit code {state.get('ExitCode')}; oom={bool(state.get('OOMKilled'))}"}}
                    else:
                        try:
                            outcome = json.loads(stdout, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
                            if not isinstance(outcome, dict) or type(outcome.get("ok")) is not bool:
                                raise ValueError("invalid worker response")
                            if outcome["ok"] and not isinstance(outcome.get("result"), (dict, list)):
                                raise ValueError("invalid result type")
                        except (ValueError, UnicodeError) as exc:
                            outcome = {"ok": False, "result": None, "error": {"type": "invalid_output", "message": str(exc)[:500]}}
                except (ExecutionLimit, subprocess.TimeoutExpired) as exc:
                    outcome = {"ok": False, "result": None, "error": {"type": "execution_limit", "message": str(exc)[:500]}}
                except (SandboxUnavailable, OSError, ValueError) as exc:
                    (artifact / "failure.json").write_text(json.dumps({"type": type(exc).__name__, "message": str(exc)[:1000]}))
                    raise
                finally:
                    if created:
                        try:
                            rc, _, _ = self._cli(["rm", "--force", execution_id], config=staging)
                            if rc:
                                raise SandboxUnavailable("rm returned nonzero")
                        except Exception as exc:
                            self._cleanup_failed = True
                            (artifact / "cleanup_failure.json").write_text(json.dumps({"container": execution_id}))
                            raise SandboxUnavailable(f"container cleanup failed for {execution_id}; operator cleanup required") from exc
            # Persist untrusted output but only expose our controlled response fields.
            (artifact / "outcome.json").write_text(json.dumps(outcome, ensure_ascii=False, indent=2), encoding="utf-8")
            result = {
                "ok": outcome["ok"], "result": outcome.get("result"), "error": outcome.get("error"),
                "normalization": outcome.get("normalization", {}),
                "stdout": str(outcome.get("stdout", ""))[:8192],
                "execution_id": execution_id, "artifact_path": str(artifact),
                "code_sha256": record["code_sha256"], "image": self.image,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "verification": "executed_not_independently_verified",
            }
            if len(json.dumps(result, ensure_ascii=False).encode()) > 30000:
                return {"ok": False, "error": {"type": "output_limit", "message": "return fewer metrics"},
                        "execution_id": execution_id, "artifact_path": str(artifact)}
            return result
        finally:
            _SLOTS.release()
