"""Portable, serial workbook orchestration; no PowerShell/Node/Docker needed."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from zipfile import ZIP_DEFLATED, ZipFile

from .linux_config import DEFAULT_CONFIG, ROOT, installed_service_account, load_runtime_environment, load_settings, write_json


# The per-room workbooks are derived entirely from the validated analysis
# snapshots.  Keep a small, private sidecar beside the generated files so a
# realtime publish can reuse a verified workbook when neither the analysis nor
# the workbook builder changed.  This is deliberately separate from the main
# online workbook state: these files have a different shape and lifecycle.
DETAIL_WORKBOOK_CACHE_SCHEMA_VERSION = 1


@contextlib.contextmanager
def publishing_lock(root: Path = ROOT, *, wait_seconds: float = 0) -> Iterator[None]:
    import fcntl
    path = root / ".runtime/linux/publishing.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as lock:
        deadline = time.monotonic() + max(0, wait_seconds)
        while True:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    raise RuntimeError("已有统计/发布正在运行，本次不并发执行") from error
                time.sleep(0.25)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def room_values(values: Sequence[str] | None) -> list[str]:
    return [part.strip() for value in values or [] for part in value.split(",") if part.strip()]


def _collector_epoch(status: Mapping[str, Any], connection: sqlite3.Connection) -> tuple[str, ...] | None:
    """Return stable restart markers, or ``None`` when they are unavailable.

    The collector's heartbeat changes continuously and is intentionally not an
    epoch.  A plugin/bot restart must invalidate realtime's short-lived
    source-to-mirror verification cache even if the new process becomes
    healthy within the cache interval.
    """
    runtime = status.get("runtime")
    runtime = runtime if isinstance(runtime, Mapping) else {}
    values: list[str] = []
    for key in ("started_at", "startedAt", "process_started_at"):
        value = runtime.get(key)
        if value not in (None, ""):
            values.append(f"runtime:{key}={value}")
            break
    for section_name in ("bot", "database"):
        section = status.get(section_name)
        section = section if isinstance(section, Mapping) else {}
        for key in ("started_at", "startedAt", "process_started_at"):
            value = section.get(key)
            if value not in (None, ""):
                values.append(f"{section_name}:{key}={value}")
                break
    try:
        row = connection.execute(
            "select value from collector_meta where key='collector_started_at'"
        ).fetchone()
    except sqlite3.Error:
        row = None
    if row and row[0] not in (None, ""):
        values.append(f"collector:{row[0]}")
    return tuple(values) if values else None


async def require_live_collector(call: Any = None, *, room_usernames: Sequence[str] | None = None,
                                 database_path: Path | None = None,
                                 verify_mirror: bool = True) -> tuple[str, ...] | None:
    from .notifications import mcp_call
    status = await (call or mcp_call)("get_runtime_status", {})
    database = status.get("database") or {}
    bot = status.get("bot") or {}
    plugins = status.get("plugins") or []
    if not bot.get("running") or not database.get("available") or not any(
        row.get("class") == "GroupStatsCollectorPlugin" for row in plugins
    ):
        raise RuntimeError("实时微信数据库/采集器未就绪；暂停定时上传，避免发布过期快照")
    from .collector_health import assert_fresh_workers, verify_collector_mirror
    from .rooms import load_room_table
    from .stats_cli import DEFAULT_DB, DEFAULT_ROOM_TABLE
    rooms = list(room_usernames) if room_usernames is not None else [
        row.room_username for row in load_room_table(DEFAULT_ROOM_TABLE)]
    target_database = database_path or DEFAULT_DB
    if verify_mirror:
        await verify_collector_mirror(call or mcp_call, status, target_database, rooms)
        with contextlib.closing(sqlite3.connect(
            target_database.resolve().as_uri() + '?mode=ro', uri=True
        )) as connection:
            return _collector_epoch(status, connection)
    # A realtime event is itself observed from the collector SQLite database,
    # so an expensive five-room MCP mirror scan before every coalesced upload
    # is redundant. Keep the same fail-closed bot/database/heartbeat checks on
    # every run; the caller schedules a full mirror comparison periodically.
    with contextlib.closing(sqlite3.connect(
        target_database.resolve().as_uri() + '?mode=ro', uri=True
    )) as connection:
        assert_fresh_workers(status, connection, time.time())
        return _collector_epoch(status, connection)


def archive_outputs(directory: Path, day: str, main_outputs: Sequence[Path]) -> Path | None:
    paths = [*main_outputs, *(path.with_suffix(".state.json") for path in main_outputs),
             *directory.glob(f"points-*-{day}.xlsx"), directory / f"异常清单-{day}.json",
             directory / f"异常附件-{day}.zip"]
    paths = list(dict.fromkeys(path.resolve() for path in paths if path.is_file() and not path.is_symlink()))
    if not paths:
        return None
    history = directory / "history"
    history.mkdir(parents=True, exist_ok=True)
    target = history / f"{day}.zip"
    batch = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    with ZipFile(target, "a", compression=ZIP_DEFLATED) as archive:
        for index, path in enumerate(paths):
            archive.write(path, f"{batch}/{index:02d}-{path.name}")
    print(f"Archived {len(paths)} existing file(s): {target}", flush=True)
    return target


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _stable_json_digest(value: Any) -> str | None:
    """Return a deterministic digest, or disable caching for unfamiliar input."""
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(encoded).hexdigest()


def _detail_cache_path(directory: Path, label: str) -> Path:
    return directory / f".points-detail-cache-{label}.json"


def _load_detail_cache(path: Path) -> dict[str, Any]:
    """Treat an absent or malformed cache as a cache miss, never as an error."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        value = None
    if not isinstance(value, dict) or value.get("schema_version") != DETAIL_WORKBOOK_CACHE_SCHEMA_VERSION:
        return {"schema_version": DETAIL_WORKBOOK_CACHE_SCHEMA_VERSION, "artifacts": {}}
    artifacts = value.get("artifacts")
    return {
        "schema_version": DETAIL_WORKBOOK_CACHE_SCHEMA_VERSION,
        "artifacts": artifacts if isinstance(artifacts, dict) else {},
    }


def _detail_builder_fingerprint() -> dict[str, str] | None:
    """Include the concrete Excel renderer in cache identity, not just data."""
    builder = Path(__file__).with_name("workbook_cli.py")
    try:
        from importlib.metadata import PackageNotFoundError, version

        try:
            openpyxl_version = version("openpyxl")
        except PackageNotFoundError:
            openpyxl_version = "missing"
        return {
            "workbook_cli_sha256": _sha256_file(builder),
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "openpyxl": openpyxl_version,
        }
    except OSError:
        # A failed fingerprint must never make us trust an old workbook.
        return None


def _detail_cache_input(
    *,
    kind: str,
    output: Path,
    label: str,
    trust: bool,
    builder: Mapping[str, str],
    analysis_digests: Sequence[str],
    room_username: str | None = None,
    room_short_name: str | None = None,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "output": output.name,
        "label": label,
        "trust": bool(trust),
        "builder": dict(builder),
        "analysis_digests": list(analysis_digests),
        "room_username": room_username,
        "room_short_name": room_short_name,
    }


def _cached_detail_output(
    cache: Mapping[str, Any], *, key: str, input_value: Mapping[str, Any], output: Path,
) -> bool:
    """A cache hit must prove the exact verified file still exists unchanged."""
    artifact = cache.get("artifacts", {}).get(key)
    if not isinstance(artifact, dict) or artifact.get("input") != dict(input_value):
        return False
    expected = artifact.get("output")
    if not isinstance(expected, dict) or not output.is_file():
        return False
    try:
        if output.stat().st_size != expected.get("size"):
            return False
        digest = _sha256_file(output)
    except OSError:
        return False
    return digest == expected.get("sha256")


def _remember_detail_output(
    cache: dict[str, Any], *, key: str, input_value: Mapping[str, Any], output: Path,
) -> None:
    cache.setdefault("artifacts", {})[key] = {
        "input": dict(input_value),
        "output": {"size": output.stat().st_size, "sha256": _sha256_file(output)},
    }


def export_workbooks(*, rooms: Sequence[str], day: str | None, trust: bool,
                     directory: Path, start: str | None = None, end: str | None = None,
                     audit: dict[str, Any] | None = None,
                     precomputed_results: Sequence[Mapping[str, Any]] | None = None) -> list[Path]:
    from .online_points import DEFAULT_ROOMS, _select_rooms
    from .rooms import load_room_table
    selected = _select_rooms(load_room_table(DEFAULT_ROOMS), rooms)
    if not selected:
        raise ValueError("群组简称表中没有可导出的群")
    label = day or ("custom-range" if start else "all-history")
    directory.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []

    def record_audit(room: Any, snapshot: Mapping[str, Any]) -> None:
        if audit is None:
            return
        from .captain_points import _collect_anomalies
        from .notifications import registration_summary

        audit['registration']['rooms'].append({
            'room': room.label, **registration_summary(snapshot)})
        audit['anomalies'].extend(_collect_anomalies(
            [snapshot], datetime.strptime(str(day), '%Y-%m-%d').date()))

    if precomputed_results is not None:
        if day is None or start is not None or end is not None:
            raise ValueError("预计算分析快照仅支持按单日导出")
        from .workbook_cli import (
            _save_and_verify,
            assert_analysis_contract,
            build_combined_workbook,
            build_room_workbook,
        )

        results_by_room: dict[str, Mapping[str, Any]] = {}
        for result in precomputed_results:
            checked = assert_analysis_contract(result)
            room_username = str(checked['room_username'])
            if room_username in results_by_room:
                raise ValueError(f"预计算分析快照包含重复群：{room_username}")
            results_by_room[room_username] = checked
        selected_usernames = {room.room_username for room in selected}
        if set(results_by_room) != selected_usernames:
            missing = sorted(selected_usernames - set(results_by_room))
            unexpected = sorted(set(results_by_room) - selected_usernames)
            raise ValueError(
                "预计算分析快照与导出群不一致："
                f"缺少 {','.join(missing) or '无'}；多出 {','.join(unexpected) or '无'}"
            )

        builder_fingerprint = _detail_builder_fingerprint()
        cache_path = _detail_cache_path(directory, label)
        cache = _load_detail_cache(cache_path)
        cache_dirty = False
        if builder_fingerprint is None:
            print("[明细] 无法读取工作簿生成器指纹，本次不使用明细缓存。", flush=True)

        ordered_results: list[Mapping[str, Any]] = []
        ordered_digests: list[str] = []
        for index, room in enumerate(selected, 1):
            snapshot = results_by_room[room.room_username]
            ordered_results.append(snapshot)
            print(f"[明细 {index}/{len(selected)}] 复用积分主表分析：{room.label}", flush=True)
            record_audit(room, snapshot)
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", room.short_name)
            output = directory / f"points-{safe}-{label}.xlsx"
            expected = [
                "概览", "全部消息", "车次表", "名次表", "积分表", "待确认",
                *(["自动确认"] if snapshot['trust_context'] else []),
                "使用到的别名记录",
            ]
            snapshot_digest = _stable_json_digest(snapshot)
            if snapshot_digest is not None:
                ordered_digests.append(snapshot_digest)
            cache_input = (
                _detail_cache_input(
                    kind="room",
                    output=output,
                    label=label,
                    trust=trust,
                    builder=builder_fingerprint,
                    analysis_digests=[snapshot_digest],
                    room_username=room.room_username,
                    room_short_name=room.short_name,
                )
                if builder_fingerprint is not None and snapshot_digest is not None
                else None
            )
            cache_key = f"room:{room.room_username}"
            if cache_input is not None and _cached_detail_output(
                cache, key=cache_key, input_value=cache_input, output=output,
            ):
                print(f"[明细 {index}/{len(selected)}] 分析和样式未变，复用 {output.name}", flush=True)
            else:
                workbook = build_room_workbook(snapshot)
                try:
                    _save_and_verify(workbook, output, expected)
                finally:
                    workbook.close()
                if cache_input is not None:
                    _remember_detail_output(cache, key=cache_key, input_value=cache_input, output=output)
                    cache_dirty = True
            outputs.append(output)
            if audit is not None:
                audit['generated_files'].append(str(output.resolve()))

        if not rooms or len(selected) > 1:
            output = directory / f"points-all-rooms-{label}.xlsx"
            cache_input = (
                _detail_cache_input(
                    kind="combined",
                    output=output,
                    label=label,
                    trust=trust,
                    builder=builder_fingerprint,
                    analysis_digests=ordered_digests,
                )
                if builder_fingerprint is not None and len(ordered_digests) == len(ordered_results)
                else None
            )
            cache_key = "combined:" + ",".join(room.room_username for room in selected)
            if cache_input is not None and _cached_detail_output(
                cache, key=cache_key, input_value=cache_input, output=output,
            ):
                print("[明细 汇总] 分析和样式未变，复用跨群汇总。", flush=True)
            else:
                print("[明细 汇总] 复用积分主表分析生成跨群汇总...", flush=True)
                workbook = build_combined_workbook(ordered_results)
                try:
                    _save_and_verify(workbook, output, ["名次汇总", "积分汇总"])
                finally:
                    workbook.close()
                if cache_input is not None:
                    _remember_detail_output(cache, key=cache_key, input_value=cache_input, output=output)
                    cache_dirty = True
            outputs.append(output)
            if audit is not None:
                audit['generated_files'].append(str(output.resolve()))
        if cache_dirty:
            try:
                write_json(cache_path, cache)
            except OSError:
                # A successful workbook must remain publishable even when the
                # optional performance cache cannot be persisted.
                print("[明细] 工作簿缓存未保存；下次将重新生成明细。", flush=True)
        if audit is not None:
            audit['registration']['complete'] = True
        return outputs

    with tempfile.TemporaryDirectory(prefix="wechat-analysis-") as temp:
        analyses: list[Path] = []
        for index, room in enumerate(selected, 1):
            analysis = Path(temp) / f"analysis-{index}.json"
            args = [sys.executable, "-m", "wechat_group_stats.stats_cli", "points",
                    room.room_username, "--json-output", str(analysis), "--progress"]
            if day:
                args.extend(["--date", day])
            if start:
                args.extend(["--start", start, "--end", str(end)])
            if trust:
                args.append("--trust")
            print(f"[明细 {index}/{len(selected)}] 分析 {room.label}", flush=True)
            subprocess.run(args, cwd=ROOT, stdout=subprocess.DEVNULL, check=True)
            if audit is not None:
                from .workbook_cli import assert_analysis_contract
                snapshot = assert_analysis_contract(
                    json.loads(analysis.read_text(encoding='utf-8')))
                record_audit(room, snapshot)
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", room.short_name)
            output = directory / f"points-{safe}-{label}.xlsx"
            subprocess.run([sys.executable, "-m", "wechat_group_stats.workbook_cli", "room",
                            str(analysis), str(output)], cwd=ROOT, stdout=subprocess.DEVNULL, check=True)
            outputs.append(output)
            if audit is not None:
                audit['generated_files'].append(str(output.resolve()))
            analyses.append(analysis)
        # Explicit multiple rooms receive a useful combined workbook too.
        if not rooms or len(selected) > 1:
            output = directory / f"points-all-rooms-{label}.xlsx"
            subprocess.run([sys.executable, "-m", "wechat_group_stats.workbook_cli", "combined",
                            str(output), *(str(path) for path in analyses)],
                           cwd=ROOT, stdout=subprocess.DEVNULL, check=True)
            outputs.append(output)
            if audit is not None:
                audit['generated_files'].append(str(output.resolve()))
    if audit is not None:
        audit['registration']['complete'] = True
    return outputs


def export_member_changes_workbook(*, rooms: Sequence[str], output: Path,
                                   database: Path | None = None,
                                   room_table: Path | None = None) -> Path:
    """Generate a member-change workbook, reusing an unchanged roster snapshot.

    The member collector updates liveness timestamps on every refresh.  The
    sidecar fingerprint intentionally tracks only state which appears in this
    report, so routine polling does not repeatedly load/save the same xlsx.
    """
    from .member_changes import (
        MEMBER_WORKBOOK_CACHE_SCHEMA_VERSION,
        member_change_input_fingerprint,
        member_workbook_cache_matches,
        member_workbook_output_signature,
        member_workbook_state_path,
        read_member_workbook_state,
    )
    from .online_points import DEFAULT_ROOMS, _select_rooms
    from .rooms import load_room_table
    from .stats_cli import DEFAULT_DB, connect

    database_path = (database or DEFAULT_DB).resolve()
    room_table_path = (room_table or DEFAULT_ROOMS).resolve()
    selected = _select_rooms(load_room_table(room_table_path), rooms)
    if not selected:
        raise ValueError("群组简称表中没有可统计的群")
    state_path = member_workbook_state_path(output)
    with contextlib.closing(connect(database_path)) as connection:
        input_fingerprint = member_change_input_fingerprint(connection, selected)
    state = read_member_workbook_state(state_path)
    if member_workbook_cache_matches(output, state, input_fingerprint):
        print("成员变动：成员名单与群配置未变化，复用现有工作簿。", flush=True)
        return output

    print("成员变动：成员名单或群配置有变化，生成工作簿。", flush=True)
    command = [
        sys.executable,
        "-m",
        "wechat_group_stats.member_changes",
        "--output",
        str(output),
        "--database",
        str(database_path),
        "--rooms",
        str(room_table_path),
    ]
    for room in rooms:
        command.extend(["--room", room])
    environment = os.environ.copy()
    source_root = str(Path(__file__).resolve().parents[1])
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (source_root, environment.get("PYTHONPATH", "")) if part
    )
    subprocess.run(
        command,
        cwd=ROOT,
        env=environment,
        stdout=subprocess.DEVNULL,
        check=True,
    )
    if not output.is_file() or output.stat().st_size <= 0:
        raise RuntimeError("成员变动工作簿未生成")
    # Re-read after the isolated export.  If a collector refresh crossed the
    # process boundary, a later publish conservatively regenerates instead of
    # incorrectly treating this workbook as the latest snapshot.
    with contextlib.closing(connect(database_path)) as connection:
        completed_fingerprint = member_change_input_fingerprint(connection, selected)
    write_json(
        state_path,
        {
            "schema": MEMBER_WORKBOOK_CACHE_SCHEMA_VERSION,
            "input_fingerprint": completed_fingerprint,
            "output_signature": member_workbook_output_signature(output),
        },
    )
    return output


def publish(args: argparse.Namespace, settings: dict[str, Any]) -> dict[str, Any]:
    from . import captain_points, doubles_points, online_points
    from .notifications import build_notice_archive, notice_text, notify_anomalies
    schedule = settings["schedule"]
    if args.scheduled and not schedule["enabled"]:
        print("定时发布未启用，本次跳过。", flush=True)
        return {"skipped": True}
    trust = args.trust if args.trust is not None else (schedule["trust"] if args.scheduled else False)
    local_only = args.local_only or (args.scheduled and not schedule["upload"])
    rooms = room_values(args.room if args.room is not None else (schedule["rooms"] if args.scheduled else []))
    day = args.date or (datetime.now(online_points.TIMEZONE).date() - timedelta(days=1)).isoformat()
    # Validate the day/season and room selection before touching existing files.
    target_day = online_points._parse_date(day, "--date")
    seasons = online_points.load_seasons(online_points.DEFAULT_SEASONS)
    if not any(season.start <= target_day <= season.end for season in seasons):
        if args.scheduled:
            print(f"{day} 不在赛季时间表中，本次定时任务跳过。", flush=True)
            return {"skipped": True, "date": day}
        raise ValueError(f"{day} 不在配置赛季中")
    selected = online_points._select_rooms(online_points.load_room_table(online_points.DEFAULT_ROOMS), rooms)
    if not selected:
        raise ValueError("没有可发布的群")
    single_selected = [room for room in selected if getattr(room, "mode", "single") == "single"]
    doubles_selected = [room for room in selected if getattr(room, "mode", "single") == "doubles"]
    points_url = ""
    captain_url = ""
    points_output: Path | None = None
    captain_output: Path | None = None
    if single_selected:
        points_url, points_output = online_points._load_online_config(
            online_points.DEFAULT_ONLINE_CONFIG
        )
    if selected:
        captain_url, captain_output = online_points._load_captain_config(
            online_points.DEFAULT_ONLINE_CONFIG
        )
    doubles_url = ""
    doubles_output: Path | None = None
    doubles_name = ""
    if doubles_selected:
        doubles_url, doubles_output, _doubles_start, doubles_name = doubles_points._load_config(
            online_points.DEFAULT_ONLINE_CONFIG
        )
    directory = ROOT / "outputs/online"
    directory.mkdir(parents=True, exist_ok=True)
    member_output = directory / "微信群成员变动.xlsx"
    archive_outputs(
        directory,
        day,
        [
            *([points_output.resolve()] if points_output is not None else []),
            *([captain_output.resolve()] if captain_output is not None else []),
            member_output.resolve(),
            *([doubles_output.resolve()] if doubles_output is not None else []),
        ],
    )
    print(f"Linux 积分发布：{day} / {'Trust' if trust else 'Strict'} / {'仅本地' if local_only else '直接上传'}", flush=True)
    if single_selected:
        print(f"  积分：{points_output} → {points_url}", flush=True)
    if selected:
        print(f"  车夫：{captain_output} → {captain_url or '首次新建'}", flush=True)
    if doubles_output is not None:
        print(f"  双打：{doubles_output} → {doubles_url or '首次新建测试文档'}", flush=True)
    common = ["--date", day, "--local-only"]
    if not local_only:
        # Generate and verify every local artifact before any upload, while
        # still requiring the cloud document as the cross-machine baseline.
        common.append("--require-cloud-baseline")
    # The ordinary points workbook only accepts single-mode rooms.  Canonicalize
    # explicit values through the already-validated table so a mixed
    # `--room 2 --room 3` request remains valid.
    for room in (single_selected if rooms else ()):
        common.extend(["--room", room.short_name])
    if trust:
        common.append("--trust")
    captain_common = ["--date", day, "--local-only"]
    if not local_only:
        captain_common.append("--require-cloud-baseline")
    # The shared captain workbook always covers every configured scoring room;
    # a per-room request must not overwrite its daily total with a subset.
    if trust:
        captain_common.append("--trust")
    report: dict[str, Any] = {"date": day, "local_only": local_only, "trust": trust,
                               "anomalies": [], "uploads": {}, "error": None,
                               'registration': {'rooms': [], 'complete': False}, 'generated_files': []}
    failure: Exception | None = None
    try:
        report["stage"] = "实时采集检查"
        if not local_only:
            asyncio.run(require_live_collector(room_usernames=[room.room_username for room in selected]))
            print('采集核对通过：线程心跳正常，所选群最新消息已入库。', flush=True)
        # Finish and verify ALL local artifacts before any cloud write.
        precomputed_day_results: list[Mapping[str, Any]] = []

        def capture_day_results(refresh_day: Any, results: Sequence[Mapping[str, Any]]) -> None:
            if refresh_day == target_day:
                precomputed_day_results[:] = list(results)

        reusable_results: Sequence[Mapping[str, Any]] | None = None
        if single_selected:
            report["stage"] = "积分工作簿生成"
            report["points"] = online_points.run(
                online_points.parser().parse_args(common),
                day_result_callback=capture_day_results,
            )
            report['generated_files'].append(str(Path(report['points']['output']).resolve()))
            points_state = Path(report['points']['output']).with_suffix('.state.json')
            if points_state.is_file():
                report['generated_files'].append(str(points_state.resolve()))
            gc.collect()
        if single_selected and {str(result.get('room_username') or '') for result in precomputed_day_results} == {
            room.room_username for room in selected
        } and len(precomputed_day_results) == len(selected):
            reusable_results = tuple(precomputed_day_results)
            print(
                f"复用积分主表本次 {len(reusable_results)} 个群的分析快照，"
                "不再重复分析明细和车夫表。",
                flush=True,
            )
        elif not single_selected:
            print("所选群均为双打：跳过单打积分表；车夫表仍统计本次双打车次。", flush=True)
        else:
            print("本次没有可复用的自动日分析快照；明细和车夫表将各自分析。", flush=True)
        report["stage"] = "分群明细生成"
        report["details"] = [str(path) for path in export_workbooks(
            rooms=rooms,
            day=day,
            trust=trust,
            directory=directory,
            audit=report,
            precomputed_results=reusable_results,
        )]
        gc.collect()
        report["stage"] = "成员变动工作簿生成"
        export_member_changes_workbook(rooms=rooms, output=member_output)
        report["member_changes"] = str(member_output.resolve())
        report["generated_files"].append(str(member_output.resolve()))
        gc.collect()
        if selected:
            report["stage"] = "车夫工作簿生成"
            report["captains"] = captain_points.run(
                captain_points.parser().parse_args(captain_common),
                precomputed_day_results=reusable_results,
                # The main points calculation has already completed the stronger
                # day-wide recall reconciliation above. Repeating it here adds a
                # second network round-trip without changing the captain results.
                reconcile=reusable_results is None,
            )
            report['generated_files'].append(str(Path(report['captains']['output']).resolve()))
            report["anomalies"] = list({(row['type'], row['location'], row['detail']): row for row in
                                        [*report['anomalies'], *report['captains']['anomalies']]}.values())
            gc.collect()
        if doubles_output is not None:
            report["stage"] = "双打积分工作簿生成"
            doubles_arguments = [
                "--date", day,
                "--database", str(online_points.DEFAULT_DB),
                "--online-config", str(online_points.DEFAULT_ONLINE_CONFIG),
                "--local-only",
            ]
            if trust:
                doubles_arguments.append("--trust")
            report["doubles"] = doubles_points.run(
                doubles_points.parser().parse_args(doubles_arguments),
            )
            report["generated_files"].append(
                str(Path(report["doubles"]["output"]).resolve())
            )
            gc.collect()
        if not local_only:
            report['stage'] = '上传前采集复核'
            # A full source-to-mirror comparison already ran before local
            # workbooks were built.  Repeating the five-room UI scan here
            # makes each publish wait on the same expensive data twice without
            # changing what is uploaded.  Retain the fail-closed runtime and
            # collector-heartbeat check immediately before cloud replacement.
            asyncio.run(require_live_collector(
                room_usernames=[room.room_username for room in selected],
                verify_mirror=False,
            ))
            report["stage"] = "密钥链检查（未解锁时请先运行 unlock-keyring）"
            from .linux_service import keyring_unlocked, session_environment
            if not keyring_unlocked(session_environment()):
                raise RuntimeError("系统密钥链未解锁；请执行 bash tools/linux/run.sh unlock-keyring")
            client = online_points.KdocsClient()
            # Check existing targets/permissions before the first replacement.
            report["stage"] = "云端文档权限检查"
            point_info = client.file_info(points_url) if "points" in report else None
            captain_info = client.file_info(captain_url) if "captains" in report and captain_url else None
            doubles_info = client.file_info(doubles_url) if doubles_url else None
            targets = [
                *(
                    [("points", points_output, point_info)]
                    if "points" in report
                    else []
                ),
                *(
                    [("captains", captain_output, captain_info)]
                    if "captains" in report
                    else []
                ),
                *(
                    [("doubles", doubles_output, doubles_info)]
                    if doubles_output is not None
                    else []
                ),
            ]
            for name, path, info in targets:
                report["stage"] = "积分文档上传" if name == "points" else "车夫文档上传"
                if name == "doubles":
                    report["stage"] = "双打积分文档上传"
                cloud_path = Path(report[name]["cloud_output"])
                digest = hashlib.sha1(cloud_path.read_bytes()).hexdigest()
                target_url = (
                    points_url if name == "points"
                    else captain_url if name == "captains"
                    else doubles_url
                )
                if info is None:
                    created = client.upload_new(
                        cloud_path,
                        name=(
                            doubles_name
                            if name == "doubles"
                            else "炉石萌友小酒馆【开车统计】.xlsx"
                        ),
                    )
                    target_url = str(created["link_url"])
                    if name == "captains":
                        captain_points._save_config_url(
                            online_points.DEFAULT_ONLINE_CONFIG, target_url,
                        )
                    elif name == "doubles":
                        doubles_points._save_url(
                            online_points.DEFAULT_ONLINE_CONFIG, target_url,
                        )
                    report["uploads"][name] = "created"
                else:
                    if not args.force and digest == str((info.get("hash") or {}).get("sum", "")).lower():
                        report["uploads"][name] = "unchanged"
                    else:
                        report["uploads"][name] = "attempting"
                        client.replace(info, cloud_path)
                        report["uploads"][name] = "uploaded"
                # The local-only generators intentionally do not declare a
                # cloud baseline.  Only after this final replacement/hash
                # comparison can a later cross-machine run skip downloading
                # each historical daily sheet.
                online_points._record_cloud_baseline(path, target_url, digest, published_path=cloud_path)
            print(f"{len(targets)} 份在线文档已校验完成。", flush=True)
        report["stage"] = "完成"
    except Exception as error:
        failure = error
        # Do not relay exception bodies: third-party errors may contain secrets.
        report["error"] = type(error).__name__
        report["anomalies"].append({"type": "发布失败", "location": day,
                                     "detail": f"{report['stage']}失败（{type(error).__name__}）；请检查本机日志和两份在线文档状态。"})
    manifest = directory / f"异常清单-{day}.json"
    report['generated_files'].append(str(manifest.resolve()))
    write_json(manifest, report)
    try:
        attachment = None
        if report['anomalies']:
            attachment = directory / f'异常附件-{day}.zip'
            report['attachment'] = str(attachment)
            write_json(manifest, report)
            attachment = build_notice_archive([Path(path) for path in report['generated_files']],
                                              attachment, ROOT / 'outputs')
            print(notice_text(day, report['anomalies'], settings['notifications']['max_items'],
                              registration=report['registration'], attachment=attachment.name), flush=True)
            print(f'异常附件：{attachment}（{len(report["generated_files"])} 个本次输出文件）', flush=True)
        report["notification"] = asyncio.run(notify_anomalies(
            day, report["anomalies"], settings["notifications"],
            ROOT / "data/linux/notification-attempts.json", execute=not local_only and not args.no_notify,
            registration=report['registration'], attachment=attachment))
        print(f"异常通知：{report['notification']}", flush=True)
    except Exception as error:
        report["notification"] = f"failed:{type(error).__name__}"
        if failure is None:
            failure = error
        print("异常打包/通知未成功；不会自动重发结果不明的消息或附件。请检查输出文件、群聊和微信登录。", flush=True)
    write_json(manifest, report)
    captain_points._print_anomalies(report["anomalies"])
    if failure:
        raise RuntimeError(f"发布流程未全部成功（{type(failure).__name__}），请查本地异常清单") from failure
    return report


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("command", choices=["publish", "export"])
    root.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    root.add_argument("--date", "-Date")
    root.add_argument("--room", "-Room", nargs="+", action="extend")
    modes = root.add_mutually_exclusive_group()
    modes.add_argument("--trust", "-Trust", action="store_true", default=None)
    modes.add_argument("--strict", action="store_false", dest="trust")
    root.add_argument("--local-only", "-LocalOnly", action="store_true")
    root.add_argument("--no-notify", action="store_true", help="Upload verification without sending WeChat notices")
    root.add_argument("--force", "-Force", action="store_true")
    root.add_argument("--scheduled", action="store_true")
    root.add_argument("--start", "-Start")
    root.add_argument("--end", "-End")
    root.add_argument("--watch-seconds", "-WatchSeconds", type=float, default=0)
    root.add_argument("--output-directory", type=Path, default=ROOT / "outputs/points")
    return root


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args()
    if sys.platform == "linux" and os.getuid() == 0:
        account = installed_service_account()
        os.execvp("runuser", ["runuser", "-u", account.pw_name, "--", "env",
                              "PYTHONPATH=" + str(ROOT / "src"), sys.executable,
                              "-m", "wechat_group_stats.linux_pipeline", *sys.argv[1:]])
    load_runtime_environment()
    if bool(args.start) != bool(args.end) or (args.date and args.start):
        raise SystemExit("--start/--end 须成对使用，且不能与 --date 同用")
    if args.command == "publish" and (args.start or args.watch_seconds):
        raise SystemExit("发布按日期运行；区间和 watch 参数仅用于 export")
    os.chdir(ROOT)
    try:
        with publishing_lock(wait_seconds=900 if args.scheduled else 0):
            if args.command == "publish":
                publish(args, load_settings(args.config))
            else:
                while True:
                    export_workbooks(rooms=room_values(args.room), day=args.date, trust=bool(args.trust),
                                     directory=args.output_directory, start=args.start, end=args.end)
                    if args.watch_seconds <= 0:
                        break
                    time.sleep(max(5, args.watch_seconds))
    except KeyboardInterrupt:
        print("已取消；如在上传或通知阶段中断，请核对实际结果。", file=sys.stderr)
        raise SystemExit(130) from None
    except Exception as error:
        # Deliberately avoid a traceback/third-party payload in unattended logs.
        print(f"Linux pipeline failed: {type(error).__name__}. 请查本地异常清单。", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
