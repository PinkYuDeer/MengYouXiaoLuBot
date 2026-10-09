import hashlib
from datetime import date
from unittest.mock import Mock

from openpyxl import Workbook, load_workbook

from wechat_group_stats import online_points, realtime


def test_cloud_copy_preserves_current_calendar_season_when_recomputing_history(tmp_path):
    source = tmp_path / "完整.xlsx"
    workbook = Workbook()
    workbook.active.title = "S4排行榜"
    for name in ("S4(10.9)", "S3排行榜", "S3(9.20)", "29"):
        workbook.create_sheet(name)
    workbook.save(source)
    seasons = (
        online_points.Season("S3", date(2026, 8, 3), date(2026, 9, 20), date(2026, 8, 31), ()),
        online_points.Season("S4", date(2026, 9, 21), date(2026, 10, 25), date(2026, 9, 21), ()),
    )
    cloud = online_points._cloud_publication_path(
        source, seasons, publication_day=date(2026, 10, 9), legacy_groups={"S3": ["29"]},
    )
    checked = load_workbook(cloud)
    try:
        assert checked.sheetnames == ["S4排行榜", "S4(10.9)", "S3排行榜"]
    finally:
        checked.close()
    complete = load_workbook(source)
    try:
        assert "S3(9.20)" in complete.sheetnames
        assert "29" in complete.sheetnames
    finally:
        complete.close()


def test_first_realtime_snapshot_uploads_compact_view_and_copies_full_data(tmp_path, monkeypatch):
    source = tmp_path / "完整.xlsx"
    output = tmp_path / "实时.xlsx"
    config = tmp_path / "config.json"
    workbook = Workbook()
    workbook.active.title = "S4排行榜"
    for name in ("S4(10.9)", "S3排行榜", "S3(9.20)"):
        workbook.create_sheet(name)
    workbook.save(source)
    before = source.read_bytes()
    seasons = [online_points.Season("S3", date(2026, 8, 3), date(2026, 9, 20), date(2026, 8, 31), ()),
               online_points.Season("S4", date(2026, 9, 21), date(2026, 10, 25), date(2026, 9, 21), ())]
    cloud = online_points._cloud_publication_path(source, seasons, publication_day=date(2026, 10, 9))
    digest = hashlib.sha1(cloud.read_bytes()).hexdigest()
    online_points._record_cloud_baseline(source, "official-url", digest, published_path=cloud)
    client = Mock()
    client.file_info.return_value = {"hash": {"sum": digest}, "name": "积分.xlsx"}
    client.upload_new.return_value = {"link_url": "realtime-url"}
    monkeypatch.setattr(online_points, "KdocsClient", lambda: client)
    monkeypatch.setattr(online_points, "_load_online_config", lambda _: ("official-url", source))
    monkeypatch.setattr(online_points, "load_seasons", lambda _: seasons)
    monkeypatch.setattr(realtime, "realtime_target", lambda _: ("", output))
    monkeypatch.setattr(realtime, "save_realtime_target", Mock())
    result = realtime.initialize_document(config)
    assert result == ("realtime-url", output, True)
    assert output.read_bytes() == before
    uploaded = client.upload_new.call_args.args[0]
    checked = load_workbook(uploaded)
    try:
        assert checked.sheetnames == ["S4排行榜", "S4(10.9)", "S3排行榜"]
    finally:
        checked.close()
