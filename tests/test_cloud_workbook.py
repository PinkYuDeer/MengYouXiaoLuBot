from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import ColorScaleRule
from openpyxl.styles import PatternFill
from openpyxl.workbook.defined_name import DefinedName

from wechat_group_stats.cloud_workbook import (
    CloudWorkbookError,
    cloud_projection_path,
    prepare_cloud_workbook,
)


MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/package/2006/relationships"
DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _rewrite(path: Path, changes: dict[str, bytes]) -> None:
    replacement = path.with_suffix(".replacement.xlsx")
    with ZipFile(path) as source, ZipFile(replacement, "w") as target:
        for item in source.infolist():
            target.writestr(item, changes.get(item.filename, source.read(item.filename)))
        for name, data in changes.items():
            if name not in source.namelist():
                target.writestr(name, data)
    replacement.replace(path)


def _workbook(tmp_path: Path) -> Path:
    path = tmp_path / "发布源.xlsx"
    book = Workbook()
    book.active.title = "S4排行榜"
    for name in ["S4(10.9)", "S4(10.1-10.9-第1页)", "S3排行榜", "S3(9.20)", "29", "S2排行榜", "S2(7.10-7.30)"]:
        book.create_sheet(name)
    for sheet in book:
        sheet["A1"] = sheet.title
        sheet["A2"] = 14
        sheet["A2"].fill = PatternFill("solid", fgColor="123456")
        sheet["A2"].number_format = "0.0%"
        sheet.column_dimensions["A"].width = 20
        sheet.conditional_formatting.add("A2:A3", ColorScaleRule(
            start_type="min", start_color="C1DADA", mid_type="percentile", mid_value=50,
            mid_color="A1BABA", end_type="max", end_color="214545",
        ))
    book.save(path)
    return path


def _project(path: Path, **kwargs) -> Path:
    options = {"season_names": ["S2", "S3", "S4"], "current_season": "S4", "legacy_groups": {"S3": ["29"]}}
    options.update(kwargs)
    return prepare_cloud_workbook(path, **options)


def _patch_formula_cache(path: Path, sheet_number: int, values: dict[str, str]) -> None:
    part = f"xl/worksheets/sheet{sheet_number}.xml"
    with ZipFile(path) as archive:
        tree = ET.fromstring(archive.read(part))
    for cell in tree.iter(f"{{{MAIN}}}c"):
        if cell.get("r") in values:
            value = cell.find(f"{{{MAIN}}}v")
            if value is None:
                value = ET.SubElement(cell, f"{{{MAIN}}}v")
            value.text = values[cell.attrib["r"]]
    _rewrite(path, {part: ET.tostring(tree, encoding="utf-8", xml_declaration=True)})


def test_projection_removes_historical_details_keeps_local_and_styles(tmp_path):
    source = _workbook(tmp_path)
    before = source.read_bytes()
    result = _project(source)
    assert result == cloud_projection_path(source)
    assert source.read_bytes() == before
    with ZipFile(source) as full, ZipFile(result) as compact:
        assert "xl/worksheets/sheet5.xml" not in compact.namelist()
        assert "xl/worksheets/sheet6.xml" not in compact.namelist()
        assert "xl/worksheets/sheet8.xml" not in compact.namelist()
        assert compact.read("xl/styles.xml") == full.read("xl/styles.xml")
        assert compact.read("xl/worksheets/sheet1.xml") == full.read("xl/worksheets/sheet1.xml")
        types = ET.fromstring(compact.read("[Content_Types].xml"))
        assert not any(entry.get("PartName") == "/xl/worksheets/sheet5.xml" for entry in types)
    checked = load_workbook(result)
    try:
        assert checked.sheetnames == ["S4排行榜", "S4(10.9)", "S4(10.1-10.9-第1页)", "S3排行榜", "S2排行榜"]
        cell = checked["S4排行榜"]["A2"]
        assert cell.value == 14
        assert cell.fill.fgColor.rgb == "00123456"
        assert cell.number_format == "0.0%"
        assert len(checked["S4排行榜"].conditional_formatting) == 1
        assert checked["S4排行榜"].column_dimensions["A"].width == 20
    finally:
        checked.close()


def test_cache_reuses_identical_bytes_and_rebuilds_modified_projection(tmp_path):
    source = _workbook(tmp_path)
    result = _project(source)
    expected = result.read_bytes()
    stat = result.stat()
    assert _project(source).read_bytes() == expected
    assert result.stat().st_mtime_ns == stat.st_mtime_ns
    result.write_bytes(b"corrupt")
    assert _project(source).read_bytes() == expected
    book = load_workbook(source)
    book["S4排行榜"]["A2"] = 15
    book.save(source)
    book.close()
    assert _project(source).read_bytes() != expected


def test_season_and_group_policy_invalidates_cache(tmp_path):
    source = _workbook(tmp_path)
    result = _project(source)
    s4_digest = hashlib.sha256(result.read_bytes()).hexdigest()
    result = _project(source, current_season="S3")
    checked = load_workbook(result)
    try:
        assert "S3(9.20)" in checked.sheetnames
        assert "29" in checked.sheetnames
        assert "S4(10.9)" not in checked.sheetnames
    finally:
        checked.close()
    assert hashlib.sha256(result.read_bytes()).hexdigest() != s4_digest
    result = _project(source, legacy_groups={})
    checked = load_workbook(result)
    try:
        assert "29" in checked.sheetnames
    finally:
        checked.close()


def test_active_sheet_and_defined_name_indexes_remapped(tmp_path):
    source = _workbook(tmp_path)
    book = load_workbook(source)
    book.active = 7
    book.views[0].firstSheet = 4
    book.defined_names.add(DefinedName("Dropped", attr_text="'S3(9.20)'!$A$2"))
    book["S2排行榜"].defined_names.add(DefinedName("Retained", attr_text="'S2排行榜'!$A$2"))
    book["S3(9.20)"].defined_names.add(DefinedName("LocalDropped", attr_text="$A$2"))
    book.save(source)
    book.close()
    result = _project(source)
    with ZipFile(result) as archive:
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        names = workbook.find(f"{{{MAIN}}}definedNames")
        assert [(node.get("name"), node.get("localSheetId")) for node in names] == [("Retained", "4")]
        view = workbook.find(f"{{{MAIN}}}bookViews/{{{MAIN}}}workbookView")
        assert view.get("activeTab") == "4"
        assert view.get("firstSheet") == "4"
    checked = load_workbook(result)
    try:
        assert checked.active.title == "S2排行榜"
        assert "Dropped" not in checked.defined_names
        assert "Retained" in checked["S2排行榜"].defined_names
    finally:
        checked.close()


def test_historical_formula_freezes_only_with_cached_value(tmp_path):
    source = _workbook(tmp_path)
    book = load_workbook(source)
    book["S3排行榜"]["B2"] = "=SUM('S3(9.20)'!A2)"
    book["S3排行榜"]["C2"] = "=A2+1"
    book.save(source)
    book.close()
    with pytest.raises(CloudWorkbookError, match=r"S3排行榜!B2.*no valid cached result"):
        _project(source)
    assert not cloud_projection_path(source).exists()
    _patch_formula_cache(source, 4, {"B2": "17"})
    result = _project(source)
    checked = load_workbook(result)
    try:
        assert checked["S3排行榜"]["B2"].value == 17
        assert checked["S3排行榜"]["C2"].value == "=A2+1"
    finally:
        checked.close()


def test_shared_and_named_formulas_freeze_all_dependent_caches(tmp_path):
    source = _workbook(tmp_path)
    book = load_workbook(source)
    book.defined_names.add(DefinedName("OldData", attr_text="'S3(9.20)'!A2"))
    book.defined_names.add(DefinedName("OldTotal", attr_text="SUM(OldData)"))
    book["S3排行榜"]["B2"] = "=SUM(OldTotal)"
    book["S3排行榜"]["C2"] = "='S3(9.20)'!A2"
    book["S3排行榜"]["C3"] = "='S3(9.20)'!A3"
    book.save(source)
    book.close()
    _patch_formula_cache(source, 4, {"B2": "17", "C2": "18", "C3": "19"})
    with ZipFile(source) as archive:
        tree = ET.fromstring(archive.read("xl/worksheets/sheet4.xml"))
    for cell in tree.iter(f"{{{MAIN}}}c"):
        if cell.get("r") in {"C2", "C3"}:
            formula = cell.find(f"{{{MAIN}}}f")
            formula.set("t", "shared")
            formula.set("si", "0")
            if cell.get("r") == "C2":
                formula.set("ref", "C2:C3")
            else:
                formula.text = None
    _rewrite(source, {"xl/worksheets/sheet4.xml": ET.tostring(tree)})
    checked = load_workbook(_project(source))
    try:
        assert [checked["S3排行榜"][coordinate].value for coordinate in ["B2", "C2", "C3"]] == [17, 18, 19]
        assert "OldData" not in checked.defined_names
        assert "OldTotal" not in checked.defined_names
    finally:
        checked.close()


def test_deleted_sheet_exclusive_parts_removed_shared_parts_retained(tmp_path):
    source = _workbook(tmp_path)
    sheet_rels = lambda target: (
        f'<Relationships xmlns="{REL}"><Relationship Id="rId1" '
        f'Type="{DOC_REL}/drawing" Target="{target}"/></Relationships>'
    ).encode()
    with ZipFile(source) as archive:
        book_rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    ET.SubElement(book_rels, f"{{{REL}}}Relationship", {
        "Id": "rId99", "Type": f"{DOC_REL}/calcChain", "Target": "calcChain.xml",
    })
    _rewrite(source, {
        "xl/_rels/workbook.xml.rels": ET.tostring(book_rels),
        "xl/calcChain.xml": f'<calcChain xmlns="{MAIN}"/>'.encode(),
        "xl/worksheets/_rels/sheet5.xml.rels": sheet_rels("../drawings/deleted.xml"),
        "xl/drawings/deleted.xml": b"<drawing/>",
        "xl/drawings/_rels/deleted.xml.rels": sheet_rels("../media/shared.png"),
        "xl/worksheets/_rels/sheet1.xml.rels": sheet_rels("../media/shared.png"),
        "xl/media/shared.png": b"shared-image",
    })
    with ZipFile(_project(source)) as archive:
        assert "xl/calcChain.xml" not in archive.namelist()
        assert "xl/worksheets/_rels/sheet5.xml.rels" not in archive.namelist()
        assert "xl/drawings/deleted.xml" not in archive.namelist()
        assert "xl/drawings/_rels/deleted.xml.rels" not in archive.namelist()
        assert archive.read("xl/media/shared.png") == b"shared-image"
        assert b"calcChain" not in archive.read("xl/_rels/workbook.xml.rels")


def test_extension_namespace_preserved_when_formula_is_frozen(tmp_path):
    source = _workbook(tmp_path)
    book = load_workbook(source)
    book["S3排行榜"]["B2"] = "='S3(9.20)'!A2"
    book.save(source)
    book.close()
    _patch_formula_cache(source, 4, {"B2": "12"})
    with ZipFile(source) as archive:
        raw = archive.read("xl/worksheets/sheet4.xml")
    root_end = raw.index(b">", raw.index(b"?>") + 2)
    raw = raw[:root_end] + b' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" xmlns:x14ac="http://schemas.microsoft.com/office/spreadsheetml/2009/9/ac" mc:Ignorable="x14ac"' + raw[root_end:]
    _rewrite(source, {"xl/worksheets/sheet4.xml": raw})
    with ZipFile(_project(source)) as archive:
        projected = archive.read("xl/worksheets/sheet4.xml")
        ET.fromstring(projected)
        assert b"xmlns:x14ac=" in projected
        assert b'Ignorable="x14ac"' in projected


def test_no_historical_detail_keeps_complete_valid_package(tmp_path):
    source = _workbook(tmp_path)
    result = prepare_cloud_workbook(source, season_names=["S4"], current_season="S4")
    with ZipFile(source) as full, ZipFile(result) as compact:
        assert compact.namelist() == full.namelist()
        assert all(compact.read(name) == full.read(name) for name in full.namelist())


def test_unknown_current_season_is_rejected_without_output(tmp_path):
    source = _workbook(tmp_path)
    with pytest.raises(CloudWorkbookError, match="current season"):
        _project(source, current_season="typo")
    assert not cloud_projection_path(source).exists()


def test_same_sheet_archive_formula_without_cache_remains_unchanged(tmp_path):
    source = _workbook(tmp_path)
    book = load_workbook(source)
    book["S2排行榜"]["BA3"] = "=SUM(B3:AZ3)"
    book.save(source)
    book.close()
    result = _project(source)
    with ZipFile(source) as original, ZipFile(result) as compact:
        assert original.read("xl/worksheets/sheet7.xml") == compact.read("xl/worksheets/sheet7.xml")
    checked = load_workbook(result)
    try:
        assert checked["S2排行榜"]["BA3"].value == "=SUM(B3:AZ3)"
    finally:
        checked.close()


def test_three_dimensional_reference_cache_and_error_cache(tmp_path):
    source = _workbook(tmp_path)
    book = load_workbook(source)
    book["S4排行榜"]["B2"] = "=SUM('S3排行榜:S2排行榜'!A2)"
    book.save(source)
    book.close()
    _patch_formula_cache(source, 1, {"B2": "56"})
    checked = load_workbook(_project(source))
    try:
        assert checked["S4排行榜"]["B2"].value == 56
    finally:
        checked.close()
    with ZipFile(source) as archive:
        tree = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    for cell in tree.iter(f"{{{MAIN}}}c"):
        if cell.get("r") == "B2":
            cell.set("t", "e")
            cell.find(f"{{{MAIN}}}v").text = "#REF!"
    _rewrite(source, {"xl/worksheets/sheet1.xml": ET.tostring(tree)})
    previous_projection = cloud_projection_path(source).read_bytes()
    with pytest.raises(CloudWorkbookError, match=r"S4排行榜!B2.*no valid cached result"):
        _project(source)
    assert cloud_projection_path(source).read_bytes() == previous_projection
