"""Process-local policy and uncaught-exception evidence for generated scripts.

The sandbox policy is a defense-in-depth boundary, not a replacement for an
OS container.  The parent runner supplies exact read/write roots through a
secret-free environment.  Normal TableFlow processes are unaffected because
enforcement is inactive unless ``DF_PROCESSING_SANDBOX_ACTIVE=1``.

The runner also supplies ``DF_PROCESSING_UNCAUGHT_EVENT_PATH`` for one
physical invocation.  The hook below records only an actually uncaught
exception.  It is deliberately independent from the sandbox policy: failure
to record evidence must never change the generated program's behavior.
"""

from __future__ import annotations

import builtins
import io
import json
import os
from pathlib import Path
import sys
import traceback
from typing import Any, Iterable

# Install after the policy below, so an optional optimization cannot prevent
# the sandbox guards from being installed. See the guarded activation at EOF.


def _roots(name: str) -> tuple[Path, ...]:
    try:
        values = json.loads(os.environ.get(name, "[]"))
    except Exception:
        values = []
    if not isinstance(values, list):
        return ()
    roots: list[Path] = []
    for value in values:
        try:
            roots.append(Path(str(value)).resolve())
        except Exception:
            continue
    return tuple(dict.fromkeys(roots))


def _resolved(value: Any) -> Path | None:
    if isinstance(value, int):
        return None
    try:
        return Path(os.fsdecode(os.fspath(value))).resolve()
    except Exception:
        return None


def _inside(path: Path, roots: Iterable[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


if os.environ.get("DF_PROCESSING_SANDBOX_ACTIVE") == "1":
    _READ_ROOTS = _roots("DF_PROCESSING_SANDBOX_READ_ROOTS")
    _WRITE_ROOTS = _roots("DF_PROCESSING_SANDBOX_WRITE_ROOTS")

    def _authorize(value: Any, *, write: bool) -> None:
        path = _resolved(value)
        if path is None:
            return
        roots = _WRITE_ROOTS if write else _READ_ROOTS
        if not _inside(path, roots):
            operation = "write" if write else "read"
            raise PermissionError(f"Processing sandbox denied {operation}: {path}")

    _original_open = builtins.open
    _original_io_open = io.open
    _original_os_open = os.open

    def _guarded_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        write = any(flag in str(mode) for flag in ("w", "a", "x", "+"))
        _authorize(file, write=write)
        return _original_open(file, mode, *args, **kwargs)

    def _guarded_io_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        write = any(flag in str(mode) for flag in ("w", "a", "x", "+"))
        _authorize(file, write=write)
        return _original_io_open(file, mode, *args, **kwargs)

    def _guarded_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        _authorize(path, write=bool(flags & write_flags))
        return _original_os_open(path, flags, *args, **kwargs)

    builtins.open = _guarded_open
    io.open = _guarded_io_open
    os.open = _guarded_os_open

    def _guard_unary(original: Any, *, write: bool) -> Any:
        def guarded(path: Any, *args: Any, **kwargs: Any) -> Any:
            _authorize(path, write=write)
            return original(path, *args, **kwargs)

        return guarded

    def _guard_binary(original: Any) -> Any:
        def guarded(source: Any, target: Any, *args: Any, **kwargs: Any) -> Any:
            _authorize(source, write=True)
            _authorize(target, write=True)
            return original(source, target, *args, **kwargs)

        return guarded

    for _name in ("remove", "unlink", "rmdir", "mkdir", "makedirs", "removedirs"):
        if hasattr(os, _name):
            setattr(os, _name, _guard_unary(getattr(os, _name), write=True))
    for _name in ("rename", "replace"):
        if hasattr(os, _name):
            setattr(os, _name, _guard_binary(getattr(os, _name)))
    for _name in ("listdir", "scandir"):
        if hasattr(os, _name):
            setattr(os, _name, _guard_unary(getattr(os, _name), write=False))
    os.chdir = _guard_unary(os.chdir, write=False)

    import socket

    _OriginalSocket = socket.socket

    class _NetworkDeniedSocket(_OriginalSocket):
        def connect(self, *_args: Any, **_kwargs: Any) -> Any:
            raise PermissionError("Processing sandbox denied network access")

        def connect_ex(self, *_args: Any, **_kwargs: Any) -> int:
            raise PermissionError("Processing sandbox denied network access")

        def bind(self, *_args: Any, **_kwargs: Any) -> Any:
            raise PermissionError("Processing sandbox denied network access")

        def listen(self, *_args: Any, **_kwargs: Any) -> Any:
            raise PermissionError("Processing sandbox denied network access")

    socket.socket = _NetworkDeniedSocket

    def _network_denied(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("Processing sandbox denied network access")

    socket.create_connection = _network_denied

    import subprocess

    def _subprocess_denied(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("Processing sandbox denied child processes")

    subprocess.Popen = _subprocess_denied
    subprocess.run = _subprocess_denied
    subprocess.call = _subprocess_denied
    subprocess.check_call = _subprocess_denied
    subprocess.check_output = _subprocess_denied
    os.system = _subprocess_denied


_UNCAUGHT_PATH = os.environ.get("DF_PROCESSING_UNCAUGHT_EVENT_PATH", "").strip()


def _record_uncaught(
    exception_type: type[BaseException],
    exception: BaseException,
    exception_traceback: Any,
) -> None:
    if not _UNCAUGHT_PATH:
        return
    try:
        trace = "".join(
            traceback.format_exception(
                exception_type,
                exception,
                exception_traceback,
            )
        )
        path = Path(_UNCAUGHT_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": "tableflow.processing.uncaught-event.v1",
            "exception_type": exception_type.__name__,
            "traceback": trace[-20_000:],
            "pid": os.getpid(),
            # str(exception) excludes __notes__ and prior chained exceptions.
            # A rollback/close note must not replace the exception that exited.
            "primary_exception_message": str(exception)[-8000:],
        }
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
        temporary.replace(path)
    except Exception:
        # Recording evidence must never change the generated program's own
        # exception behavior. The normal stderr traceback remains available.
        pass


if _UNCAUGHT_PATH:
    _previous_excepthook = sys.excepthook

    def _excepthook(exception_type: Any, exception: BaseException, exception_traceback: Any) -> None:
        _record_uncaught(exception_type, exception, exception_traceback)
        _previous_excepthook(exception_type, exception, exception_traceback)

    sys.excepthook = _excepthook


if os.environ.get('DF_PROCESSING_SANDBOX_ACTIVE') == '1' and os.environ.get('TABLEFLOW_READ_ACCELERATION','1') != '0':
    # Ordinary non-spreadsheet scripts pay no openpyxl import/startup cost.
    import importlib.machinery as _machinery

    class _ReadonlyFinder:
        def find_spec(self, fullname, path=None, target=None):
            if fullname != 'openpyxl':return None
            spec = _machinery.PathFinder.find_spec(fullname,path,target)
            if spec is None or spec.loader is None:return spec
            original = spec.loader
            finder = self
            class Loader:
                def create_module(self, spec):return original.create_module(spec)
                def exec_module(self, module):
                    original.exec_module(module)
                    if finder in sys.meta_path:sys.meta_path.remove(finder)
                    try:
                        from readonly_acceleration import install
                        install()
                    except Exception as exc:
                        # Policy is already installed. Leave original readers
                        # intact and preserve an observable diagnostic.
                        print('Readonly acceleration unavailable: '+str(exc),file=sys.stderr)
            spec.loader=Loader()
            return spec
    sys.meta_path.insert(0,_ReadonlyFinder())
