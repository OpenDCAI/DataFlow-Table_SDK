from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from tableflows.executors.pandas_provenance import sitecustomize_source as pandas_provenance_source


_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_VENV_PYTHON = _REPO_ROOT / ".venvs" / "dataflow-agent-py312" / "Scripts" / "python.exe"


@dataclass
class StableExecutionResult:
    command: list[str]
    python_executable: str
    cwd: str
    returncode: int | None
    stdout: str
    stderr: str
    elapsed_sec: float
    timed_out: bool
    support_dir: str
    sitecustomize_path: str
    runtime_provenance_path: str
    sandbox_report_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve_stable_python() -> Path:
    """Resolve the interpreter used for generated table-processing scripts."""

    for env_name in ("DF_AGENT_SANDBOX_PYTHON", "DF_STABLE_PYTHON", "DF_PROCESSING_SANDBOX_PYTHON"):
        value = os.getenv(env_name, "").strip()
        if value and Path(value).is_file():
            return Path(value)
    if _DEFAULT_VENV_PYTHON.is_file():
        return _DEFAULT_VENV_PYTHON
    return Path(sys.executable)


def _compatibility_sitecustomize_source() -> str:
    return r'''
from __future__ import annotations

import atexit
import json
import os
import warnings
from pathlib import Path

SANDBOX_COMPAT_EVENTS = []


def _record_compat(event_type, **payload):
    SANDBOX_COMPAT_EVENTS.append({"event_type": event_type, **payload})


def _dump_compat_report():
    report_path = os.environ.get("DF_STABLE_SANDBOX_REPORT_PATH")
    if not report_path:
        return
    payload = {
        "schema_version": "dataflow.stable_python_sandbox.v1",
        "compatibility_shims_loaded": True,
        "events": SANDBOX_COMPAT_EVENTS,
    }
    try:
        Path(report_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


atexit.register(_dump_compat_report)
warnings.filterwarnings("ignore")

try:
    import pandas as _pd

    _compat_orig_to_datetime = _pd.to_datetime
    _compat_orig_read_csv = _pd.read_csv

    def _nat_count(value):
        try:
            return int(_pd.isna(value).sum())
        except Exception:
            try:
                return int(_pd.isna(value))
            except Exception:
                return 0

    def _to_datetime_compat(arg, *args, **kwargs):
        removed = {}
        for key in ("infer_datetime_format",):
            if key in kwargs:
                removed[key] = kwargs.pop(key)
        if removed:
            _record_compat("to_datetime_removed_legacy_kwargs", removed=removed)

        used_mixed = False
        try:
            result = _compat_orig_to_datetime(arg, *args, **kwargs)
        except Exception as first_error:
            if "format" not in kwargs:
                try:
                    mixed_kwargs = dict(kwargs)
                    mixed_kwargs["format"] = "mixed"
                    result = _compat_orig_to_datetime(arg, *args, **mixed_kwargs)
                    used_mixed = True
                    _record_compat("to_datetime_mixed_retry_after_exception", error=repr(first_error))
                except Exception:
                    raise first_error
            else:
                raise

        if "format" not in kwargs:
            try:
                mixed_kwargs = dict(kwargs)
                mixed_kwargs["format"] = "mixed"
                mixed = _compat_orig_to_datetime(arg, *args, **mixed_kwargs)
                if _nat_count(mixed) < _nat_count(result):
                    result = mixed
                    used_mixed = True
                    _record_compat("to_datetime_mixed_reduced_nat")
            except Exception:
                pass
        if used_mixed:
            _record_compat("to_datetime_used_mixed_format")
        return result

    def _read_csv_compat(*args, **kwargs):
        removed = {}
        for key in ("error_bad_lines", "warn_bad_lines", "squeeze"):
            if key in kwargs:
                removed[key] = kwargs.pop(key)
        if removed:
            _record_compat("read_csv_removed_legacy_kwargs", removed=removed)
        return _compat_orig_read_csv(*args, **kwargs)

    _pd.to_datetime = _to_datetime_compat
    _pd.read_csv = _read_csv_compat

    if not hasattr(_pd.DataFrame, "append"):
        def _df_append(self, other, ignore_index=False, verify_integrity=False, sort=False):
            _record_compat("dataframe_append_shim")
            return _pd.concat([self, other], ignore_index=ignore_index, verify_integrity=verify_integrity, sort=sort)
        _pd.DataFrame.append = _df_append

    if not hasattr(_pd.Series, "iteritems"):
        _pd.Series.iteritems = _pd.Series.items
        _record_compat("series_iteritems_shim")

    if not hasattr(_pd.DataFrame, "iteritems"):
        _pd.DataFrame.iteritems = _pd.DataFrame.items
        _record_compat("dataframe_iteritems_shim")

    try:
        from pandas.io.excel._base import ExcelWriter as _ExcelWriter
        if not hasattr(_ExcelWriter, "save"):
            def _writer_save(self):
                _record_compat("excel_writer_save_shim")
                return self.close()
            _ExcelWriter.save = _writer_save
    except Exception as _excel_error:
        _record_compat("excel_writer_patch_failed", error=repr(_excel_error))

    _record_compat("pandas_compat_loaded", pandas_version=getattr(_pd, "__version__", "unknown"))
except Exception as _compat_error:
    _record_compat("pandas_compat_failed", error=repr(_compat_error))
'''


def combined_sitecustomize_source() -> str:
    provenance = pandas_provenance_source()
    provenance = provenance.replace("from __future__ import annotations\n\n", "", 1)
    return _compatibility_sitecustomize_source().rstrip() + "\n\n" + provenance


def install_stable_sitecustomize(support_dir: Path) -> Path:
    support_dir.mkdir(parents=True, exist_ok=True)
    path = support_dir / "sitecustomize.py"
    path.write_text(combined_sitecustomize_source(), encoding="utf-8", newline="\n")
    return path


def _extend_command(cmd: list[str], args: Iterable[str] | None, kwargs: dict[str, Any]) -> None:
    if args:
        cmd.extend(str(arg) for arg in args)
        return
    for key, value in kwargs.items():
        arg_name = key if key.startswith("-") else f"--{key}"
        if isinstance(value, (list, tuple)):
            cmd.extend([arg_name, *map(str, value)])
        else:
            cmd.extend([arg_name, str(value)])


def run_stable_python_script(
    py_path: str | Path,
    *,
    args: Iterable[str] | None = None,
    timeout: int = 600,
    cwd: str | Path | None = None,
    env_extra: dict[str, str] | None = None,
    **kwargs: Any,
) -> StableExecutionResult:
    """Run an agent-generated script in a pinned, compatibility-patched Python sandbox."""

    started = time.time()
    script_path = Path(py_path).resolve()
    if not script_path.is_file():
        raise FileNotFoundError(f"Script not found: {script_path}")
    if script_path.suffix.lower() != ".py":
        raise ValueError("Only .py files are allowed")

    preferred_cwd = Path(cwd).resolve() if cwd else script_path.parent
    run_cwd = _safe_process_cwd(preferred_cwd)
    support_dir = script_path.parent / "_stable_python_sandbox"
    sitecustomize_path = install_stable_sitecustomize(support_dir)
    runtime_provenance_path = script_path.parent / "output.runtime_provenance.json"
    sandbox_report_path = script_path.parent / "stable_sandbox_report.json"

    python_executable = resolve_stable_python()
    cmd = [str(python_executable), str(script_path)]
    _extend_command(cmd, args, kwargs)

    env = os.environ.copy()
    env.update(
        {
            "PYTHONNOUSERSITE": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONWARNINGS": "ignore",
            "DF_RUNTIME_PROVENANCE_PATH": str(runtime_provenance_path),
            "DF_STABLE_SANDBOX_REPORT_PATH": str(sandbox_report_path),
            "OMP_NUM_THREADS": env.get("OMP_NUM_THREADS", "1"),
            "MKL_NUM_THREADS": env.get("MKL_NUM_THREADS", "1"),
        }
    )
    pythonpath_parts = [str(support_dir), str(_REPO_ROOT)]
    if env.get("PYTHONPATH"):
        pythonpath_parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)
    if env_extra:
        env.update(env_extra)

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(run_cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return StableExecutionResult(
            command=cmd,
            python_executable=str(python_executable),
            cwd=str(run_cwd),
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            elapsed_sec=time.time() - started,
            timed_out=False,
            support_dir=str(support_dir),
            sitecustomize_path=str(sitecustomize_path),
            runtime_provenance_path=str(runtime_provenance_path),
            sandbox_report_path=str(sandbox_report_path),
        )
    except subprocess.TimeoutExpired as exc:
        return StableExecutionResult(
            command=cmd,
            python_executable=str(python_executable),
            cwd=str(run_cwd),
            returncode=None,
            stdout=exc.stdout or "",
            stderr=exc.stderr or "",
            elapsed_sec=time.time() - started,
            timed_out=True,
            support_dir=str(support_dir),
            sitecustomize_path=str(sitecustomize_path),
            runtime_provenance_path=str(runtime_provenance_path),
            sandbox_report_path=str(sandbox_report_path),
        )


def write_stable_execution_result(path: str | Path, result: StableExecutionResult) -> None:
    Path(path).write_text(json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")


def _safe_process_cwd(path: Path) -> Path:
    if not path.is_dir():
        return _REPO_ROOT
    if os.name == "nt" and len(str(path)) >= 240:
        return _REPO_ROOT
    return path
