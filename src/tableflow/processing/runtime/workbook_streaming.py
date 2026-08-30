"""Bounded OOXML readers for very large workbook templates.

The normal openpyxl object model is ideal for targeted mutation, but it
materializes every styled blank cell.  Large templates can contain several
million such cells.  This module provides read-only package metadata and a
streaming cell iterator so semantic compilation and transaction validation stay
linear in XML size and bounded in memory.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from xml.etree import ElementTree

from openpyxl.formula.translate import Translator
from openpyxl.styles.numbers import BUILTIN_FORMATS


MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
LARGE_WORKBOOK_XML_BYTES = 20_000_000
_CELL_REFERENCE = re.compile(r"^(?P<column>[A-Z]{1,3})(?P<row>[1-9][0-9]*)$")
_DIMENSION = re.compile(rb"<dimension\b[^>]*\bref=[\"']([^\"']+)[\"']")
_CELL_TAG = re.compile(rb"<c(?:\s|>)")
_FORMULA_TAG = re.compile(rb"<f(?:\s|>)")
_MERGE_TAG = re.compile(rb"<mergeCell\b[^>]*\bref=[\"']([^\"']+)[\"']")


@dataclass(frozen=True)
class StreamCell:
    row: int
    column: int
    coordinate: str
    value: Any
    formula: str | None
    style_id: int
    data_type: str
    formula_type: str | None = None
    formula_range: str | None = None

    @property
    def semantic_value(self) -> Any:
        return self.formula if self.formula is not None else self.value


def is_large_workbook_package(path: Path, *, threshold: int = LARGE_WORKBOOK_XML_BYTES) -> bool:
    try:
        with zipfile.ZipFile(path, "r") as archive:
            return worksheet_xml_bytes(archive) >= int(threshold)
    except (OSError, zipfile.BadZipFile):
        return False


def worksheet_xml_bytes(archive: zipfile.ZipFile) -> int:
    return sum(
        int(item.file_size)
        for item in archive.infolist()
        if item.filename.startswith("xl/worksheets/") and item.filename.endswith(".xml")
    )


class StreamingWorkbook:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.archive: zipfile.ZipFile | None = None
        self.sheet_paths: dict[str, str] = {}
        self.sheet_names: list[str] = []
        self.active_sheet: str = ""
        self.shared_strings: list[str] = []
        self.style_number_formats: list[str] = []
        self.dxf_signatures: list[str] = []
        self.worksheet_xml_bytes = 0

    def __enter__(self) -> "StreamingWorkbook":
        self.archive = zipfile.ZipFile(self.path, "r")
        self.sheet_paths, self.sheet_names, self.active_sheet = _workbook_catalog(self.archive)
        self.shared_strings = _shared_strings(self.archive)
        self.style_number_formats = _style_number_formats(self.archive)
        self.dxf_signatures = _dxf_signatures(self.archive)
        self.worksheet_xml_bytes = worksheet_xml_bytes(self.archive)
        return self

    def __exit__(self, _type: Any, _value: Any, _traceback: Any) -> None:
        if self.archive is not None:
            self.archive.close()
        self.archive = None

    @property
    def chart_part_count(self) -> int:
        archive = self._archive()
        return sum(
            item.filename.startswith("xl/charts/") and item.filename.endswith(".xml")
            for item in archive.infolist()
        )

    def sheet_stats(self, sheet_name: str) -> dict[str, Any]:
        payload = self._archive().read(self.sheet_paths[sheet_name])
        dimension = _DIMENSION.search(payload)
        return {
            "sheet": sheet_name,
            "worksheet_xml_bytes": len(payload),
            "worksheet_dimension": dimension.group(1).decode("utf-8", errors="replace") if dimension else None,
            "instantiated_cell_count": len(_CELL_TAG.findall(payload)),
            "formula_cell_count": len(_FORMULA_TAG.findall(payload)),
            "merged_range_count": len(_MERGE_TAG.findall(payload)),
            "merged_ranges": [
                value.decode("utf-8", errors="replace")
                for value in _MERGE_TAG.findall(payload)[:12]
            ],
        }

    def worksheet_dimension(self, sheet_name: str) -> str | None:
        """Read the declared sheet extent without materializing worksheet XML."""

        archive = self._archive()
        entry = self.sheet_paths[sheet_name]
        prefix = bytearray()
        with archive.open(entry, "r") as handle:
            while len(prefix) < 1_048_576:
                chunk = handle.read(65_536)
                if not chunk:
                    break
                prefix.extend(chunk)
                dimension = _DIMENSION.search(prefix)
                if dimension is not None:
                    return dimension.group(1).decode("utf-8", errors="replace")
                if b"<sheetData" in prefix:
                    break
        return None

    def iter_cells(self, sheet_name: str) -> Iterator[StreamCell]:
        archive = self._archive()
        entry = self.sheet_paths[sheet_name]
        shared_formulas: dict[str, tuple[str, str]] = {}
        with archive.open(entry, "r") as handle:
            for _event, element in ElementTree.iterparse(handle, events=("end",)):
                if element.tag != f"{{{MAIN}}}c":
                    continue
                coordinate = str(element.attrib.get("r") or "").replace("$", "").upper()
                parsed = _coordinate_parts(coordinate)
                if parsed is None:
                    element.clear()
                    continue
                row, column = parsed
                style_id = _integer(element.attrib.get("s"))
                data_type = str(element.attrib.get("t") or "n")
                formula_node = element.find(f"{{{MAIN}}}f")
                formula: str | None = None
                if formula_node is not None:
                    formula_text = str(formula_node.text or "")
                    shared_index = str(formula_node.attrib.get("si") or "")
                    if formula_text:
                        formula = "=" + formula_text
                        if str(formula_node.attrib.get("t") or "") == "shared" and shared_index:
                            shared_formulas[shared_index] = (coordinate, formula)
                    elif shared_index in shared_formulas:
                        origin, master = shared_formulas[shared_index]
                        try:
                            formula = Translator(master, origin=origin).translate_formula(coordinate)
                        except Exception:
                            formula = f"=SHARED_FORMULA[{shared_index}]"
                    else:
                        formula = f"=SHARED_FORMULA[{shared_index}]" if shared_index else "="
                value = _cell_value(element, data_type=data_type, shared_strings=self.shared_strings)
                yield StreamCell(
                    row=row,
                    column=column,
                    coordinate=coordinate,
                    value=value,
                    formula=formula,
                    style_id=style_id,
                    data_type=data_type,
                    formula_type=(
                        str(formula_node.attrib.get("t") or "normal")
                        if formula_node is not None
                        else None
                    ),
                    formula_range=(
                        str(formula_node.attrib.get("ref") or "") or None
                        if formula_node is not None
                        else None
                    ),
                )
                element.clear()

    def workbook_structure_signature(self) -> dict[str, Any]:
        archive = self._archive()
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        names = []
        for node in workbook.findall(f".//{{{MAIN}}}definedName"):
            names.append(
                (
                    str(node.attrib.get("name") or ""),
                    str(node.attrib.get("localSheetId") or ""),
                    str(node.attrib.get("hidden") or ""),
                    str(node.text or ""),
                )
            )
        return {
            "defined_names": sorted(names),
            "chart_part_count": self.chart_part_count,
            "chart_signatures": sorted(
                _xml_fingerprint(archive.read(item.filename))
                for item in archive.infolist()
                if item.filename.startswith("xl/charts/") and item.filename.endswith(".xml")
            ),
        }

    def sheet_structure_signature(self, sheet_name: str) -> dict[str, Any]:
        archive = self._archive()
        entry = self.sheet_paths[sheet_name]
        merges: list[str] = []
        rows: list[tuple[tuple[str, str], ...]] = []
        columns: list[tuple[tuple[str, str], ...]] = []
        table_relationships: list[str] = []
        data_validations: list[str] = []
        conditional_formats: list[str] = []
        row_attributes = {
            "r", "ht", "hidden", "outlineLevel", "collapsed", "thickTop", "thickBot",
        }
        column_attributes = {
            "min", "max", "width", "hidden", "bestFit", "outlineLevel", "collapsed",
        }
        with archive.open(entry, "r") as handle:
            for _event, element in ElementTree.iterparse(handle, events=("end",)):
                local = element.tag.rsplit("}", 1)[-1]
                if local == "c":
                    element.clear()
                elif local == "row":
                    signature = tuple(
                        sorted(
                            (key, str(value))
                            for key, value in element.attrib.items()
                            if key in row_attributes
                        )
                    )
                    if len(signature) > 1:
                        rows.append(signature)
                    element.clear()
                elif local == "col":
                    columns.append(
                        tuple(
                            sorted(
                                (key, str(value))
                                for key, value in element.attrib.items()
                                if key in column_attributes
                            )
                        )
                    )
                    element.clear()
                elif local == "mergeCell":
                    merges.append(str(element.attrib.get("ref") or ""))
                    element.clear()
                elif local == "tablePart":
                    table_relationships.append(str(element.attrib.get(f"{{{REL}}}id") or ""))
                    element.clear()
                elif local == "dataValidation":
                    data_validations.append(_element_fingerprint(element))
                    element.clear()
                elif local == "conditionalFormatting":
                    conditional_formats.append(
                        _element_fingerprint(element, dxf_signatures=self.dxf_signatures)
                    )
                    element.clear()
        relationships = _part_relationships(archive, entry)
        table_signatures: list[str] = []
        for relationship_id in table_relationships:
            target = relationships.get(relationship_id)
            if target and target in archive.namelist():
                table_signatures.append(_xml_fingerprint(archive.read(target)))
        return {
            "merged_ranges": sorted(item for item in merges if item),
            "row_dimensions": rows,
            "column_dimensions": columns,
            "table_signatures": sorted(table_signatures),
            "data_validations": sorted(data_validations),
            "conditional_formats": sorted(conditional_formats),
        }

    def conditional_format_records(self, sheet_name: str) -> dict[str, dict[str, Any]]:
        """Return public OOXML semantics for conditional-format rules on one sheet."""

        archive = self._archive()
        entry = self.sheet_paths[sheet_name]
        records: dict[str, dict[str, Any]] = {}
        with archive.open(entry, "r") as handle:
            for _event, element in ElementTree.iterparse(handle, events=("end",)):
                if element.tag.rsplit("}", 1)[-1] != "conditionalFormatting":
                    continue
                ranges = [part for part in str(element.attrib.get("sqref") or "").split() if part]
                for rule in element:
                    if rule.tag.rsplit("}", 1)[-1] != "cfRule":
                        continue
                    formulas = [
                        str(child.text or "")
                        for child in rule
                        if child.tag.rsplit("}", 1)[-1] == "formula"
                    ]
                    above_average = _xml_boolean(rule.attrib.get("aboveAverage"))
                    signature = (
                        sheet_name,
                        " ".join(ranges),
                        str(rule.attrib.get("type") or ""),
                        str(rule.attrib.get("operator") or ""),
                        tuple(formulas),
                        above_average,
                        str(rule.attrib.get("percent") or ""),
                        str(rule.attrib.get("rank") or ""),
                        str(rule.attrib.get("dxfId") or ""),
                    )
                    fingerprint = repr(signature)
                    records[fingerprint] = {
                        "fingerprint": fingerprint,
                        "sheet": sheet_name,
                        "ranges": ranges,
                        "type": str(rule.attrib.get("type") or ""),
                        "operator": str(rule.attrib.get("operator") or ""),
                        "formula": formulas,
                        "above_average": above_average,
                    }
                element.clear()
        return records

    def number_format(self, style_id: int) -> str:
        if 0 <= int(style_id) < len(self.style_number_formats):
            return self.style_number_formats[int(style_id)]
        return "General"

    def _archive(self) -> zipfile.ZipFile:
        if self.archive is None:
            raise RuntimeError("StreamingWorkbook must be used as a context manager")
        return self.archive


def _workbook_catalog(archive: zipfile.ZipFile) -> tuple[dict[str, str], list[str], str]:
    workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    relationships = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    targets = {
        str(item.attrib.get("Id")): str(item.attrib.get("Target"))
        for item in relationships.findall(f"{{{PACKAGE_REL}}}Relationship")
    }
    sheet_paths: dict[str, str] = {}
    sheet_names: list[str] = []
    for sheet in workbook.findall(f".//{{{MAIN}}}sheet"):
        name = str(sheet.attrib.get("name") or "")
        relationship_id = str(sheet.attrib.get(f"{{{REL}}}id") or "")
        target = targets.get(relationship_id)
        if not name or not target:
            continue
        normalized = posixpath.normpath(posixpath.join("xl", target.lstrip("/")))
        if normalized.startswith("xl/xl/"):
            normalized = normalized[3:]
        sheet_paths[name] = normalized
        sheet_names.append(name)
    active_index = 0
    view = workbook.find(f".//{{{MAIN}}}workbookView")
    if view is not None:
        active_index = _integer(view.attrib.get("activeTab"))
    active_sheet = sheet_names[min(max(0, active_index), len(sheet_names) - 1)] if sheet_names else ""
    return sheet_paths, sheet_names, active_sheet


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    values: list[str] = []
    with archive.open("xl/sharedStrings.xml", "r") as handle:
        for _event, element in ElementTree.iterparse(handle, events=("end",)):
            if element.tag != f"{{{MAIN}}}si":
                continue
            values.append("".join(str(node.text or "") for node in element.iter(f"{{{MAIN}}}t")))
            element.clear()
    return values


def _style_number_formats(archive: zipfile.ZipFile) -> list[str]:
    if "xl/styles.xml" not in archive.namelist():
        return ["General"]
    root = ElementTree.fromstring(archive.read("xl/styles.xml"))
    custom = {
        _integer(node.attrib.get("numFmtId"), default=-1): str(node.attrib.get("formatCode") or "General")
        for node in root.findall(f".//{{{MAIN}}}numFmt")
    }
    cell_xfs = root.find(f"{{{MAIN}}}cellXfs")
    if cell_xfs is None:
        return ["General"]
    return [
        custom.get(
            _integer(node.attrib.get("numFmtId")),
            str(BUILTIN_FORMATS.get(_integer(node.attrib.get("numFmtId")), "General")),
        )
        for node in cell_xfs.findall(f"{{{MAIN}}}xf")
    ] or ["General"]


def _dxf_signatures(archive: zipfile.ZipFile) -> list[str]:
    if "xl/styles.xml" not in archive.namelist():
        return []
    root = ElementTree.fromstring(archive.read("xl/styles.xml"))
    dxfs = root.find(f"{{{MAIN}}}dxfs")
    if dxfs is None:
        return []
    return [_element_fingerprint(node) for node in dxfs.findall(f"{{{MAIN}}}dxf")]


def _part_relationships(archive: zipfile.ZipFile, entry: str) -> dict[str, str]:
    directory, filename = posixpath.split(entry)
    relationships_path = posixpath.join(directory, "_rels", f"{filename}.rels")
    if relationships_path not in archive.namelist():
        return {}
    root = ElementTree.fromstring(archive.read(relationships_path))
    result: dict[str, str] = {}
    for relationship in root.findall(f"{{{PACKAGE_REL}}}Relationship"):
        relationship_id = str(relationship.attrib.get("Id") or "")
        target = str(relationship.attrib.get("Target") or "")
        if not relationship_id or not target or str(relationship.attrib.get("TargetMode") or "") == "External":
            continue
        result[relationship_id] = posixpath.normpath(
            target.lstrip("/")
            if target.startswith("/")
            else posixpath.join(directory, target)
        )
    return result


def _xml_fingerprint(payload: bytes) -> str:
    return _element_fingerprint(ElementTree.fromstring(payload))


def _element_fingerprint(
    element: Any,
    *,
    dxf_signatures: list[str] | None = None,
) -> str:
    def canonical(node: Any) -> Any:
        attributes: list[tuple[str, str]] = []
        for key, value in node.attrib.items():
            normalized = str(value)
            if key == "sqref":
                normalized = " ".join(sorted(normalized.split()))
            if key == "dxfId" and dxf_signatures is not None:
                index = _integer(value, default=-1)
                normalized = (
                    dxf_signatures[index]
                    if 0 <= index < len(dxf_signatures)
                    else f"missing-dxf:{index}"
                )
            attributes.append((str(key), normalized))
        return (
            str(node.tag),
            tuple(sorted(attributes)),
            str(node.text or "").strip(),
            tuple(canonical(child) for child in list(node)),
        )

    payload = json.dumps(canonical(element), ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _cell_value(element: Any, *, data_type: str, shared_strings: list[str]) -> Any:
    if data_type == "inlineStr":
        return "".join(str(node.text or "") for node in element.iter(f"{{{MAIN}}}t"))
    value_node = element.find(f"{{{MAIN}}}v")
    text = str(value_node.text or "") if value_node is not None else None
    if text is None:
        return None
    if data_type == "s":
        index = _integer(text, default=-1)
        return shared_strings[index] if 0 <= index < len(shared_strings) else f"#SHARED_STRING[{text}]"
    if data_type == "b":
        return text == "1"
    if data_type in {"str", "e"}:
        return text
    try:
        number = float(text)
        return int(number) if number.is_integer() else number
    except ValueError:
        return text


def _coordinate_parts(coordinate: str) -> tuple[int, int] | None:
    match = _CELL_REFERENCE.fullmatch(coordinate)
    if match is None:
        return None
    column = 0
    for character in match.group("column"):
        column = column * 26 + ord(character) - 64
    return int(match.group("row")), column


def _integer(value: Any, *, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _xml_boolean(value: Any) -> bool | None:
    if value is None or str(value).strip() == "":
        return None
    normalized = str(value).strip().casefold()
    if normalized in {"1", "true"}:
        return True
    if normalized in {"0", "false"}:
        return False
    return None
