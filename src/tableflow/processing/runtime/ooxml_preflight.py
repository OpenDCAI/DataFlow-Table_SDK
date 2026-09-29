"""Narrow, transactional preflight for staged public OOXML workbooks."""

from __future__ import annotations

import copy
import os
import re
import shutil
import uuid
import zipfile
from bisect import bisect_left, bisect_right
from pathlib import Path
from xml.etree import ElementTree


CORE_PROPERTIES_PATH = "docProps/core.xml"
OOXML_SUFFIXES = frozenset({".xlsx", ".xlsm", ".xltx", ".xltm"})
KNOWN_CORE_NAMESPACES = {
    "cp": "http://schemas.openxmlformats.org/package/2006/metadata/core-properties",
    "dc": "http://purl.org/dc/elements/1.1/",
    "dcterms": "http://purl.org/dc/terms/",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
}


def _a1_point(text: str) -> tuple[int, int] | None:
    match = re.fullmatch(r'\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})', text)
    if not match:
        return None
    column = 0
    for ch in match[1].upper():
        column = column * 26 + ord(ch) - 64
    row = int(match[2])
    return (row, column) if row <= 1048576 and column <= 16384 else None


def _may_have_array_formula(archive, part: str) -> bool:
    """Cheap negative filter only; never diagnoses from text matching.

    XML character/entity references and UTF-16/32 fall back to the parser.
    An array formula's t attribute must contain literal 'array' otherwise.
    Chunk overlap retains tokens crossing boundaries. False positives simply
    cost parsing; they cannot reject a workbook.
    """
    tail = b''
    with archive.open(part) as stream:
        while chunk := stream.read(65536):
            probe = tail + chunk
            if b'array' in probe or b'&' in probe or b'\x00' in probe:
                return True
            tail = probe[-4:]
    return False


def validate_workbook_package(path: Path) -> None:
    """Read-only delivery preflight: extension and explicit array conflicts.

    No business/formula evaluation; cached values are not formulas. Shared
    groups and data tables are not treated as array ranges. Never repair cells.
    The same entry is usable before publication or offline recovery.
    """
    validate_workbook_extension(path)
    if Path(path).suffix.casefold() not in OOXML_SUFFIXES:
        return
    namespaces = ('http://schemas.openxmlformats.org/spreadsheetml/2006/main',
                  'http://purl.oclc.org/ooxml/spreadsheetml/main')
    with zipfile.ZipFile(path) as archive:
        for part in archive.namelist():
            if not part.startswith('xl/worksheets/') or not part.endswith('.xml'):
                continue
            if not _may_have_array_formula(archive, part):
                continue
            points = []
            arrays = []
            # Stream once, retain formula coordinates only; never enumerate a
            # declared rectangle or materialize style-only / empty cells.
            with archive.open(part) as stream:
                context = ElementTree.iterparse(stream, events=('start', 'end'))
                stack = []
                ns = None
                for event, element in context:
                    if event == 'start':
                        stack.append(element)
                        if len(stack) == 1:
                            ns = next(('{' + n + '}' for n in namespaces
                                       if element.tag == '{' + n + '}worksheet'), None)
                            if ns is None:
                                break
                        continue
                    if (element.tag == ns + 'c' and len(stack) == 4
                            and stack[-2].tag == ns + 'row'
                            and stack[-3].tag == ns + 'sheetData'):
                        point = _a1_point(element.get('r', ''))
                        formula = element.find(ns + 'f')
                        if point is not None and formula is not None:
                            points.append(point)
                            if formula.get('t') == 'array':
                                ref = formula.get('ref', '')
                                bounds = ref.split(':')
                                if len(bounds) == 2:
                                    first, last = (_a1_point(x) for x in bounds)
                                    # Only well-defined, anchored multi-cell
                                    # arrays. Other malformed refs belong to
                                    # the existing reader, not guessed intent.
                                    if (first == point and last is not None
                                            and last[0] >= point[0] and last[1] >= point[1]
                                            and last != point):
                                        arrays.append((point, last, element.get('r'), ref))
                        stack[-2].remove(element)
                    elif element.tag == ns + 'row' and len(stack) == 3:
                        stack[-2].remove(element)
                    stack.pop()
            points.sort()
            for first, last, anchor, ref in arrays:
                lo = bisect_left(points, (first[0], 0))
                hi = bisect_right(points, (last[0], 16384))
                for index in range(lo, hi):
                    point = points[index]
                    if point != first and first[1] <= point[1] <= last[1]:
                        from openpyxl.utils.cell import get_column_letter
                        conflict = f'{get_column_letter(point[1])}{point[0]}'
                        raise ValueError(
                            f'array_formula_range_conflict: {Path(path).name}, {part}: '
                            f'array anchor {anchor}, range {ref}, conflicting formula cell {conflict}. '
                            'A cell inside this array has its own formula. Preserve the intended '
                            'array as a unit, or explicitly replace the entire array with the '
                            'intended formulas; do not partially overwrite its interior. '
                            'The harness has not deleted formulas or modified the artifact.')


def validate_workbook_extension(path: Path) -> None:
    """Reject a proven macro-package/nonmacro-extension mismatch, without editing.

    openpyxl can read a macro-enabled package named .xlsx, but Microsoft Excel
    rejects that file before calculation. Inspect only the small type manifest;
    never infer macro presence from a filename or strip VBA/formulas to fix it.
    Unknown/ambiguous package types remain with the existing workbook reader.
    """
    path = Path(path)
    expected = {
        '.xlsx': ('application/vnd.ms-excel.sheet.macroEnabled.main+xml', '.xlsm'),
        '.xltx': ('application/vnd.ms-excel.template.macroEnabled.main+xml', '.xltm'),
    }.get(path.suffix.casefold())
    if expected is None:
        return
    with zipfile.ZipFile(path) as archive:
        try:
            info = archive.getinfo('[Content_Types].xml')
        except KeyError:
            return  # The existing reader owns malformed/missing-manifest errors.
        if info.file_size > 1_000_000:
            return  # Bounded diagnostic; no inference from an incomplete check.
        manifest = ElementTree.fromstring(archive.read(info))
    namespace = '{http://schemas.openxmlformats.org/package/2006/content-types}'
    mains = [e.get('ContentType') for e in manifest.findall(namespace + 'Override')
             if e.get('PartName') == '/xl/workbook.xml']
    if mains != [expected[0]]:
        return
    raise ValueError(
        f'workbook_extension_content_type_mismatch: {path.name} is named '
        f'{path.suffix} but its package declares a macro-enabled workbook '
        f'({mains[0]}), whose matching extension is {expected[1]}. '
        'Excel cannot open this combination. Save a file whose actual format '
        'matches the required delivery extension. If macros must be preserved, '
        f'use {expected[1]} when the output contract permits it. For a non-macro '
        'input and required .xlsx output, do not load the editable workbook '
        'with keep_vba=True. Do not discard real VBA or change formulas to fix '
        'this format error. The harness has not modified the artifact.'
    )


def stage_public_input(source: Path, target: Path) -> dict[str, object]:
    """Copy a public input, repairing only missing standard core namespaces.

    The source is never edited. A malformed package is rebuilt into a sibling
    temporary file, validated, and atomically moved into the SDK workspace.
    """

    source = Path(source)
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.suffix.casefold() not in OOXML_SUFFIXES:
        shutil.copy2(source, target)
        return {"applies": False, "core_properties_repaired": False}

    with zipfile.ZipFile(source, "r") as archive:
        if CORE_PROPERTIES_PATH not in archive.namelist():
            shutil.copy2(source, target)
            return {
                "applies": True,
                "core_properties_present": False,
                "core_properties_repaired": False,
            }
        original_core = archive.read(CORE_PROPERTIES_PATH)
        repaired_core, namespaces = _repair_core_xml(original_core)
        if not namespaces:
            shutil.copy2(source, target)
            return {
                "applies": True,
                "core_properties_present": True,
                "core_properties_repaired": False,
            }

        temporary = target.with_name(
            f".{target.stem}.tableflow-{uuid.uuid4().hex}{target.suffix}"
        )
        try:
            with zipfile.ZipFile(temporary, "w") as output:
                for entry in archive.infolist():
                    payload = (
                        repaired_core
                        if entry.filename == CORE_PROPERTIES_PATH
                        else archive.read(entry)
                    )
                    output.writestr(copy.copy(entry), payload)
            shutil.copystat(source, temporary)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    return {
        "applies": True,
        "core_properties_present": True,
        "core_properties_repaired": True,
        "root_namespaces_added": namespaces,
        "transaction": "repair_temporary_copy_then_atomic_replace",
    }


def _repair_core_xml(payload: bytes) -> tuple[bytes, list[str]]:
    try:
        ElementTree.fromstring(payload)
        return payload, []
    except ElementTree.ParseError:
        pass
    text = payload.decode("utf-8-sig")
    root_match = re.search(r"<cp:coreProperties\b(?P<attributes>[^>]*)>", text)
    if root_match is None:
        ElementTree.fromstring(payload)
        return payload, []

    root = root_match.group(0)
    used_prefixes = set(re.findall(r"</?([A-Za-z_][\w.-]*):", text))
    declarations: list[str] = []
    added: list[str] = []
    for prefix, namespace in KNOWN_CORE_NAMESPACES.items():
        if prefix not in used_prefixes or re.search(
            rf"\bxmlns:{re.escape(prefix)}\s*=", root
        ):
            continue
        declarations.append(f' xmlns:{prefix}="{namespace}"')
        added.append(prefix)
    if not declarations:
        ElementTree.fromstring(payload)
        return payload, []

    replacement = root[:-1] + "".join(declarations) + ">"
    repaired = (
        text[: root_match.start()] + replacement + text[root_match.end() :]
    ).encode("utf-8")
    ElementTree.fromstring(repaired)
    return repaired, added
