"""Narrow, transactional preflight for staged public OOXML workbooks."""

from __future__ import annotations

import copy
import os
import re
import shutil
import uuid
import zipfile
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
