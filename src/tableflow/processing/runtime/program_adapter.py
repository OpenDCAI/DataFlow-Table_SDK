"""Adapt ordinary model Python into the existing replayable CLI boundary.

The core surface deliberately does not ask the model to write ``argparse``
plumbing.  This module adds that plumbing outside the model source and exposes
only the public task context.  It does not inspect business semantics, rewrite
ASTs, or turn a partial program into an implicit patch.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


_TASK_HELPER = r'''"""Runtime context for one DataFlow-Table ordinary Python program."""
from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path


class ReadOnlyInputs(Mapping):
    """Exact public filename -> read-only ``Path`` mapping.

    A mapping is intentional here: the model gets normal ``keys``/``values``/
    ``items``/``get`` behavior, while integer indexing and mutation are not
    silently accepted as alternate filename protocols.  The investigation
    process uses the same public contract via ``MappingProxyType``.
    """

    def __init__(self, values=()):
        self._values = dict(values)

    def __getitem__(self, key):
        if not isinstance(key, str):
            raise TypeError("tableflow_task.inputs keys are exact filenames (strings)")
        try:
            return self._values[key]
        except KeyError as exc:
            available = _bounded_names(self._values)
            raise KeyError(
                f"unknown input filename {key!r}; available public names: {available}; "
                "use inputs['<exact listed filename>']"
            ) from exc

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __repr__(self):  # pragma: no cover - diagnostic only
        return f"ReadOnlyInputs({self._values!r})"


def _bounded_names(values, limit=12):
    names = sorted((str(name) for name in values), key=str.casefold)
    shown = names[:max(1, int(limit))]
    suffix = f", ... (+{len(names) - len(shown)} more)" if len(names) > len(shown) else ""
    return ", ".join(repr(name) for name in shown) + suffix


inputs = ReadOnlyInputs()
scratch = Path()
outputs = Path()


class _UnavailableFacts:
    def range(self, *args, **kwargs):
        raise RuntimeError(
            "tableflow_task.facts is available in inspect mode only; "
            "use inspect_table or run_python(mode='inspect') before editing"
        )


facts = _UnavailableFacts()


def configure(input_dir, output_dir, scratch_dir):
    global inputs, scratch, outputs
    root = Path(input_dir).resolve()
    output = Path(output_dir).resolve()
    scratch = Path(scratch_dir).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    # The legacy executor may retry the SAME script with one confirmed input
    # file instead of a directory. Keep task-helper semantics identical while
    # argv carries that proven file; never guess among multiple workbooks.
    paths = [root] if root.is_file() else sorted(root.iterdir(), key=lambda p: p.name.casefold())
    files = {path.name: path for path in paths if path.is_file()}
    inputs = ReadOnlyInputs(files)
    outputs = output


__all__ = ["inputs", "scratch", "outputs", "facts", "configure"]
'''


@dataclass(frozen=True)
class AdaptedProgram:
    source: str
    wrapper: str
    helper: str


def adapt_program(source: str) -> AdaptedProgram:
    """Return a complete CLI wrapper without modifying model source text."""

    text = str(source or "")
    if not text.strip():
        raise ValueError("code must be a non-empty Python program")
    # Keep the model program as a real source file.  The wrapper must not hide
    # the program inside a string: static checks, tracebacks, and line numbers
    # must all point at the source the model actually wrote.
    cli_flags: set[str] = set()
    try:
        tree = ast.parse(text, filename="<model_program>", mode="exec")
        # Compatibility is internal to execution, not a second model protocol.
        # Pass runner arguments only to code explicitly declaring BOTH legacy
        # flags. Ordinary snippets retain clean argv; never infer from comments.
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "add_argument"):
                cli_flags.update(arg.value for arg in node.args
                                 if isinstance(arg, ast.Constant) and isinstance(arg.value, str))
        native = any(
            (isinstance(node, ast.ImportFrom) and node.module == "tableflow_workbook")
            or (
                isinstance(node, ast.Import)
                and any(alias.name == "tableflow_workbook" for alias in node.names)
            )
            for node in ast.walk(tree)
        )
    except SyntaxError:
        # The existing candidate boundary will return the model's syntax error;
        # do not hide it by trying to classify or rewrite the source here.
        native = False
    legacy_cli = {"--input", "--output_path_dir"}.issubset(cli_flags)
    native_marker = "from tableflow_workbook import open_workbook as _core_native_marker\n" if native else ""
    helper_encoded = json.dumps(_TASK_HELPER, ensure_ascii=False)
    wrapper = f'''from __future__ import annotations

import argparse
import sys
import types
from pathlib import Path

{native_marker}
# TABLEFLOW_CORE_PROGRAM_ADAPTER: the ordinary model source is stored beside
# this wrapper as model_program.py; this file contains only runtime plumbing.

_TASK_HELPER_SOURCE = {helper_encoded}


def main() -> None:
    parser = argparse.ArgumentParser(prog="tableflow-core-program")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output_path_dir", required=True)
    args = parser.parse_args()
    script_dir = Path(__file__).resolve().parent
    task_module = types.ModuleType("tableflow_task")
    exec(compile(_TASK_HELPER_SOURCE, str(script_dir / "tableflow_task.py"), "exec"), task_module.__dict__, task_module.__dict__)
    sys.modules["tableflow_task"] = task_module
    from tableflow_task import configure
    configure(args.input, args.output_path_dir, script_dir / ".t" / "scratch")
    # Ordinary model code is not an argparse child.  It sees a clean argv and
    # still receives a truthful __file__ for local helper imports.
    sys.argv = [str(script_dir / "model_program.py")]
    if {legacy_cli!r}:
        sys.argv += ["--input", args.input, "--output_path_dir", args.output_path_dir]
    # Compile the real model file explicitly.  ``dont_inherit=True`` prevents
    # the wrapper's future flags from changing the model program's semantics;
    # the filename in the code object points at model_program.py, so traceback
    # lines and syntax diagnostics identify the source the model wrote.
    model_path = script_dir / "model_program.py"
    model_source = model_path.read_text(encoding="utf-8")
    model_code = compile(model_source, str(model_path), "exec", dont_inherit=True)
    model_globals = {{
        "__name__": "__main__",
        "__file__": str(model_path),
        "__package__": None,
        "__cached__": None,
        "__loader__": None,
        "__spec__": None,
    }}
    exec(model_code, model_globals, model_globals)


if __name__ == "__main__":
    main()
'''
    return AdaptedProgram(source=text, wrapper=wrapper, helper=_TASK_HELPER)


def write_adapter_files(directory: str | Path, source: str) -> tuple[Path, Path]:
    """Write wrapper/helper files into a private execution directory."""

    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    adapted = adapt_program(source)
    wrapper = root / "program.py"
    helper = root / "tableflow_task.py"
    model_program = root / "model_program.py"
    wrapper.write_text(adapted.wrapper, encoding="utf-8")
    helper.write_text(adapted.helper, encoding="utf-8")
    model_program.write_text(adapted.source, encoding="utf-8")
    return wrapper, helper
