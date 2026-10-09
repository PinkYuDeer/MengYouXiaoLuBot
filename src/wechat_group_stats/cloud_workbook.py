"""Create a small upload copy without discarding local season detail.

This changes the OpenXML package directly: retained worksheet/style parts are
copied verbatim unless a formula must become its cached historical result.
The full local workbook remains the source for future recalculation.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import re
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path
from zipfile import ZipFile


_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
_CACHE_VERSION = 1
_SHEET_REFERENCE = re.compile(
    r"(?:'((?:[^']|'')+)'|([^\s'\"(),;=+*/^&<>%{}\[\]!\-]+))!"
)
_NAME_TOKEN = re.compile(r"[^\W\d][\w.\\]*|\\[\w.\\]+", re.UNICODE)
_STRING_LITERAL = re.compile(r'"(?:[^"]|"")*"')


class CloudWorkbookError(ValueError):
    """The compact copy cannot safely preserve the source's results."""


def cloud_projection_path(output_path: Path | str) -> Path:
    path = Path(output_path)
    return path.with_name(f"{path.stem}-云端精简版{path.suffix}")


def _digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def _relationship_part(source: str) -> str:
    if not source:
        return "_rels/.rels"
    directory, filename = posixpath.split(source)
    return posixpath.join(directory, "_rels", f"{filename}.rels")


def _relationship_source(part: str) -> str:
    if part == "_rels/.rels":
        return ""
    directory, filename = posixpath.split(part)
    return posixpath.join(posixpath.dirname(directory), filename[:-5])


def _target(source: str, target: str) -> str:
    if target.startswith("/"):
        return posixpath.normpath(target.lstrip("/"))
    return posixpath.normpath(posixpath.join(posixpath.dirname(source), target))


def _serialize(root: ET.Element, original: bytes) -> bytes:
    # Some extension prefixes occur only in mc:Ignorable attribute values.
    # ElementTree otherwise drops their declarations, making Excel reject XML.
    namespaces = dict(
        value for _, value in ET.iterparse(io.BytesIO(original), events=("start-ns",))
    )
    for prefix, uri in namespaces.items():
        if not re.fullmatch(r"ns\d+", prefix):
            ET.register_namespace(prefix, uri)
    result = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    start = result.index(b"<", result.index(b"?>") + 2)
    end = result.index(b">", start)
    opening = result[start:end]
    additions = []
    for prefix, uri in namespaces.items():
        attribute = "xmlns" + (f":{prefix}" if prefix else "")
        if re.search(rb"\s" + re.escape(attribute.encode()) + rb"\s*=", opening):
            continue
        escaped = uri.replace("&", "&amp;").replace('"', "&quot;")
        additions.append(f' {attribute}="{escaped}"'.encode())
    if additions:
        insertion = end - 1 if result[end - 1 : end] == b"/" else end
        result = result[:insertion] + b"".join(additions) + result[insertion:]
    return result


def _mentions_removed_sheet(
    formula: str, removed_names: set[str], all_names: list[str]
) -> bool:
    for match in _SHEET_REFERENCE.finditer(formula):
        name = (match.group(1) or match.group(2)).replace("''", "'")
        if "[" in name or (match.start() and formula[match.start() - 1] == "]"):
            continue  # An external workbook with the same sheet name.
        if name.casefold() in removed_names:
            return True
        if ":" in name:
            first, last = name.casefold().split(":", 1)
            if first in all_names and last in all_names:
                left, right = sorted((all_names.index(first), all_names.index(last)))
                if any(item in removed_names for item in all_names[left : right + 1]):
                    return True
    return False


def _compact_workbook(
    source: ZipFile,
    destination: ZipFile,
    *,
    season_names: Sequence[str],
    current_season: str,
    legacy_groups: Mapping[str, Sequence[str]],
) -> None:
    workbook_part = "xl/workbook.xml"
    original = source.read(workbook_part)
    workbook = ET.fromstring(original)
    sheets = workbook.find(f"{{{_MAIN}}}sheets")
    if sheets is None:
        raise CloudWorkbookError("The workbook has no worksheet list")
    old_sheets = list(sheets)
    all_names = [sheet.attrib["name"].casefold() for sheet in old_sheets]
    current = current_season.casefold()
    historical = {name.casefold() for name in season_names if name.casefold() != current}
    historical_legacy = {
        name.casefold()
        for season, names in legacy_groups.items()
        if season.casefold() != current
        for name in names
        if "排行榜" not in name
    }

    def is_historical(name: str) -> bool:
        if "排行榜" in name:
            return False
        folded = name.casefold()
        return folded in historical_legacy or any(
            folded.startswith(season + "(") or folded.startswith(season + "（")
            for season in historical
        )

    removed_indexes = {
        index for index, sheet in enumerate(old_sheets) if is_historical(sheet.attrib["name"])
    }
    if len(removed_indexes) == len(old_sheets):
        raise CloudWorkbookError("The upload copy would contain no worksheets")
    if not removed_indexes:
        for item in source.infolist():
            destination.writestr(item, source.read(item.filename))
        return
    kept_indexes = [index for index in range(len(old_sheets)) if index not in removed_indexes]
    new_indexes = {old: new for new, old in enumerate(kept_indexes)}
    removed_names = {all_names[index] for index in removed_indexes}
    removed_ids = {old_sheets[index].attrib[f"{{{_DOC_REL}}}id"] for index in removed_indexes}
    removed_sheet_ids = {old_sheets[index].attrib["sheetId"] for index in removed_indexes}
    for index in removed_indexes:
        sheets.remove(old_sheets[index])
    for view in workbook.findall(f".//{{{_MAIN}}}workbookView"):
        for field in ("activeTab", "firstSheet"):
            if field in view.attrib:
                index = int(view.attrib[field])
                view.set(field, str(min(sum(item < index for item in kept_indexes), len(kept_indexes) - 1)))
    for view in workbook.findall(f".//{{{_MAIN}}}customWorkbookView"):
        if view.get("activeSheetId") in removed_sheet_ids:
            view.set("activeSheetId", old_sheets[kept_indexes[0]].attrib["sheetId"])

    relationships: dict[str, list[tuple[str, str, str]]] = {}
    relationship_xml: dict[str, ET.Element] = {}
    relationship_original: dict[str, bytes] = {}
    for part in source.namelist():
        if not part.endswith(".rels"):
            continue
        raw = source.read(part)
        root = ET.fromstring(raw)
        owner = _relationship_source(part)
        relationship_xml[owner] = root
        relationship_original[owner] = raw
        relationships[owner] = [
            (relation.attrib["Id"], _target(owner, relation.attrib["Target"]), relation.attrib["Type"])
            for relation in root
            if relation.get("TargetMode") != "External"
        ]
    workbook_relationships = relationships.get(workbook_part, [])
    deleted_roots = {
        target for identifier, target, kind in workbook_relationships
        if identifier in removed_ids or kind.endswith("/calcChain")
    }
    sheet_parts = {
        identifier: target for identifier, target, kind in workbook_relationships
        if kind.endswith("/worksheet")
    }
    for index in kept_indexes:
        identifier = old_sheets[index].attrib[f"{{{_DOC_REL}}}id"]
        if identifier not in sheet_parts or sheet_parts[identifier] not in source.namelist():
            raise CloudWorkbookError(f"Missing worksheet part: {old_sheets[index].attrib['name']}")
    root = relationship_xml[workbook_part]
    for relation in list(root):
        if relation.attrib["Id"] in removed_ids or relation.attrib["Type"].endswith("/calcChain"):
            root.remove(relation)
    relationships[workbook_part] = [
        item for item in workbook_relationships if item[0] not in removed_ids and not item[2].endswith("/calcChain")
    ]

    def closure(roots: set[str]) -> set[str]:
        seen: set[str] = set()
        pending = list(roots)
        while pending:
            part = pending.pop()
            if part in seen:
                continue
            seen.add(part)
            seen.add(_relationship_part(part))
            pending.extend(item[1] for item in relationships.get(part, []))
        return seen

    # Only remove dependencies owned exclusively by deleted worksheets. A
    # shared image/drawing/cache reachable through another sheet stays intact.
    removed_parts = closure(deleted_roots).difference(closure({""}))
    removed_parts.update(deleted_roots)

    defined_names = workbook.find(f"{{{_MAIN}}}definedNames")
    definitions: dict[tuple[int | None, str], ET.Element] = {}
    invalid_names: set[tuple[int | None, str]] = set()
    if defined_names is not None:
        for name in defined_names:
            scope = int(name.attrib["localSheetId"]) if "localSheetId" in name.attrib else None
            key = (scope, name.attrib["name"].casefold())
            definitions[key] = name
            if scope in removed_indexes or _mentions_removed_sheet(name.text or "", removed_names, all_names):
                invalid_names.add(key)

    def references_invalid_name(formula: str, scope: int | None) -> bool:
        for token in _NAME_TOKEN.findall(_STRING_LITERAL.sub("", formula)):
            local = (scope, token.casefold())
            key = local if local in definitions else (None, token.casefold())
            if key in invalid_names:
                return True
        return False

    while True:
        previous = len(invalid_names)
        for key, name in definitions.items():
            if references_invalid_name(name.text or "", key[0]):
                invalid_names.add(key)
        if len(invalid_names) == previous:
            break
    if defined_names is not None:
        for key, name in definitions.items():
            if key in invalid_names:
                defined_names.remove(name)
            elif key[0] is not None:
                name.set("localSheetId", str(new_indexes[key[0]]))

    changed_parts = {
        workbook_part: _serialize(workbook, original),
        _relationship_part(workbook_part): _serialize(root, relationship_original[workbook_part]),
    }
    for index in kept_indexes:
        sheet = old_sheets[index]
        part = sheet_parts[sheet.attrib[f"{{{_DOC_REL}}}id"]]
        raw = source.read(part)
        tree = ET.fromstring(raw)
        formulas = [
            (cell, cell.find(f"{{{_MAIN}}}f")) for cell in tree.iter(f"{{{_MAIN}}}c")
            if cell.find(f"{{{_MAIN}}}f") is not None
        ]
        shared_invalid = {
            formula.get("si") for _, formula in formulas
            if formula.get("t") == "shared" and (
                _mentions_removed_sheet(formula.text or "", removed_names, all_names)
                or references_invalid_name(formula.text or "", index)
            )
        }
        changed = False
        for cell, formula in formulas:
            if not (
                _mentions_removed_sheet(formula.text or "", removed_names, all_names)
                or references_invalid_name(formula.text or "", index)
                or (formula.get("t") == "shared" and formula.get("si") in shared_invalid)
            ):
                continue
            value = cell.find(f"{{{_MAIN}}}v")
            if value is None or value.text is None or cell.get("t") == "e":
                raise CloudWorkbookError(
                    f"{sheet.attrib['name']}!{cell.get('r')}: a formula referencing removed "
                    "season detail has no valid cached result; recalculate the local workbook first"
                )
            cell.remove(formula)
            changed = True
        hyperlinks = tree.find(f"{{{_MAIN}}}hyperlinks")
        if hyperlinks is not None:
            for hyperlink in list(hyperlinks):
                if _mentions_removed_sheet(hyperlink.get("location", ""), removed_names, all_names):
                    hyperlinks.remove(hyperlink)
                    changed = True
        # CF/validation formulas lack scalar cached results. Do not create a
        # compact file whose visual rules silently become broken references.
        for formula in tree.iter():
            if formula.tag.rsplit("}", 1)[-1] in {"formula", "formula1", "formula2"} and (
                _mentions_removed_sheet(formula.text or "", removed_names, all_names)
                or references_invalid_name(formula.text or "", index)
            ):
                raise CloudWorkbookError(f"{sheet.attrib['name']}: a formatting/validation rule references removed season detail")
        if changed:
            changed_parts[part] = _serialize(tree, raw)

    content_raw = source.read("[Content_Types].xml")
    content = ET.fromstring(content_raw)
    for entry in list(content):
        if entry.tag == f"{{{_CONTENT_TYPES}}}Override" and entry.get("PartName", "").lstrip("/") in removed_parts:
            content.remove(entry)
    changed_parts["[Content_Types].xml"] = _serialize(content, content_raw)
    if "docProps/app.xml" in source.namelist():
        raw = source.read("docProps/app.xml")
        app = ET.fromstring(raw)
        for node in app.iter():
            if node.tag.rsplit("}", 1)[-1] == "TitlesOfParts":
                vector = next(iter(node), None)
                if vector is not None:
                    for title in list(vector):
                        if (title.text or "").casefold() in removed_names:
                            vector.remove(title)
                    vector.set("size", str(len(vector)))
            elif node.tag.rsplit("}", 1)[-1] == "HeadingPairs":
                vector = next(iter(node), None)
                if vector is not None:
                    pairs = list(vector)
                    for offset in range(0, len(pairs) - 1, 2):
                        label = next(iter(pairs[offset]), None)
                        count = next(iter(pairs[offset + 1]), None)
                        if label is not None and count is not None and label.text == "Worksheets":
                            count.text = str(len(kept_indexes))
        changed_parts["docProps/app.xml"] = _serialize(app, raw)

    for item in source.infolist():
        if item.filename in removed_parts:
            continue
        # These objects have no single cell cache that can replace a deleted
        # source. Reject the compact copy rather than leave an invalid chart
        # or refreshable pivot reference; the full local file remains intact.
        if item.filename.startswith(("xl/charts/", "xl/pivotTables/", "xl/pivotCache/")) and item.filename.endswith(".xml"):
            for node in ET.fromstring(source.read(item.filename)).iter():
                name = node.tag.rsplit("}", 1)[-1]
                if (name in {"f", "formula"} and _mentions_removed_sheet(node.text or "", removed_names, all_names)) or (
                    name == "worksheetSource" and node.get("sheet", "").casefold() in removed_names
                ):
                    raise CloudWorkbookError(f"{item.filename}: a chart/pivot references removed season detail")
        if item.filename not in removed_parts:
            destination.writestr(item, changed_parts.get(item.filename, source.read(item.filename)))


def prepare_cloud_workbook(
    output_path: Path | str,
    *,
    season_names: Sequence[str],
    current_season: str,
    legacy_groups: Mapping[str, Sequence[str]] | None = None,
) -> Path:
    """Return a stable cached upload copy with historical detail removed.

    Historical leaderboard formulas that depend on removed sheets are frozen
    to their existing cached values. A missing/error cache fails explicitly.
    Nothing is ever removed from ``output_path``.
    """
    source_path = Path(output_path)
    if not current_season or current_season.casefold() not in {name.casefold() for name in season_names}:
        raise CloudWorkbookError("The current season must occur in season_names")
    projection = cloud_projection_path(source_path)
    cache_path = projection.with_suffix(projection.suffix + ".cache.json")
    policy = {
        "version": _CACHE_VERSION,
        "seasons": sorted(set(season_names)),
        "current_season": current_season,
        "legacy_groups": {name: sorted(set(values)) for name, values in sorted((legacy_groups or {}).items())},
    }
    source_hash = _digest(source_path)
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        if (cache.get("source_sha256") == source_hash and cache.get("policy") == policy
                and projection.is_file() and cache.get("projection_sha256") == _digest(projection)):
            return projection
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    descriptor, temporary = tempfile.mkstemp(prefix=f".{projection.stem}-", suffix=".xlsx", dir=projection.parent)
    os.close(descriptor)
    temp_path = Path(temporary)
    try:
        with ZipFile(source_path) as source, ZipFile(temp_path, "w") as destination:
            _compact_workbook(
                source, destination, season_names=season_names,
                current_season=current_season, legacy_groups=legacy_groups or {},
            )
        if source_hash != _digest(source_path):
            raise CloudWorkbookError("The local workbook changed while preparing its upload copy; retry publishing")
        os.replace(temp_path, projection)
        cache_path.write_text(json.dumps({
            "source_sha256": source_hash, "policy": policy,
            "projection_sha256": _digest(projection),
        }, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    finally:
        temp_path.unlink(missing_ok=True)
    return projection
