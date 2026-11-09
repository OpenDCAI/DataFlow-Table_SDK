"""Bounded, read-only workbook investigations for the Processing agent.

An investigation is deliberately different from a candidate execution.  It
may calculate facts in a private scratch directory, but it cannot publish a
workbook, consume a candidate slot, start Excel, or select a submission.  The
module reuses the generated-program process runner for process-tree cleanup,
capture and timeout classification instead of maintaining a second executor.

The optional facts bridge is a small file RPC.  The parent owns workbook
identity and uses :class:`WorkbookEvidenceStore`; the child never implements
another workbook parser.  A request is bound to one input/candidate path for
the complete invocation and responses are immutable JSON files in scratch.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping

from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries

from ..sandbox.python_runner import (
    _classify_program_failure,
    _execution_environment,
    _read_uncaught_event,
    _run_command,
)
from .observation_contract import normalize_finite_range, normalize_observation_fields
from .program_adapter import INPUTS_MAPPING_SOURCE, PYTHON_WORKBOOK_ACTIONS, copy_scratch_snapshot
from .cell_fact_contract import (
    normalize_python_value as _normalize_python_value_shared,
    project_cell_fact as _project_cell_fact_shared,
    read_cell_facts,
)
from .workbook_evidence_store import (
    WORKBOOK_EVIDENCE_SUFFIXES,
    WorkbookEvidenceStore,
)


INVESTIGATION_SCHEMA_VERSION = "tableflow.processing.investigation.v1"
_DEFAULT_TIMEOUT_SECONDS = 30
_MAX_TIMEOUT_SECONDS = 120
_MAX_CODE_BYTES = 200_000
_MAX_COMMAND_BYTES = 50_000
_MAX_FACT_CELLS = 512
_FACT_BATCH_SIZE = 32
_DEFAULT_CAPTURE_BYTES = 20_000
_MAX_CAPTURE_BYTES = 200_000
_MAX_PERSIST_OUTPUT_BYTES = 8_000_000
_MAX_ARTIFACT_NAME_BYTES = 255
_DEFAULT_FACT_SERVICE_JOIN_SECONDS = 5.0
_DEFAULT_CONTAINER_MEMORY = "1g"
_DEFAULT_CONTAINER_CPUS = "2"
_DEFAULT_CONTAINER_PIDS = "256"
_FACTS_SUPPORTED_FIELDS = frozenset(
    {"value", "formula", "calculation", "format", "style", "context", "dependencies", "reference_facts"}
)
_TABULAR_INPUT_SUFFIXES = frozenset({
    '.csv', '.tsv', '.json', '.jsonl', '.ndjson', '.parquet', *WORKBOOK_EVIDENCE_SUFFIXES,
})


def _short_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(path)


def _safe_child(path: Path, root: Path) -> bool:
    """Return true only for an ordinary path below root (no links)."""

    try:
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            return False
        path.relative_to(root)
        return True
    except (OSError, ValueError):
        return False


def _bounded_timeout(value: Any) -> tuple[int | None, str | None]:
    if value is None:
        return _DEFAULT_TIMEOUT_SECONDS, None
    if type(value) is not int:
        return None, "timeout_seconds must be an integer"
    if value < 1 or value > _MAX_TIMEOUT_SECONDS:
        return None, f"timeout_seconds must be between 1 and {_MAX_TIMEOUT_SECONDS}"
    return value, None


def _normal_text(value: Any, *, name: str, maximum: int) -> tuple[str | None, str | None]:
    if not isinstance(value, str) or not value.strip():
        return None, f"{name} must be a non-empty string"
    if len(value.encode("utf-8")) > maximum:
        return None, f"{name} exceeds {maximum} UTF-8 bytes"
    return value, None


def _capture_limit() -> int:
    """Return the model-facing stream budget, keeping full capture private."""

    raw = os.getenv("DF_PROCESSING_SDK_INVESTIGATION_OUTPUT_BYTES", "")
    if not raw.strip():
        return _DEFAULT_CAPTURE_BYTES
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_CAPTURE_BYTES
    return max(4_096, min(_MAX_CAPTURE_BYTES, value))


def _valid_artifact_name(value: str) -> bool:
    """Accept legal public filenames without accepting path expressions.

    Artifact selectors are identifiers, not paths.  Unicode and spaces are
    valid Windows filenames and must not be rejected merely because they are
    not ASCII.  Drive syntax, separators, control characters and ADS-like
    colons remain forbidden so a selector can never escape the resolver.
    """

    if not value or value in {".", ".."}:
        return False
    if len(value.encode("utf-8")) > _MAX_ARTIFACT_NAME_BYTES:
        return False
    if any(ord(character) < 32 for character in value):
        return False
    if any(character in value for character in ("/", "\\", ":")):
        return False
    return True


def _validated_container_value(name: str, default: str, pattern: str) -> tuple[str, bool]:
    """Read a deployment limit without allowing arbitrary CLI fragments."""

    value = os.getenv(name, default).strip()
    if re.fullmatch(pattern, value):
        return value, True
    return default, False


def _redact(text: Any, paths: tuple[Path, ...]) -> str:
    value = str(text or "")
    # Replace both Windows and slash spellings, longest first, while retaining
    # enough context for a model to understand which public file was involved.
    for path in sorted(paths, key=lambda item: len(str(item)), reverse=True):
        raw = str(path)
        for spelling in (raw, raw.replace("\\", "/")):
            if spelling:
                value = value.replace(spelling, "<private-path>")
                value = value.replace(spelling.casefold(), "<private-path>")
    return value


def _read_capture(path: Path, *, limit: int | None = None) -> tuple[str, bool, int]:
    limit = _capture_limit() if limit is None else max(1, int(limit))
    try:
        size = int(path.stat().st_size)
        with path.open("rb") as stream:
            if size <= limit:
                raw = stream.read(limit)
            else:
                # Keep both the beginning (often the investigation question)
                # and the end (often the exception) without exceeding the
                # model-facing byte budget.  The complete stream remains in
                # the private capture and, when configured, the observation
                # transport.
                marker = f"\n...[output truncated; {size - limit} bytes omitted]...\n".encode(
                    "utf-8"
                )
                content_limit = max(0, limit - len(marker))
                head_size = content_limit // 2
                tail_size = content_limit - head_size
                head = stream.read(head_size)
                tail = b""
                if tail_size:
                    stream.seek(-tail_size, os.SEEK_END)
                    tail = stream.read(tail_size)
                raw = head + marker + tail
    except OSError:
        return "", False, 0
    truncated = size > limit
    return raw.decode("utf-8", errors="replace"), truncated, size


def _bound_text(value: Any, *, limit: int | None = None) -> tuple[str, bool, int]:
    """Apply the same head/tail budget when no capture file is available."""

    limit = _capture_limit() if limit is None else max(1, int(limit))
    raw = str(value or "").encode("utf-8", errors="replace")
    size = len(raw)
    if size <= limit:
        return raw.decode("utf-8", errors="replace"), False, size
    marker = f"\n...[output truncated; {size - limit} bytes omitted]...\n".encode("utf-8")
    content_limit = max(0, limit - len(marker))
    head_size = content_limit // 2
    tail_size = content_limit - head_size
    tail = raw[-tail_size:] if tail_size else b""
    bounded = raw[:head_size] + marker + tail
    return bounded.decode("utf-8", errors="replace"), True, size


def _child_bootstrap() -> str:
    """Code installed next to one investigation script.

    It intentionally exposes only a mapping of public file names, a scratch
    path and the version-bound facts bridge.  It never exposes parent paths or
    a write handle for an input/candidate workbook.
    """

    return r'''
from __future__ import annotations
import json, os, time, uuid
from pathlib import Path
''' + INPUTS_MAPPING_SOURCE + r'''

_inputs_raw = json.loads(os.environ.get("TABLEFLOW_INVESTIGATION_INPUTS", "{}"))
_inputs = {str(k): Path(str(v)) for k, v in _inputs_raw.items()}
inputs = ReadOnlyInputs(_inputs)
_outputs_raw = json.loads(os.environ.get("TABLEFLOW_INVESTIGATION_OUTPUTS", "{}"))
_outputs = {str(k): Path(str(v)) for k, v in _outputs_raw.items()}
scratch = Path(os.environ["TABLEFLOW_INVESTIGATION_SCRATCH"])
_requests = Path(os.environ["TABLEFLOW_INVESTIGATION_FACT_REQUESTS"])
_responses = Path(os.environ["TABLEFLOW_INVESTIGATION_FACT_RESPONSES"])
_fact_timeout = float(os.environ.get("TABLEFLOW_INVESTIGATION_FACT_TIMEOUT", "15"))

def _bounded_input_names(limit=12):
    names = sorted((str(name) for name in inputs), key=str.casefold)
    shown = names[:max(1, int(limit))]
    suffix = f", ... (+{len(names) - len(shown)} more)" if len(names) > len(shown) else ""
    return ", ".join(repr(name) for name in shown) + suffix

class _ReadOnlyOutputs:
    """Import-compatible output handle that cannot create a candidate."""
    _message = (
        "tableflow_task.outputs is unavailable in inspect mode; write only to "
        "tableflow_task.scratch. Deliverables require the writable output paths supplied by the active execution environment."
    )

    def _deny(self, *args, **kwargs):
        raise PermissionError(self._message)

    __truediv__ = _deny
    __getitem__ = _deny
    joinpath = _deny
    open = _deny
    mkdir = _deny
    write_text = _deny
    write_bytes = _deny
    unlink = _deny

    def __repr__(self):
        return "<read-only tableflow_task.outputs (inspect mode)>"

class _BoundReadOnlyOutputs(ReadOnlyInputs):
    """Exact saved-file handles; the sandbox denies mutations of their paths."""
    def __truediv__(self, name):
        if not isinstance(name, str) or name not in _outputs:
            raise ValueError("outputs requires an exact saved filename: " + repr(sorted(_outputs)))
        return self[name]

    def joinpath(self, name):
        return self / name

outputs = _BoundReadOnlyOutputs(_outputs) if _outputs else _ReadOnlyOutputs()

def _fact_request(payload):
    request_id = "fact_" + uuid.uuid4().hex[:12]
    request = _requests / (request_id + ".json")
    response = _responses / (request_id + ".json")
    body = dict(payload)
    body["request_id"] = request_id
    temporary = request.with_name("." + request.name + ".tmp")
    temporary.write_text(json.dumps(body, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    temporary.replace(request)
    deadline = time.monotonic() + _fact_timeout
    while time.monotonic() < deadline:
        if response.exists():
            result = json.loads(response.read_text(encoding="utf-8"))
            if result.get("ok") is not True:
                raise RuntimeError(str(result.get("error") or "fact query failed"))
            return result.get("facts")
        time.sleep(0.03)
    raise TimeoutError(
        "fact query timed out; parent facts service did not return before the timeout"
    )

class _Facts:
    def range(self, file=None, sheet=None, a1=None, fields=None):
        target = "inputs"
        if isinstance(file, Path):
            matches = [(kind, name) for kind, binding in (("inputs", _inputs), ("outputs", _outputs))
                       for name, path in binding.items() if file == path]
            if len(matches) != 1:
                raise ValueError("file Path must be an exact bound inputs/outputs handle")
            target, file = matches[0]
        elif isinstance(file, str) and file not in _inputs and file in _outputs:
            # Preserve an existing explicit, output-only filename. A name
            # present in both namespaces always means original input; the
            # outputs Path disambiguates the saved version without a guess.
            target = "outputs"
        binding = _inputs if target == "inputs" else _outputs
        if not isinstance(file, str) or file not in binding:
            raise ValueError("file is required and must be an exact bound filename or inputs/outputs Path. Input names: " +
                             _bounded_input_names() + "; selected output names: " + repr(sorted(_outputs)) +
                             ". Select a saved file with candidate_id (and artifact_name if needed) "
                             "on this inspection call; no latest candidate is selected implicitly.")
        if not isinstance(sheet, str) or not sheet.strip():
            raise ValueError("sheet must be a non-empty string")
        if not isinstance(a1, str) or not a1.strip():
            raise ValueError("a1 must be a non-empty A1 range")
        if fields is not None and (not isinstance(fields, list) or any(not isinstance(x, str) for x in fields)):
            raise ValueError("fields must be a list of strings")
        payload = {"file": file, "sheet": sheet, "a1": a1, "fields": fields}
        if target == "outputs":
            payload["target"] = "outputs"
        return _fact_request(payload)

facts = _Facts()

# ``tableflow_investigation`` is retained only as a compatibility import.  The
# public core surface and all new examples use ``tableflow_task``.
__all__ = ["inputs", "scratch", "outputs", "facts"]
''' + PYTHON_WORKBOOK_ACTIONS


@dataclass(frozen=True)
class BashBackend:
    """Explicitly configured Bash backend.

    A normal Windows ``bash.exe`` or WSL is not considered isolated.  A
    backend becomes available only when the deployment explicitly chooses a
    trusted-local process (or a configured container command).  This keeps a
    tool from silently granting the agent access to the user's machine.
    """

    kind: str
    executable: str
    warning: str = ""
    image: str | None = None

    @classmethod
    def from_environment(cls) -> "BashBackend | None":
        kind = os.getenv("DF_PROCESSING_SDK_BASH_BACKEND", "").strip().casefold()
        if kind == "trusted-local":
            if os.getenv("DF_PROCESSING_SDK_BASH_TRUSTED_LOCAL", "") not in {
                "1", "true", "yes", "on"
            }:
                return None
            # ``sh`` is not a Bash ABI and does not accept the same startup
            # flags.  Do not silently expose it under a tool named
            # ``run_bash``; deployments may configure a real bash.exe or a
            # container backend instead.
            executable = shutil.which("bash")
            if executable:
                return cls(kind, executable, "trusted-local execution has the agent user's OS permissions")
            return None
        # WSL interop exposes /mnt/c and is not an isolation boundary.  Docker
        # needs an image plus a separate volume policy; handled by the caller
        # only when all settings are present.
        if kind in {"wsl", "docker", "podman"}:
            executable = shutil.which(kind)
            image = os.getenv("DF_PROCESSING_SDK_BASH_IMAGE", "").strip()
            if executable and kind in {"docker", "podman"} and image:
                # A configured image must already exist locally.  Asking the
                # CLI to inspect it is read-only and avoids an implicit pull
                # (which would violate the network/credential boundary).
                try:
                    probe = subprocess.run(
                        [executable, "image", "inspect", image],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    return None
                if probe.returncode == 0:
                    return cls(kind, executable, image=image)
        return None

    @property
    def available(self) -> bool:
        return bool(self.executable)


class InvestigationSession:
    """Run bounded investigations and service facts for one agent session."""

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        private_root: str | Path | None = None,
        evidence_store: WorkbookEvidenceStore | None = None,
        candidate_resolver: Callable[[str, str], tuple[Path | None, str]] | None = None,
        source_version: str = "workspace",
        sandbox_enabled: bool = True,
        max_calls: int = 32,
        deadline_provider: Callable[[], float | None] | None = None,
        observation_transport: Any = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.private_root = (
            Path(private_root).resolve()
            if private_root is not None
            else self.workspace_root / ".dfi"
        )
        self.evidence_store = evidence_store or WorkbookEvidenceStore()
        self.candidate_resolver = candidate_resolver
        self.source_version = str(source_version)
        self.sandbox_enabled = bool(sandbox_enabled)
        self.max_calls = max(1, int(max_calls))
        self.deadline_provider = deadline_provider
        # Optional existing observation transport.  Investigation output is
        # never a candidate, but a large stream should still be resumable by
        # the same read_observation tool instead of exposing a new protocol.
        self.observation_transport = observation_transport
        self.calls = 0
        self._session_root: Path | None = None
        self._session_id: str | None = None
        self._scratch_root: Path | None = None
        self._session_unusable = False
        self._lock = threading.RLock()

    def _public_inputs(
        self,
        *,
        candidate_id: str,
        artifact_name: str,
        allow_empty: bool = False,
    ) -> tuple[dict[str, Path], Path | None, str | None]:
        if (
            not self.workspace_root.is_dir()
            or self.workspace_root.is_symlink()
            or getattr(self.workspace_root, "is_junction", lambda: False)()
        ):
            return {}, None, "public input root is unavailable or is a link"
        if candidate_id:
            if self.candidate_resolver is None:
                return {}, None, "candidate inspection is unavailable in this session"
            candidate, error = self.candidate_resolver(candidate_id, artifact_name)
            if candidate is None:
                return {}, None, error or "candidate artifact is unavailable"
            candidate = Path(candidate)
            if (
                candidate.is_symlink()
                or getattr(candidate, "is_junction", lambda: False)()
                or not candidate.is_file()
                or candidate.suffix.casefold() not in _TABULAR_INPUT_SUFFIXES
            ):
                return {}, None, "candidate artifact is not a supported tabular file"
            candidate = candidate.resolve()
            name = artifact_name.strip() if artifact_name.strip() else candidate.name
            return {name: candidate}, candidate, None
        files = {
            path.name: path.resolve()
            for path in sorted(self.workspace_root.iterdir())
            if (
                path.is_file()
                and not path.is_symlink()
                and not getattr(path, "is_junction", lambda: False)()
                and path.resolve().parent == self.workspace_root
                and path.suffix.casefold() in _TABULAR_INPUT_SUFFIXES
            )
        }
        if not files and not allow_empty:
            return {}, None, "no public tabular input is available"
        return files, None, None

    def _validate_selector(
        self,
        *,
        candidate_id: Any,
        artifact_name: Any,
    ) -> tuple[str, str, str | None]:
        if candidate_id is not None and not isinstance(candidate_id, str):
            return "", "", "candidate_id must be a string"
        if artifact_name is not None and not isinstance(artifact_name, str):
            return "", "", "artifact_name must be a string"
        candidate = str(candidate_id or "").strip()
        artifact = str(artifact_name or "").strip()
        if artifact and not _valid_artifact_name(artifact):
            return "", "", "artifact_name must be one legal filename without path separators"
        if artifact and not candidate:
            return "", "", "artifact_name requires candidate_id"
        return candidate, artifact, None

    def _begin_call(self) -> str | None:
        with self._lock:
            if self.calls >= self.max_calls:
                return "investigation call budget exhausted"
            self.calls += 1
        return None

    def _effective_timeout(self, requested: int) -> tuple[int | None, str | None]:
        """Clip one investigation to the active task deadline, if supplied."""

        if self.deadline_provider is None:
            return requested, None
        try:
            deadline = self.deadline_provider()
        except Exception:
            return None, "task deadline is unavailable"
        if deadline is None:
            return requested, None
        try:
            remaining = float(deadline) - time.monotonic()
        except (TypeError, ValueError):
            return None, "task deadline is invalid"
        if remaining <= 0:
            return None, "task total deadline exhausted before investigation"
        # The shared process runner uses whole-second limits and a minimum of
        # one second.  Refuse a call that cannot fit that minimum instead of
        # rounding up and silently extending the enclosing task deadline.
        remaining_seconds = int(remaining)
        if remaining_seconds < 1:
            return None, "task deadline is too close for a one-second investigation"
        effective = min(requested, remaining_seconds)
        return effective, None

    def _make_dirs(self) -> tuple[Path, Path, Path, Path]:
        """Create per-session scratch and per-call control directories.

        Scratch is deliberately outside the call directory so a second
        investigation in the same agent session can read files produced by the
        first one.  Scripts, captures and facts mailboxes remain call-local.
        The caller holds ``self._lock`` for the complete invocation, so two
        calls in one session cannot race on shared scratch or the evidence
        store.
        """

        self.private_root.mkdir(parents=True, exist_ok=True)
        if self.private_root.is_symlink() or getattr(self.private_root, "is_junction", lambda: False)():
            raise RuntimeError("investigation private root must not be a link")
        if self._session_root is None:
            self._session_root = self.private_root / _short_id("is")
            self._session_root.mkdir(parents=True, exist_ok=True)
            self._session_id = self._session_root.name
        if (
            self._session_root.is_symlink()
            or getattr(self._session_root, "is_junction", lambda: False)()
        ):
            raise RuntimeError("investigation session root must not be a link")
        scratch = self._scratch_root or self._session_root / "s"
        run_dir = self._session_root / _short_id("i")
        requests = run_dir / "rq"
        responses = run_dir / "rs"
        for path in (run_dir, scratch, requests, responses):
            path.mkdir(parents=True, exist_ok=True)
        return run_dir, scratch, requests, responses

    def snapshot_scratch(self, destination: Path) -> dict[str, Any] | None:
        """Freeze task files for one replayable edit, never a live write mount."""
        with self._lock:
            if self._session_unusable:
                raise RuntimeError('investigation session cleanup is incomplete')
            _, scratch, _, _ = self._make_dirs()
            ticket = copy_scratch_snapshot(scratch, destination)
            # Keep the old no-workspace wrapper byte-identical on the empty path.
            return ticket if ticket['files'] or ticket['directories'] else None

    def adopt_scratch(self, source: Path) -> None:
        """Promote completed edits by copy, not by mutating a saved candidate.

        A failed copy leaves the previous session root untouched. The caller
        must first verify successful execution and the owner's cleanup gate.
        """
        with self._lock:
            if self._session_unusable:
                raise RuntimeError('investigation session cleanup is incomplete')
            self._make_dirs()
            assert self._session_root is not None
            target = self._session_root / _short_id('s')
            copy_scratch_snapshot(source, target)
            self._scratch_root = target

    def _finish_fact_service(
        self,
        stop: threading.Event,
        service: threading.Thread,
    ) -> bool:
        """Stop the facts worker and return an explicit lifecycle fact."""

        stop.set()
        try:
            service.join(timeout=_DEFAULT_FACT_SERVICE_JOIN_SECONDS)
        except RuntimeError:
            # A thread which failed to start is already stopped; retain the
            # explicit false value only for a live thread below.
            pass
        stopped = not service.is_alive()
        if not stopped:
            # A non-terminating facts worker may still hold the evidence store.
            # Do not allow another call in this session to race it.
            self._session_unusable = True
        return stopped

    def _fact_payload(
        self,
        request: dict[str, Any],
        input_map: dict[str, Path],
    ) -> dict[str, Any]:
        file_name = request.get("file")
        sheet = request.get("sheet")
        a1 = request.get("a1")
        if not isinstance(file_name, str) or file_name not in input_map:
            return {
                "ok": False,
                "error": (
                    "file is required and must name a bound read-only input; "
                    f"available: {sorted(input_map)}"
                ),
            }
        if not isinstance(sheet, str) or not sheet.strip():
            return {"ok": False, "error": "sheet must be a non-empty string"}
        if not isinstance(a1, str) or not a1.strip():
            return {"ok": False, "error": "a1 must be a non-empty A1 range"}
        normalized_range = normalize_finite_range(a1)
        if normalized_range is None:
            return {"ok": False, "error": "a1 must be a finite A1 range"}
        try:
            min_col, min_row, max_col, max_row = range_boundaries(normalized_range)
        except (TypeError, ValueError):
            return {"ok": False, "error": "a1 must be a finite A1 range"}
        count = (max_col - min_col + 1) * (max_row - min_row + 1)
        if count > _MAX_FACT_CELLS:
            return {"ok": False, "error": f"a1 exceeds {_MAX_FACT_CELLS} cells; narrow the range"}
        cells = [
            f"{sheet}!{get_column_letter(col)}{row}"
            for row in range(min_row, max_row + 1)
            for col in range(min_col, max_col + 1)
        ]
        source_path = input_map[file_name]
        if source_path.suffix.casefold() not in WORKBOOK_EVIDENCE_SUFFIXES:
            return {
                "ok": False,
                "error": "facts.range requires a supported workbook input; use Python readers for CSV/JSON/Parquet",
            }
        normalized_fields, fields_error = normalize_observation_fields(request.get("fields"))
        if fields_error:
            return {"ok": False, "error": fields_error}
        requested_fields = set(normalized_fields or ())
        unsupported_fields = requested_fields - _FACTS_SUPPORTED_FIELDS
        if unsupported_fields:
            return {
                "ok": False,
                "error": "facts.range fields are not supported: " + ", ".join(sorted(unsupported_fields)),
            }
        # The default facts call is deliberately cheap and local: it returns
        # the evidence store's cell/value/formula/cache/format facts without
        # walking a workbook-wide dependency graph or nearby context.  Those
        # expansions are opt-in field groups, so a model that needs them asks
        # for them explicitly rather than paying the cost on every probe.
        context_radius = 1 if "context" in requested_fields else 0
        include_dependencies = "dependencies" in requested_fields
        include_reference_facts = "reference_facts" in requested_fields
        shared = read_cell_facts(
            self.evidence_store,
            source_path,
            cells,
            context_radius=context_radius,
            include_dependencies=include_dependencies,
            include_reference_facts=include_reference_facts,
            fields=normalized_fields,
            source_name=file_name,
            source_version=self.source_version,
            max_cells=_MAX_FACT_CELLS,
            batch_size=_FACT_BATCH_SIZE,
        )
        if not shared.get("ok"):
            detail = str(shared.get("error") or "fact query failed")
            return {"ok": False, "error": _redact(detail, (source_path, self.workspace_root, self.private_root)),
                    "error_info": {key: value for key, value in (shared.get("error_info") or {}).items()
                                   if key != "message"}}
        shared_payload = dict(shared.get("facts") or {})
        # The Python facade has historically called this binding ``source``;
        # keep the evidence reader's internal ``path`` out of its public shape.
        shared_payload.pop("path", None)
        facts_payload: dict[str, Any] = {
            "schema_version": shared_payload.get("schema_version", "tableflow.processing.facts.v1"),
            "source": file_name,
            "sheet": sheet,
            "requested_range": normalized_range,
            "requested_fields": list(normalized_fields) if normalized_fields is not None else None,
            **shared_payload,
        }
        return {
            "ok": True,
            "facts": facts_payload,
        }

    @staticmethod
    def _normalize_python_value(fact: dict[str, Any]) -> None:
        """Compatibility wrapper for the shared Python fact projection."""
        _normalize_python_value_shared(fact)

    @staticmethod
    def _project_fact(fact: dict[str, Any], fields: list[str]) -> None:
        """Compatibility wrapper for the shared observation projection."""
        projected = _project_cell_fact_shared(fact, fields)
        fact.clear()
        fact.update(projected)

    def _serve_requests(
        self,
        requests: Path,
        responses: Path,
        input_map: dict[str, Path],
        stop: threading.Event,
        output_map: dict[str, Path] | None = None,
    ) -> None:
        seen: set[str] = set()
        while not stop.is_set():
            try:
                files = sorted(requests.glob("fact_*.json"))
            except OSError:
                files = []
            for path in files:
                request_id = path.stem
                if request_id in seen:
                    continue
                seen.add(request_id)
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    target = payload.get("target", "inputs") if isinstance(payload, dict) else None
                    if target not in {"inputs", "outputs"}:
                        result = {"ok": False, "error": "fact target must be inputs or outputs"}
                    else:
                        binding = input_map if target == "inputs" else (output_map or {})
                        result = self._fact_payload(payload, binding)
                        if target == "outputs" and result.get("ok") is True:
                            result["facts"]["source_kind"] = "candidate"
                    if isinstance(result, dict):
                        result["request_id"] = request_id
                except Exception as exc:
                    result = {
                        "ok": False,
                        "error": f"fact service error: {type(exc).__name__}",
                        "request_id": request_id,
                    }
                try:
                    _atomic_json(responses / f"{request_id}.json", result)
                except OSError:
                    pass
            stop.wait(0.03)

    @staticmethod
    def _decorate_execution_result(
        result: Any,
        *,
        mode: str,
        stderr: str,
        uncaught_event: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Attach investigation-specific, evidence-backed responsibility.

        The shared runner deliberately labels a non-zero exit as ``unknown``
        until its owning workflow proves the cause.  Investigation has the
        same boundary: a traceback or shell parser/command error is actionable
        evidence, while a bare ``exit 1`` (for example ``grep`` no-match) is
        left unknown.  No business-correctness judgment is made here.
        """

        event = getattr(result, "execution_event", {})
        event = dict(event) if isinstance(event, dict) else {}
        event["stage"] = "investigation"
        evidence = dict(event.get("cause_evidence") or {})
        evidence["entrypoint"] = "investigation_program"
        event["cause_evidence"] = evidence
        event = _classify_program_failure(
            event,
            stderr,
            uncaught_event=uncaught_event,
        )
        if mode == "bash" and event.get("state") == "failed" and event.get("origin") == "unknown":
            lowered = str(stderr or "").casefold()
            shell_reason = (
                "shell_syntax_error"
                if "syntax error" in lowered or "unexpected token" in lowered
                else "command_not_found"
                if "command not found" in lowered or " not found" in lowered
                else None
            )
            if shell_reason is not None:
                event["origin"] = "model_program"
                event["model_actionable"] = True
                details = dict(event.get("cause_evidence") or {})
                details["stderr_classification"] = shell_reason
                event["cause_evidence"] = details
        setattr(result, "execution_event", event)
        return event

    def run(
        self,
        *,
        code: str | None = None,
        command: str | None = None,
        candidate_id: Any = None,
        artifact_name: Any = None,
        timeout_seconds: Any = None,
        core_output_view: bool = False,
    ) -> dict[str, Any]:
        if (code is None) == (command is None):
            return self._error(
                "exactly one of code or command is required",
                code="invalid_request",
            )
        if type(core_output_view) is not bool or (core_output_view and command is not None):
            return self._error("core output inspection requires a Python invocation", code="invalid_request")
        if code is not None:
            text, error = _normal_text(code, name="code", maximum=_MAX_CODE_BYTES)
            mode = "python"
        else:
            text, error = _normal_text(command, name="command", maximum=_MAX_COMMAND_BYTES)
            mode = "bash"
        if error:
            return self._error(error, code="invalid_request")
        timeout, error = _bounded_timeout(timeout_seconds)
        if error or timeout is None:
            return self._error(error or "invalid timeout", code="invalid_request")
        candidate, artifact, error = self._validate_selector(
            candidate_id=candidate_id,
            artifact_name=artifact_name,
        )
        if error:
            return self._error(error, code="invalid_request")
        input_map, _selected, resolution_error = self._public_inputs(
            candidate_id=candidate,
            artifact_name=artifact,
        )
        if resolution_error:
            return self._error(resolution_error, code="input_resolution_failed")
        effective_timeout, deadline_error = self._effective_timeout(timeout)
        if deadline_error or effective_timeout is None:
            return self._error(
                deadline_error or "task total deadline exhausted before investigation",
                code="task_deadline_exhausted",
            )
        backend = None
        if mode == "bash":
            backend = BashBackend.from_environment()
            if backend is None:
                return self._error(
                    "Bash investigation is unavailable: no explicitly configured isolated backend",
                    code="capability_unavailable",
                    details={"backend": "none", "wsl_isolation": "not assumed"},
                )
        if not self._lock.acquire(timeout=effective_timeout):
            _, deadline_error = self._effective_timeout(timeout)
            return self._error(
                deadline_error or "investigation session is busy; no program was started",
                code="task_deadline_exhausted" if deadline_error else "investigation_session_busy",
            )
        try:
            if self._session_unusable:
                return self._error(
                    "investigation session is unavailable because its facts worker did not stop",
                    code="investigation_session_unavailable",
                )
            effective_timeout, deadline_error = self._effective_timeout(timeout)
            if deadline_error or effective_timeout is None:
                return self._error(
                    deadline_error or "task total deadline exhausted before investigation",
                    code="task_deadline_exhausted",
                )
            input_map, _selected, resolution_error = self._public_inputs(
                candidate_id=candidate, artifact_name=artifact,
            )
            if resolution_error:
                return self._error(resolution_error, code="input_resolution_failed")
            output_map = {}
            if core_output_view and candidate:
                # The core namespace does not change the meaning of inputs
                # between inspect and edit. The legacy investigation entrance
                # keeps its selected-source aliases unchanged.
                output_map = input_map
                input_map, _, resolution_error = self._public_inputs(candidate_id="", artifact_name="", allow_empty=True)
                if resolution_error:
                    return self._error(resolution_error, code="input_resolution_failed")
            call_error = self._begin_call()
            if call_error:
                return self._error(call_error, code="investigation_budget_exhausted")
            if mode == "python":
                return self._run_python(
                    text or "", input_map, effective_timeout, candidate, artifact,
                    output_map=output_map,
                )
            assert backend is not None
            return self._run_bash(
                text or "", input_map, effective_timeout, candidate, artifact, backend
            )
        finally:
            self._lock.release()

    def _run_python(
        self,
        code: str,
        input_map: dict[str, Path],
        timeout: int,
        candidate_id: str,
        artifact_name: str,
        *,
        output_map: dict[str, Path] | None = None,
    ) -> dict[str, Any]:
        try:
            run_dir, scratch, requests, responses = self._make_dirs()
            script = run_dir / "p.py"
            helper = run_dir / "tableflow_task.py"
            compatibility_helper = run_dir / "tableflow_investigation.py"
            script.write_text(code, encoding="utf-8")
            helper.write_text(_child_bootstrap(), encoding="utf-8")
            compatibility_helper.write_text(
                "from tableflow_task import *  # compatibility alias\n",
                encoding="utf-8",
            )
            capture = run_dir / "c"
            # Investigation inputs must remain read-only even when a caller
            # disabled the legacy candidate sandbox switch.  The container
            # path below has its own OS boundary; trusted-local Python uses
            # the existing process-local policy unconditionally.
            env = _execution_environment(
                script=script,
                input_root=self.workspace_root,
                output_root=scratch,
                sandbox_enabled=True,
            )
            # `_execution_environment` deliberately only includes the normal
            # candidate roots; add the exact immutable candidate parent if a
            # candidate was selected, and prepend the generated helper path.
            read_roots = [
                Path(item).resolve()
                for item in json.loads(env.get("DF_PROCESSING_SANDBOX_READ_ROOTS", "[]"))
            ]
            read_roots.extend(path.parent for path in input_map.values())
            read_roots.extend(path.parent for path in (output_map or {}).values())
            env["DF_PROCESSING_SANDBOX_READ_ROOTS"] = json.dumps(
                [str(path) for path in dict.fromkeys(read_roots)], ensure_ascii=False
            )
            write_roots = [
                Path(item).resolve()
                for item in json.loads(env.get("DF_PROCESSING_SANDBOX_WRITE_ROOTS", "[]"))
            ]
            # The child facts client writes request envelopes here.  Responses
            # are parent-owned and therefore never added as a child write
            # root.  Both directories are below this invocation's private
            # run directory and are not public input/candidate paths.
            write_roots.append(requests)
            env["DF_PROCESSING_SANDBOX_WRITE_ROOTS"] = json.dumps(
                [str(path) for path in dict.fromkeys(write_roots)], ensure_ascii=False
            )
            env["PYTHONPATH"] = os.pathsep.join(
                [str(run_dir), env.get("PYTHONPATH", "")]
            )
            env["TABLEFLOW_INVESTIGATION_INPUTS"] = json.dumps(
                {name: str(path) for name, path in input_map.items()}, ensure_ascii=False
            )
            env["TABLEFLOW_INVESTIGATION_OUTPUTS"] = json.dumps(
                {name: str(path) for name, path in (output_map or {}).items()}, ensure_ascii=False
            )
            env["TABLEFLOW_INVESTIGATION_SCRATCH"] = str(scratch)
            env["TABLEFLOW_INVESTIGATION_FACT_REQUESTS"] = str(requests)
            env["TABLEFLOW_INVESTIGATION_FACT_RESPONSES"] = str(responses)
            uncaught_root = run_dir / ".t"
            uncaught_root.mkdir(parents=True, exist_ok=True)
            # The per-call run directory already supplies uniqueness.  Keep a
            # stable basename so a container mount can point at exactly the
            # same event file that the parent reads.
            uncaught_path = uncaught_root / "uncaught.json"
            env["DF_PROCESSING_UNCAUGHT_EVENT_PATH"] = str(uncaught_path)
            stop = threading.Event()
            service = threading.Thread(
                target=self._serve_requests,
                args=(requests, responses, input_map, stop, output_map),
                name="tableflow-investigation-facts",
                daemon=True,
            )
            service.start()
            try:
                result = _run_command(
                    [sys.executable, "-X", "utf8", "-B", str(script)],
                    cwd=run_dir,
                    env=env,
                    timeout_sec=timeout,
                    total_timeout_sec=timeout,
                    execution_dir=capture,
                )
            finally:
                facts_service_stopped = self._finish_fact_service(stop, service)
            stdout, out_truncated, out_bytes = _read_capture(capture / "stdout.log")
            stderr, err_truncated, err_bytes = _read_capture(capture / "stderr.log")
            # `_run_command` returns bounded tails.  Reading the files gives a
            # lossless investigation response up to a separate safe cap.
            if not stdout:
                stdout, fallback_truncated, fallback_bytes = _bound_text(result.stdout)
                out_truncated = out_truncated or fallback_truncated
                out_bytes = out_bytes or fallback_bytes
            if not stderr:
                stderr, fallback_truncated, fallback_bytes = _bound_text(result.stderr)
                err_truncated = err_truncated or fallback_truncated
                err_bytes = err_bytes or fallback_bytes
            uncaught_event = _read_uncaught_event(uncaught_path)
            self._decorate_execution_result(
                result,
                mode="python",
                stderr=stderr,
                uncaught_event=uncaught_event,
            )
            return self._receipt(
                mode="python",
                execution_id=run_dir.name,
                result=result,
                stdout=stdout,
                stderr=stderr,
                stdout_truncated=out_truncated,
                stderr_truncated=err_truncated,
                stdout_bytes=out_bytes,
                stderr_bytes=err_bytes,
                input_map=input_map,
                candidate_id=candidate_id,
                artifact_name=artifact_name,
                scratch=scratch,
                capture=capture,
                facts_service_stopped=facts_service_stopped,
                output_map=output_map,
            )
        except Exception as exc:
            return self._error(
                f"investigation setup failed: {type(exc).__name__}: {exc}",
                code="investigation_setup_failed",
            )

    @staticmethod
    def _container_limits() -> tuple[list[str], dict[str, Any]]:
        """Return portable Docker/Podman resource flags and audit facts."""

        memory, memory_configured = _validated_container_value(
            "DF_PROCESSING_SDK_BASH_MEMORY", _DEFAULT_CONTAINER_MEMORY, r"[0-9]+[kKmMgGtT]?"
        )
        cpus, cpus_configured = _validated_container_value(
            "DF_PROCESSING_SDK_BASH_CPUS", _DEFAULT_CONTAINER_CPUS, r"[0-9]+(?:\.[0-9]+)?"
        )
        pids, pids_configured = _validated_container_value(
            "DF_PROCESSING_SDK_BASH_PIDS_LIMIT", _DEFAULT_CONTAINER_PIDS, r"[1-9][0-9]{0,5}"
        )
        scratch_raw = os.getenv("DF_PROCESSING_SDK_BASH_SCRATCH_BYTES", "")
        scratch_limit: int | None = None
        try:
            if scratch_raw.strip():
                scratch_limit = max(1_048_576, int(scratch_raw))
        except (TypeError, ValueError):
            scratch_limit = None
        options = [
            "--memory",
            memory,
            "--cpus",
            cpus,
            "--pids-limit",
            pids,
        ]
        return options, {
            "memory": memory,
            "cpus": cpus,
            "pids_limit": int(pids),
            "configured": memory_configured and cpus_configured and pids_configured,
            "scratch_bytes": scratch_limit,
            "scratch_quota_enforced": False,
        }

    @staticmethod
    def _container_cleanup(
        backend: BashBackend,
        container_name: str,
        cidfile: Path,
    ) -> dict[str, Any]:
        """Stop and remove a daemon-owned container, retaining proof status."""

        def run_cli(arguments: list[str]) -> tuple[int | None, str]:
            try:
                completed = subprocess.run(
                    [backend.executable, *arguments],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return None, "timeout"
            except OSError as exc:
                return None, type(exc).__name__
            detail = (completed.stdout or "") + (completed.stderr or "")
            return int(completed.returncode), detail[-2_000:]

        def missing(returncode: int | None, detail: str) -> bool:
            if returncode == 0:
                return False
            lowered = detail.casefold()
            return any(
                marker in lowered
                for marker in ("no such object", "no such container", "not found", "does not exist")
            )

        inspect_code, inspect_detail = run_cli(
            ["inspect", "--format={{.State.Status}}", container_name]
        )
        if inspect_code is None:
            return {
                "owner": "bash_container",
                "complete": False,
                "safe_to_reuse": False,
                "status": "inspect_timeout_or_error",
            }
        if inspect_code != 0:
            if missing(inspect_code, inspect_detail) and not cidfile.exists():
                return {
                    "owner": "bash_container",
                    "complete": True,
                    "safe_to_reuse": True,
                    "status": "not_started_or_already_absent",
                }
            return {
                "owner": "bash_container",
                "complete": False,
                "safe_to_reuse": False,
                "status": "inspect_failed",
            }

        status = inspect_detail.strip().splitlines()[-1].strip().casefold()
        stop_code: int | None = 0
        if status in {"created", "running", "restarting", "paused"}:
            stop_code, _ = run_cli(["stop", "--time", "2", container_name])
        rm_code, _ = run_cli(["rm", "-f", container_name])
        after_code, after_detail = run_cli(
            ["inspect", "--format={{.State.Status}}", container_name]
        )
        absent_after = after_code != 0 and missing(after_code, after_detail)
        complete = stop_code == 0 and rm_code == 0 and absent_after
        return {
            "owner": "bash_container",
            "complete": complete,
            "safe_to_reuse": complete,
            "status": "removed" if complete else "cleanup_incomplete",
        }

    def _run_bash(
        self,
        command: str,
        input_map: dict[str, Path],
        timeout: int,
        candidate_id: str,
        artifact_name: str,
        backend: BashBackend,
    ) -> dict[str, Any]:
        """Run a real, non-interactive Bash command with the same facts bridge.

        Trusted-local mode is an explicit development opt-in.  Container mode
        is the production boundary: only public inputs (and a selected
        immutable candidate), scratch, the facts request/response mailbox, and
        the generated helper are mounted.  Docker/Podman is never pulled or
        configured implicitly.
        """
        try:
            run_dir, scratch, requests, responses = self._make_dirs()
            runtime_dir = run_dir / "rt"
            runtime_dir.mkdir(parents=True, exist_ok=True)
            script = runtime_dir / "b.sh"
            helper = runtime_dir / "tableflow_investigation.py"
            script.write_text("#!/usr/bin/env bash\n" + command + "\n", encoding="utf-8")
            helper.write_text(_child_bootstrap(), encoding="utf-8")
            capture = run_dir / "c"
            uncaught_root = run_dir / ".t"
            uncaught_root.mkdir(parents=True, exist_ok=True)
            uncaught_path = uncaught_root / "uncaught.json"
            container_name = f"tf-inv-{run_dir.name}"
            cidfile = run_dir / "cid"
            container_cleanup: dict[str, Any] | None = None
            container_resource_limits: dict[str, Any] | None = None

            if backend.kind == "trusted-local":
                env = _execution_environment(
                    script=script,
                    input_root=self.workspace_root,
                    output_root=scratch,
                    sandbox_enabled=True,
                )
                read_roots = [
                    Path(item).resolve()
                    for item in json.loads(env.get("DF_PROCESSING_SANDBOX_READ_ROOTS", "[]"))
                ]
                read_roots.extend(path.parent for path in input_map.values())
                env["DF_PROCESSING_SANDBOX_READ_ROOTS"] = json.dumps(
                    [str(path) for path in dict.fromkeys(read_roots)], ensure_ascii=False
                )
                write_roots = [
                    Path(item).resolve()
                    for item in json.loads(env.get("DF_PROCESSING_SANDBOX_WRITE_ROOTS", "[]"))
                ]
                write_roots.append(requests)
                env["DF_PROCESSING_SANDBOX_WRITE_ROOTS"] = json.dumps(
                    [str(path) for path in dict.fromkeys(write_roots)], ensure_ascii=False
                )
                env["PYTHONPATH"] = os.pathsep.join(
                    [str(run_dir), env.get("PYTHONPATH", "")]
                )
                env["TABLEFLOW_INVESTIGATION_INPUTS"] = json.dumps(
                    {name: str(path) for name, path in input_map.items()}, ensure_ascii=False
                )
                env["TABLEFLOW_INVESTIGATION_SCRATCH"] = str(scratch)
                env["TABLEFLOW_INVESTIGATION_FACT_REQUESTS"] = str(requests)
                env["TABLEFLOW_INVESTIGATION_FACT_RESPONSES"] = str(responses)
                env["DF_PROCESSING_UNCAUGHT_EVENT_PATH"] = str(uncaught_path)
                argv = [backend.executable, "--noprofile", "--norc", str(script)]
                cwd = scratch
            else:
                image = str(backend.image or os.getenv("DF_PROCESSING_SDK_BASH_IMAGE", "")).strip()
                if not image:
                    return self._error("Bash container image is not configured", code="capability_unavailable")
                # Mount only the public root, an optional candidate parent,
                # scratch, the facts mailbox, and a writable event directory.
                # The model receives container paths, never host path strings.
                container_inputs: dict[str, str] = {}
                candidate_parents: list[Path] = []
                for name, path in input_map.items():
                    if path.parent == self.workspace_root:
                        container_inputs[name] = f"/inputs/{path.name}"
                    else:
                        if path.parent not in candidate_parents:
                            candidate_parents.append(path.parent)
                        container_inputs[name] = f"/candidate/{path.name}"
                env = _execution_environment(
                    script=script,
                    input_root=self.workspace_root,
                    output_root=scratch,
                    sandbox_enabled=False,
                )
                env.update(
                    {
                        "TABLEFLOW_INVESTIGATION_INPUTS": json.dumps(
                            container_inputs, ensure_ascii=False
                        ),
                        "TABLEFLOW_INVESTIGATION_SCRATCH": "/scratch",
                        "TABLEFLOW_INVESTIGATION_FACT_REQUESTS": "/facts-rq",
                        "TABLEFLOW_INVESTIGATION_FACT_RESPONSES": "/facts-rs",
                        "DF_PROCESSING_UNCAUGHT_EVENT_PATH": "/event/uncaught.json",
                        # The runtime mount contains the generated script and
                        # helper; the second read-only mount supplies the
                        # existing uncaught-exception hook without exposing
                        # the host source tree.
                        "PYTHONPATH": "/runtime:/sdk-sandbox",
                        "PYTHONHASHSEED": "0",
                        "PYTHONIOENCODING": "utf-8",
                        "PYTHONUTF8": "1",
                        "PYTHONDONTWRITEBYTECODE": "1",
                        "TEMP": "/tmp",
                        "TMP": "/tmp",
                    }
                )
                container_inputs_env = {
                    "TABLEFLOW_INVESTIGATION_INPUTS": env["TABLEFLOW_INVESTIGATION_INPUTS"],
                    "TABLEFLOW_INVESTIGATION_SCRATCH": env["TABLEFLOW_INVESTIGATION_SCRATCH"],
                    "TABLEFLOW_INVESTIGATION_FACT_REQUESTS": env["TABLEFLOW_INVESTIGATION_FACT_REQUESTS"],
                    "TABLEFLOW_INVESTIGATION_FACT_RESPONSES": env["TABLEFLOW_INVESTIGATION_FACT_RESPONSES"],
                    "TABLEFLOW_INVESTIGATION_FACT_TIMEOUT": env.get(
                        "TABLEFLOW_INVESTIGATION_FACT_TIMEOUT", "15"
                    ),
                    "DF_PROCESSING_UNCAUGHT_EVENT_PATH": env[
                        "DF_PROCESSING_UNCAUGHT_EVENT_PATH"
                    ],
                    "PYTHONPATH": env["PYTHONPATH"],
                    "PYTHONHASHSEED": env["PYTHONHASHSEED"],
                    "PYTHONIOENCODING": env["PYTHONIOENCODING"],
                    "PYTHONUTF8": env["PYTHONUTF8"],
                    "PYTHONDONTWRITEBYTECODE": env["PYTHONDONTWRITEBYTECODE"],
                    "TEMP": env["TEMP"],
                    "TMP": env["TMP"],
                }
                mounts = [
                    f"{self.workspace_root}:/inputs:ro",
                    f"{scratch}:/scratch:rw",
                    f"{requests}:/facts-rq:rw",
                    f"{responses}:/facts-rs:ro",
                    f"{runtime_dir}:/runtime:ro",
                    f"{Path(__file__).resolve().parents[1] / 'sandbox'}:/sdk-sandbox:ro",
                    f"{uncaught_root}:/event:rw",
                ]
                for parent in candidate_parents:
                    mounts.append(f"{parent}:/candidate:ro")
                argv = [
                    backend.executable,
                    "run",
                    "--pull=never",
                    "--name",
                    container_name,
                    "--cidfile",
                    str(cidfile),
                    "--network=none",
                    "--read-only",
                    "--tmpfs",
                    "/tmp:rw,noexec,nosuid,size=64m",
                    "--workdir",
                    "/scratch",
                ]
                resource_options, container_resource_limits = self._container_limits()
                argv.extend(resource_options)
                for key, value in container_inputs_env.items():
                    argv.extend(["--env", f"{key}={value}"])
                for mount in mounts:
                    argv.extend(["-v", mount])
                argv.extend(
                    [
                        image,
                        "bash",
                        "--noprofile",
                        "--norc",
                        "/runtime/b.sh",
                    ]
                )
                cwd = run_dir
            stop = threading.Event()
            service = threading.Thread(
                target=self._serve_requests,
                args=(requests, responses, input_map, stop),
                name="tableflow-investigation-facts",
                daemon=True,
            )
            service.start()
            try:
                result = _run_command(
                    argv,
                    cwd=cwd,
                    env=env,
                    timeout_sec=timeout,
                    total_timeout_sec=timeout,
                    execution_dir=capture,
                )
            finally:
                facts_service_stopped = self._finish_fact_service(stop, service)
                if backend.kind in {"docker", "podman"}:
                    container_cleanup = self._container_cleanup(
                        backend,
                        container_name,
                        cidfile,
                    )
                    if not bool(container_cleanup.get("complete")):
                        # A daemon-owned container may outlive the client
                        # process. Do not let a subsequent investigation reuse
                        # shared scratch until the lifecycle owner has proved
                        # removal.
                        self._session_unusable = True
            stdout, out_truncated, out_bytes = _read_capture(capture / "stdout.log")
            stderr, err_truncated, err_bytes = _read_capture(capture / "stderr.log")
            if not stdout:
                stdout, fallback_truncated, fallback_bytes = _bound_text(result.stdout)
                out_truncated = out_truncated or fallback_truncated
                out_bytes = out_bytes or fallback_bytes
            if not stderr:
                stderr, fallback_truncated, fallback_bytes = _bound_text(result.stderr)
                err_truncated = err_truncated or fallback_truncated
                err_bytes = err_bytes or fallback_bytes
            uncaught_event = _read_uncaught_event(uncaught_path)
            self._decorate_execution_result(
                result,
                mode="bash",
                stderr=stderr,
                uncaught_event=uncaught_event,
            )
            return self._receipt(
                mode="bash",
                execution_id=run_dir.name,
                result=result,
                stdout=stdout,
                stderr=stderr,
                stdout_truncated=out_truncated,
                stderr_truncated=err_truncated,
                stdout_bytes=out_bytes,
                stderr_bytes=err_bytes,
                input_map=input_map,
                candidate_id=candidate_id,
                artifact_name=artifact_name,
                scratch=scratch,
                capture=capture,
                backend=backend,
                facts_service_stopped=facts_service_stopped,
                container_cleanup=container_cleanup,
                container_resource_limits=container_resource_limits,
            )
        except Exception as exc:
            return self._error(
                f"Bash investigation setup failed: {type(exc).__name__}: {exc}",
                code="investigation_setup_failed",
            )

    def _receipt(
        self,
        *,
        mode: str,
        execution_id: str,
        result: Any,
        stdout: str,
        stderr: str,
        stdout_truncated: bool,
        stderr_truncated: bool,
        stdout_bytes: int,
        stderr_bytes: int,
        input_map: dict[str, Path],
        candidate_id: str,
        artifact_name: str,
        scratch: Path,
        capture: Path | None = None,
        backend: BashBackend | None = None,
        facts_service_stopped: bool | None = None,
        container_cleanup: dict[str, Any] | None = None,
        container_resource_limits: dict[str, Any] | None = None,
        output_map: dict[str, Path] | None = None,
    ) -> dict[str, Any]:
        event = getattr(result, "execution_event", {})
        event = dict(event) if isinstance(event, dict) else {}
        redact_paths = tuple([self.workspace_root, self.private_root, scratch,
                              *input_map.values(), *(output_map or {}).values()])
        public_files = []
        try:
            public_files = sorted(
                path.name
                for path in scratch.rglob("*")
                if path.is_file() and _safe_child(path, scratch)
            )[:100]
        except OSError:
            public_files = []
        status = "completed" if int(getattr(result, "returncode", 1) or 0) == 0 else "failed"
        if event.get("state") == "interrupted":
            status = "timed_out"
        receipt: dict[str, Any] = {
            "schema_version": INVESTIGATION_SCHEMA_VERSION,
            "execution_id": execution_id,
            "mode": mode,
            "status": status,
            "exit_code": int(getattr(result, "returncode", 1) or 0),
            "elapsed_seconds": float((event or {}).get("elapsed_seconds") or 0.0),
            "source_version": self.source_version,
            "scratch_session_id": self._session_id,
            "investigation_budget": {
                "max_calls": self.max_calls,
                "calls_used": self.calls,
                "calls_remaining": max(0, self.max_calls - self.calls),
            },
            "candidate_id": candidate_id or None,
            "artifact_name": artifact_name or None,
            "input_files": sorted(input_map),
            "stdout": _redact(stdout, redact_paths),
            "stderr": _redact(stderr, redact_paths),
            "stdout_truncated": bool(stdout_truncated),
            "stderr_truncated": bool(stderr_truncated),
            "stdout_bytes": int(stdout_bytes),
            "stderr_bytes": int(stderr_bytes),
            "scratch_files": public_files,
            "candidate_created": False,
            "excel_started": False,
            "candidate_slot_consumed": False,
            "output_budget_bytes": _capture_limit(),
            "execution_event": {
                key: value
                for key, value in event.items()
                if key not in {"cause_evidence"}
            },
        }
        if status != "completed":
            cause = event.get("cause_evidence")
            cause = cause if isinstance(cause, dict) else {}
            receipt["failure"] = {
                "origin": event.get("origin") or "unknown",
                "model_actionable": event.get("model_actionable"),
                "code": event.get("code") or "process_exit",
                "termination_kind": event.get("termination_kind") or "error",
                "stderr_classification": cause.get("stderr_classification") or "text_or_unknown",
            }
        if output_map:
            receipt["output_files"] = sorted(output_map)
            receipt["outputs_read_only"] = True
            receipt["inputs_binding"] = "original_public_inputs"
        if backend is not None:
            receipt["backend"] = backend.kind
            if backend.warning:
                    receipt["backend_warning"] = backend.warning
        if facts_service_stopped is not None:
            receipt["facts_service_stopped"] = bool(facts_service_stopped)
            if not facts_service_stopped:
                receipt["facts_service_warning"] = "facts worker did not stop before the lifecycle deadline"
        if container_cleanup is not None:
            receipt["container_cleanup"] = dict(container_cleanup)
        if container_resource_limits is not None:
            receipt["container_resource_limits"] = dict(container_resource_limits)
        if stdout_truncated or stderr_truncated:
            receipt["output_continuation"] = {
                "available": False,
                "execution_id": execution_id,
                "note": "the tool response contains a bounded head/tail; the complete capture remains private",
            }
            if self.observation_transport is not None and capture is not None:
                try:
                    full_stdout, full_out_truncated, full_out_bytes = _read_capture(
                        capture / "stdout.log",
                        limit=_MAX_PERSIST_OUTPUT_BYTES,
                    )
                    full_stderr, full_err_truncated, full_err_bytes = _read_capture(
                        capture / "stderr.log",
                        limit=_MAX_PERSIST_OUTPUT_BYTES,
                    )
                    continuation = self.observation_transport.publish(
                        {
                            "schema_version": INVESTIGATION_SCHEMA_VERSION,
                            "kind": "investigation_output",
                            "execution_id": execution_id,
                            "source_version": self.source_version,
                            "stdout": _redact(full_stdout, redact_paths),
                            "stderr": _redact(full_stderr, redact_paths),
                            "stdout_bytes": full_out_bytes,
                            "stderr_bytes": full_err_bytes,
                            "stdout_complete": not full_out_truncated,
                            "stderr_complete": not full_err_truncated,
                        }
                    )
                    receipt["output_continuation"].update(
                        {
                            "available": True,
                            "observation_id": continuation.get("observation_id"),
                            "first_page": {
                                "pointer": "",
                                "offset": 0,
                            },
                        }
                    )
                    if full_out_truncated or full_err_truncated:
                        receipt["output_continuation"]["note"] += (
                            "; the persisted stream also exceeded the continuation safety cap"
                        )
                except Exception as exc:
                    # A delivery sidecar cannot turn a completed investigation
                    # into a failed program; leave the private-capture note and
                    # record only a bounded diagnostic.
                    receipt["output_continuation"]["persistence_warning"] = (
                        f"continuation_publish_failed:{type(exc).__name__}"
                    )
        return {"ok": status == "completed", "receipt": receipt}

    def _error(
        self,
        message: str,
        *,
        code: str,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "receipt": {
                "schema_version": INVESTIGATION_SCHEMA_VERSION,
                "status": "error",
                "error": {
                    "code": code,
                    "message": str(message),
                    "details": dict(details or {}),
                },
                "investigation_budget": {
                    "max_calls": self.max_calls,
                    "calls_used": self.calls,
                    "calls_remaining": max(0, self.max_calls - self.calls),
                },
                "scratch_session_id": self._session_id,
                "candidate_created": False,
                "excel_started": False,
                "candidate_slot_consumed": False,
            },
        }


__all__ = ["BashBackend", "InvestigationSession", "INVESTIGATION_SCHEMA_VERSION"]
