"""Narrow, transactional preflight for staged public OOXML workbooks."""

from __future__ import annotations

import copy
import io
import math
import os
import re
import shutil
import uuid
import zipfile
from bisect import bisect_left, bisect_right
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import quoteattr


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
    """Stage compatibility-only repairs, without editing the public source."""
    source, target = Path(source), Path(target)
    if source.resolve() == target.resolve():
        raise ValueError('Input preflight must not overwrite the source')
    facts = _stage_core_input(source, target)
    if facts.get('applies'):
        facts.update(repair_unbound_legacy_drawings(target))
    return facts


def repair_unbound_legacy_drawings(copy_path: Path) -> dict[str, object]:
    """Remove only references to provably nonexistent VML on an owned copy.

    No real VML part is discarded, no relationship is invented, and no cell,
    formula, style or chart is reserialized. Ambiguous packages remain intact.
    A dangling legacyDrawing inherited from an input otherwise prevents Excel
    from opening even an unchanged input. This is not a model-answer repair.
    """
    path = Path(copy_path)
    repaired, replacements = {}, {}
    sheet_ns = {'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
                'http://purl.oclc.org/ooxml/spreadsheetml/main'}
    rel_ns = {'http://schemas.openxmlformats.org/officeDocument/2006/relationships',
              'http://purl.oclc.org/ooxml/officeDocument/relationships'}
    marker = re.compile(rb'<(?:[A-Za-z_][\w.-]*:)?legacyDrawing\b[^>]*?/>')
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        if (len(names) != len(archive.infolist()) or any(n.lower().endswith('.vml') for n in names)
                or any(n.casefold().startswith('_xmlsignatures/') for n in names)):
            return {'unbound_legacy_drawing_repairs': {}}
        if '[Content_Types].xml' in names:
            types = ElementTree.fromstring(archive.read('[Content_Types].xml'))
            for entry in types:
                if 'vmldrawing' not in str(entry.get('ContentType', '')).casefold():continue
                part = entry.get('PartName', '').lstrip('/')
                extension = entry.get('Extension', '')
                # A stale Default declaration alone is not an actual object.
                if (part in names or extension and any(n.casefold().endswith('.' + extension.casefold()) for n in names)):
                    return {'unbound_legacy_drawing_repairs': {}}
        for name in sorted(names):
            if not re.fullmatch(r'xl/worksheets/[^/]+\.xml', name):
                continue
            payload = archive.read(name)
            if b'legacyDrawing' not in payload or b'\x00' in payload:
                continue
            relationship = name.replace('worksheets/', 'worksheets/_rels/') + '.rels'
            ids = []
            if relationship in names:
                root = ElementTree.fromstring(archive.read(relationship))
                if root.tag != '{http://schemas.openxmlformats.org/package/2006/relationships}Relationships':
                    continue
                ids = [e.get('Id') for e in root]
                if None in ids or len(ids) != len(set(ids)):
                    continue
            stack, pending, nodes = [], [], []
            worksheet_root = False
            for event, node in ElementTree.iterparse(io.BytesIO(payload), events=('start-ns', 'start', 'end')):
                if event == 'start-ns':
                    pending.append(node)
                elif event == 'start':
                    namespaces = dict(stack[-1]) if stack else {}
                    namespaces.update(pending); pending.clear(); stack.append(namespaces)
                    if len(stack) == 1:
                        worksheet_root = node.tag in {'{' + ns + '}worksheet' for ns in sheet_ns}
                    if len(stack) == 2 and node.tag in {'{' + ns + '}legacyDrawing' for ns in sheet_ns}:
                        nodes.append((node, namespaces))
                else:
                    stack.pop()
            matches = list(marker.finditer(payload))
            if not worksheet_root or len(matches) != len(nodes):
                continue  # Comments, non-leaf or nested extension nodes are not guessed.
            removals, removed_ids = [], []
            for match, (node, namespaces) in zip(matches, nodes):
                declared = ''.join(' xmlns' + (':' + p if p else '') + '=' + quoteattr(uri)
                                   for p, uri in namespaces.items()).encode('utf8')
                parsed = ElementTree.fromstring(b'<scope' + declared + b'>' + match.group() + b'</scope>')[0]
                if parsed.tag != node.tag or parsed.attrib != node.attrib or len(node):
                    continue
                refs = [value for key, value in node.attrib.items()
                        if key in {'{' + ns + '}id' for ns in rel_ns}]
                if len(refs) != 1 or len(node.attrib) != 1 or refs[0] in ids:
                    continue
                removals.append(match.span()); removed_ids.append(refs[0])
            if removals:
                fixed = payload
                for start, end in reversed(removals):fixed = fixed[:start] + fixed[end:]
                ElementTree.fromstring(fixed)
                replacements[name] = fixed
                repaired[name] = removed_ids
        if replacements:
            temporary = _with_windows_extended_path(path.with_name('.' + path.name + '.' + uuid.uuid4().hex + '.vml.tmp'))
            try:
                with zipfile.ZipFile(temporary, 'w') as output:
                    for entry in archive.infolist():
                        output.writestr(copy.copy(entry), replacements.get(entry.filename, archive.read(entry)))
                archive.close()
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    return {'unbound_legacy_drawing_repairs': repaired}


def _stage_core_input(source: Path, target: Path) -> dict[str, object]:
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
        temporary = _with_windows_extended_path(temporary)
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


def _with_windows_extended_path(path: Path) -> Path:
    r"""Use the Win32 extended-length form for long temporary OOXML paths.

    Scoring snapshots can be nested deeply enough that the UUID-suffixed
    sibling temporary file exceeds MAX_PATH even when the final target does
    not.  The ``\\?\`` prefix lets Python's file APIs open that temporary
    file without changing the path used for the final artifact.
    """

    if os.name != "nt":
        return path
    absolute = os.path.abspath(os.fspath(path))
    if absolute.startswith("\\\\?\\") or len(absolute) < 260:
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def stage_scoring_input(source: Path, target: Path) -> dict[str, object]:
    """Restore package-evidenced compatibility declarations on a scoring copy.

    ElementTree can discard namespaces used only inside mc:Ignorable/Requires
    attribute values. Restore only declarations already evidenced elsewhere in
    the same package. Never alter cell contents or invent unknown namespaces.
    """
    source, target = Path(source), Path(target)
    if source.resolve() == target.resolve():
        raise ValueError('Scoring preflight must not overwrite the source')
    facts = stage_public_input(source, target)
    if source.suffix.casefold() not in OOXML_SUFFIXES:
        return facts
    # Microsoft's Open XML SDK documents this canonical Excel prefix. Package
    # evidence overrides it; conflicting declarations remain a hard failure.
    # https://learn.microsoft.com/dotnet/api/documentformat.openxml.linq.x15
    standard_namespaces: dict[bytes, bytes] = {
        b'x15': b'http://schemas.microsoft.com/office/spreadsheetml/2010/11/main',
        # MS-XLSX revision schema explicitly declares these prefixes.
        b'xr6': b'http://schemas.microsoft.com/office/spreadsheetml/2016/revision6',
        b'xr10': b'http://schemas.microsoft.com/office/spreadsheetml/2016/revision10',
        # Also confirmed as unique declarations across the saved peer packages.
        b'xr': b'http://schemas.microsoft.com/office/spreadsheetml/2014/revision',
        b'xr2': b'http://schemas.microsoft.com/office/spreadsheetml/2015/revision2',
        b'xr3': b'http://schemas.microsoft.com/office/spreadsheetml/2016/revision3',
    }
    namespaces: dict[bytes, bytes] = {}
    conflicts: set[bytes] = set()
    replacements: dict[str, bytes] = {}
    with zipfile.ZipFile(target) as archive:
        headers = {}
        for name in archive.namelist():
            if not name.endswith('.xml'):
                continue
            payload = archive.read(name)
            root = re.search(rb'<(?!\?|!)[A-Za-z_][^>]*>', payload)
            if root is None:
                continue
            headers[name] = (root.group(), root.span())
            for prefix, uri in re.findall(rb'xmlns:([\w.-]+)=["\x27]([^"\x27]+)["\x27]', root.group()):
                if prefix in namespaces and namespaces[prefix] != uri:
                    conflicts.add(prefix)
                namespaces[prefix] = uri
        repaired_parts = {}
        for name, (header, span) in headers.items():
            required = []
            for value in re.findall(rb'(?:[\w.-]+:)?(?:Ignorable|Requires)=["\x27]([^"\x27]+)["\x27]', header):
                for prefix in value.split():
                    if re.search(rb'xmlns:' + re.escape(prefix) + rb'\s*=', header):
                        continue
                    if prefix in conflicts or (prefix not in namespaces and prefix not in standard_namespaces):
                        raise ValueError(f'Unresolved compatibility namespace {prefix!r} in {name}')
                    if prefix not in required:
                        required.append(prefix)
            if not required:
                continue
            additions = b''.join(b' xmlns:' + p + b'="' + namespaces.get(p, standard_namespaces.get(p)) + b'"' for p in required)
            end = -2 if header.endswith(b'/>') else -1
            new_header = header[:end] + additions + header[end:]
            payload = archive.read(name)
            repaired = payload[:span[0]] + new_header + payload[span[1]:]
            ElementTree.fromstring(repaired)
            replacements[name] = repaired
            repaired_parts[name] = [p.decode('ascii') for p in required]
        if replacements:
            temporary = _with_windows_extended_path(target.with_suffix(target.suffix + '.ns.tmp'))
            try:
                with zipfile.ZipFile(temporary, 'w') as output:
                    for info in archive.infolist():
                        output.writestr(copy.copy(info), replacements.get(info.filename, archive.read(info.filename)))
                archive.close()
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
    return {**facts, 'compatibility_namespace_repairs': repaired_parts}


def repair_numeric_error_cache_types(source: Path, target: Path) -> dict[str, object]:
    """Correct stale t=e metadata for finite numbers or formula text caches.

    No formulas or values are changed. This is scoring-copy serialization
    recovery, not an attempt to infer or repair an answer.
    """
    facts = stage_scoring_input(source, target)
    repaired_cells = {}
    repaired_text_cells = {}
    replacements = {}
    with zipfile.ZipFile(target) as archive:
        for name in archive.namelist():
            if not name.startswith('xl/worksheets/') or not name.endswith('.xml'):
                continue
            changed = []
            text_changed = []
            def fix_cell(match):
                cell = match.group()
                header = cell[:cell.find(b'>') + 1]
                if not re.search(rb'\bt=["\x27]e["\x27]', header):
                    return cell
                value = re.search(rb'<(?:[\w.-]+:)?v>([^<]+)</(?:[\w.-]+:)?v>', cell)
                if value is None:
                    return cell
                try:
                    number = float(value[1])
                except ValueError:
                    if value[1].startswith(b'#') or not re.search(rb'<(?:[\w.-]+:)?f\b', cell):
                        return cell
                    address = re.search(rb'\br=["\x27]([^"\x27]+)["\x27]', header)
                    text_changed.append(address[1].decode() if address else '?')
                    new_header = re.sub(rb'\bt=(["\x27])e\1', rb't=\1str\1', header, count=1)
                    return new_header + cell[len(header):]
                if not math.isfinite(number):
                    return cell
                address = re.search(rb'\br=["\x27]([^"\x27]+)["\x27]', header)
                changed.append(address[1].decode() if address else '?')
                new_header = re.sub(rb'\bt=(["\x27])e\1', rb't=\1n\1', header, count=1)
                return new_header + cell[len(header):]
            original = archive.read(name)
            # Empty/self-closing cells must be consumed independently. Looking
            # for a closing </c> after every <c .../> causes quadratic scans on
            # large sparse sheets and can swallow adjacent cells as one match.
            repaired = re.sub(rb'<(?:[\w.-]+:)?c\b[^>]*?(?:/>|>.*?</(?:[\w.-]+:)?c>)', fix_cell, original, flags=re.S)
            if changed or text_changed:
                ElementTree.fromstring(repaired)
                replacements[name] = repaired
                repaired_cells[name] = changed
                if text_changed:
                    repaired_text_cells[name] = text_changed
        if replacements:
            temporary = _with_windows_extended_path(target.with_suffix(target.suffix + '.types.tmp'))
            try:
                with zipfile.ZipFile(temporary, 'w') as output:
                    for item in archive.infolist():
                        output.writestr(copy.copy(item), replacements.get(item.filename, archive.read(item)))
                archive.close()
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
    return {**facts, 'numeric_error_cache_type_repairs': repaired_cells,
            'formula_text_error_cache_type_repairs': repaired_text_cells}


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
