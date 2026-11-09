"""Adapt ordinary model Python into the existing replayable CLI boundary.

The core surface deliberately does not ask the model to write ``argparse``
plumbing.  This module adds that plumbing outside the model source and exposes
only the public task context.  It does not inspect business semantics, rewrite
ASTs, or turn a partial program into an implicit patch.
"""

from __future__ import annotations

import ast
import hashlib
import json
import shutil
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


def scratch_manifest(directory: str | Path) -> dict:
    """Inventory ordinary task files without following links or truncating.

    This is private execution provenance, never a model-maintained checklist.
    Resource excess is explicit, not an incomplete snapshot presented as whole.
    """
    root = Path(directory)
    if any(p.is_symlink() or getattr(p, 'is_junction', lambda: False)()
           for p in (root, *root.parents)) or not root.is_dir():
        raise ValueError('scratch root must be an ordinary owned directory')
    files, directories, names, total = [], [], set(), 0
    pending = list(root.iterdir())
    while pending:
        path = pending.pop()
        name = path.relative_to(root).as_posix()
        if (path.is_symlink() or getattr(path, 'is_junction', lambda: False)()
                or any(c in name for c in ('\\', ':', '\x00'))
                or any(ord(c) < 32 for c in name) or name.casefold() in names):
            raise ValueError('scratch contains a link or ambiguous filename')
        names.add(name.casefold())
        info = path.stat()
        if stat.S_ISDIR(info.st_mode):
            directories.append(name)
            # Check each directory before traversing it; rglob can follow a
            # Windows junction before yielding enough evidence to reject it.
            pending.extend(path.iterdir())
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            total += info.st_size
            if len(files) >= 4096 or total > 256 * 1024 * 1024:
                raise ValueError('scratch snapshot exceeds 4096 files or 256 MiB; no files were omitted')
            with path.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            files.append({'name': name, 'size': info.st_size, 'sha256': digest})
        else:
            raise ValueError('scratch contains a special file or hard link')
        if len(directories) > 8192:
            raise ValueError('scratch snapshot exceeds 8192 directories; no directories were omitted')
    return {'files': sorted(files, key=lambda x: x['name']), 'directories': sorted(directories)}


def copy_scratch_snapshot(source: str | Path, destination: str | Path, *, expected: Mapping | None = None) -> dict:
    """Copy into a NEW owned directory, then verify every name and byte ticket."""
    source, destination = Path(source), Path(destination)
    if destination.resolve().is_relative_to(source.resolve()):
        raise ValueError('scratch destination must not be inside its source')
    ticket = scratch_manifest(source)
    if expected is not None and ticket != expected:
        raise ValueError('scratch snapshot identity changed')
    if any(p.is_symlink() or getattr(p, 'is_junction', lambda: False)()
           for p in (destination, *destination.parents)):
        raise ValueError('scratch destination must not be a link')
    destination.mkdir(parents=True, exist_ok=False)
    for name in ticket['directories']:
        (destination / name).mkdir(parents=True, exist_ok=True)
    for item in ticket['files']:
        shutil.copyfile(source / item['name'], destination / item['name'])
    if scratch_manifest(destination) != ticket:
        raise ValueError('scratch snapshot changed during copy')
    return ticket


# One source is installed in both ordinary execution and read-only investigation.
# These functions operate only on a model-supplied openpyxl Worksheet; they do
# not open/save files, choose cells, start Excel, or infer a business formula.
PYTHON_WORKBOOK_ACTIONS = r'''
def _action_rectangle(ws, address):
    from openpyxl.worksheet.worksheet import Worksheet
    from openpyxl.utils.cell import range_boundaries
    if not isinstance(ws, Worksheet):
        raise TypeError("expected an editable openpyxl Worksheet")
    if not isinstance(address, str) or not address or "!" in address:
        raise ValueError("address must be a finite A1 rectangle on the supplied worksheet")
    try:
        bounds = range_boundaries(address)
    except (TypeError, ValueError) as exc:
        raise ValueError("address must be a finite A1 rectangle") from exc
    left, top, right, bottom = bounds
    if (any(x is None for x in bounds) or not 1 <= left <= right <= 16384
            or not 1 <= top <= bottom <= 1048576):
        raise ValueError("address must be an ordered finite Excel A1 rectangle")
    if (right-left+1)*(bottom-top+1) > 100000:
        raise ValueError("one workbook action is limited to 100000 cells")
    # Array/data-table formula ranges cannot be edited as independent cells.
    # Preflight the complete write rectangle, before making any mutation.
    protected = [str(x) for x in ws.array_formulae.values()]
    from openpyxl.worksheet.formula import DataTableFormula
    protected.extend(c.value.ref for c in ws._cells.values()
                     if isinstance(c.value, DataTableFormula))
    for region in protected:
        a, b, c, d = range_boundaries(region)
        if not (right < a or c < left or bottom < b or d < top):
            raise ValueError("target overlaps an array/data-table formula range: " + region)
    for region in ws.merged_cells.ranges:
        if not (right < region.min_col or region.max_col < left
                or bottom < region.min_row or region.max_row < top):
            raise ValueError("target overlaps a merged range: " + str(region))
    return bounds


def fill_formula(ws, source, target, *, overwrite=False):
    """Translate one existing formula into an explicit rectangle; preserve styles.

    Defaults to writing only genuinely blank (None) cells. Set overwrite=True
    explicitly to replace existing contents. The caller selects both ranges.
    All translations are validated before any value is changed.
    """
    from openpyxl.formula.translate import Translator
    from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter
    if not isinstance(overwrite, bool):
        raise TypeError("overwrite must be a bool")
    if not isinstance(source, str) or "!" in source or ":" in source:
        raise ValueError("source must be one A1 cell on the supplied worksheet")
    try:
        row, col = coordinate_to_tuple(source.replace("$", ""))
    except (TypeError, ValueError) as exc:
        raise ValueError("source must be one A1 cell") from exc
    if not 1 <= row <= 1048576 or not 1 <= col <= 16384:
        raise ValueError("source is outside Excel bounds")
    left, top, right, bottom = _action_rectangle(ws, target)
    seed = ws.cell(row, col)
    if seed.data_type != "f" or not isinstance(seed.value, str) or not seed.value.startswith("="):
        raise ValueError("source must contain an ordinary Excel formula")
    plan = []
    for r in range(top, bottom+1):
        for c in range(left, right+1):
            cell = ws.cell(r, c)
            if overwrite or cell.value is None:
                address = get_column_letter(c) + str(r)
                formula = Translator(seed.value, origin=seed.coordinate).translate_formula(address)
                plan.append((cell, formula))
    for cell, formula in plan:
        cell.value = formula
    return {"sheet": ws.title, "source": seed.coordinate, "target": target,
            "written_cells": len(plan), "skipped_cells": (right-left+1)*(bottom-top+1)-len(plan),
            "calculated": False}


def clear_range(ws, target):
    """Clear values/formulas in exactly one rectangle; preserve styles/objects."""
    left, top, right, bottom = _action_rectangle(ws, target)
    changed = 0
    for r in range(top, bottom+1):
        for c in range(left, right+1):
            cell = ws.cell(r, c)
            if cell.value is not None:
                cell.value = None
                changed += 1
    return {"sheet": ws.title, "target": target, "cleared_cells": changed,
            "calculated": False}

__all__ += ["fill_formula", "clear_range"]
'''


# The same read-only input mapping is embedded in edit and investigation code.
# Zero indexing is an unambiguous singleton alias, not a file-order convention.
INPUTS_MAPPING_SOURCE = r'''
from collections.abc import Mapping

class ReadOnlyInputs(Mapping):
    """Exact public filename -> read-only ``Path`` mapping.

    Normal keys/values/items/get semantics are retained. An integer zero is
    accepted only for exactly one bound file; multiple files require a name.
    Mutation is not supported, in either edit or investigation mode.
    """

    def __init__(self, values=()):
        self._values = dict(values)

    def __getitem__(self, key):
        if type(key) is int and key == 0 and len(self._values) == 1:
            return next(iter(self._values.values()))
        if not isinstance(key, str):
            raise TypeError("inputs needs an exact filename; zero indexing is allowed only with one bound file")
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
'''


_TASK_HELPER = r'''"""Runtime context for one DataFlow-Table ordinary Python program."""
from __future__ import annotations

import os
from pathlib import Path
''' + INPUTS_MAPPING_SOURCE + r'''


class OutputDirectory(type(Path())):
    """A normal Path with an unambiguous single-filename indexing alias.

    `outputs / name` retains its existing Path semantics. `outputs[name]`
    resolves the same leaf filename, without guessing among files or modifying
    the model's program. Nested/absolute paths are not accepted by the alias.
    The existing executor remains responsible for sandbox/output validation.
    """

    def __getitem__(self, name):
        if (not isinstance(name, str) or not name or name in (".", "..")
                or any(c in name for c in ("/", "\\", ":", "\x00"))):
            raise ValueError("outputs[name] requires one relative filename; use outputs / name for Path composition")
        return self / name


inputs = ReadOnlyInputs()
scratch = Path()
outputs = OutputDirectory()


class _UnavailableFacts:
    def range(self, *args, **kwargs):
        raise RuntimeError(
            "tableflow_task.facts is available in inspect mode only; "
            "use run_python(code=...) to inspect input files before editing"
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
    outputs = OutputDirectory(output)


__all__ = ["inputs", "scratch", "outputs", "facts", "configure"]
''' + PYTHON_WORKBOOK_ACTIONS


@dataclass(frozen=True)
class AdaptedProgram:
    source: str
    wrapper: str
    helper: str


def adapt_program(source: str, *, execution_seed: Mapping | None = None,
                  scratch_seed: Mapping | None = None) -> AdaptedProgram:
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
    seed_setup = ""
    seed_call = ""
    scratch_setup = ""
    scratch_call = ""
    if scratch_seed is not None:
        # The owner stages .w next to this wrapper and verifies its ticket.
        # .w is outside the program's writable .t root; replay never relies on
        # the later, mutable session workspace or another candidate directory.
        scratch_setup = f'''import hashlib
import shutil

_SCRATCH_SEED = {dict(scratch_seed)!r}

def _restore_scratch_seed(script_dir):
    source_dir = script_dir / ".w"
    target_dir = script_dir / ".t" / "scratch"
    if source_dir.is_symlink() or target_dir.is_symlink():
        raise RuntimeError("scratch snapshot is unsafe; model program not started")
    target_dir.mkdir(parents=True, exist_ok=True)
    for name in _SCRATCH_SEED["directories"]:
        (target_dir / name).mkdir(parents=True, exist_ok=True)
    for item in _SCRATCH_SEED["files"]:
        source, target = source_dir / item["name"], target_dir / item["name"]
        if source.is_symlink() or target.exists() or target.is_symlink():
            raise RuntimeError("scratch snapshot missing or unsafe; model program not started")
        with source.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != item["sha256"]:
                raise RuntimeError("scratch snapshot identity changed; model program not started")
        shutil.copyfile(source, target)

'''
        scratch_call = '    _restore_scratch_seed(script_dir)\n'
    if execution_seed:
        # Only the execution owner supplies this manifest. No source paths or
        # previous Python state cross into the generated program. The immutable
        # sibling snapshots are part of its replay unit, not an input guess.
        seed_setup = f'''import hashlib
import shutil

_EXECUTION_SEED = {dict(execution_seed)!r}

def _restore_execution_seed(script_dir, output_dir):
    seed_dir = script_dir / ".s"
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    for item in _EXECUTION_SEED["artifacts"]:
        source = seed_dir / item["name"]
        target = output_dir / item["name"]
        if source.is_symlink() or target.exists() or target.is_symlink():
            raise RuntimeError("execution snapshot missing or unsafe; model program not started")
        with source.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != item["sha256"]:
                raise RuntimeError("execution snapshot identity changed; model program not started")
        shutil.copyfile(source, target)

'''
        seed_call = '    _restore_execution_seed(script_dir, args.output_path_dir)\n'
    wrapper = f'''from __future__ import annotations

import argparse
import sys
import types
from pathlib import Path

{native_marker}
# TABLEFLOW_CORE_PROGRAM_ADAPTER: the ordinary model source is stored beside
# this wrapper as model_program.py; this file contains only runtime plumbing.

_TASK_HELPER_SOURCE = {helper_encoded}
{seed_setup}{scratch_setup}

def main() -> None:
    parser = argparse.ArgumentParser(prog="tableflow-core-program")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output_path_dir", required=True)
    args = parser.parse_args()
    script_dir = Path(__file__).resolve().parent
{seed_call}{scratch_call}\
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


def write_adapter_files(
    directory: str | Path, source: str, *, execution_seed: Mapping | None = None,
    scratch_seed: Mapping | None = None,
) -> tuple[Path, Path]:
    """Write wrapper/helper files into a private execution directory."""

    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    adapted = adapt_program(source, execution_seed=execution_seed, scratch_seed=scratch_seed)
    wrapper = root / "program.py"
    helper = root / "tableflow_task.py"
    model_program = root / "model_program.py"
    wrapper.write_text(adapted.wrapper, encoding="utf-8")
    helper.write_text(adapted.helper, encoding="utf-8")
    model_program.write_text(adapted.source, encoding="utf-8")
    return wrapper, helper
