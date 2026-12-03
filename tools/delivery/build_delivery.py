"""Build a credential-free Windows delivery ZIP from an explicit allowlist."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[2]
PACKAGE_ROOT = "wechat-points"
# Never traverse data/, outputs/, lib/kdocs/, or the workspace recursively. Newly
# added runtime inputs must be reviewed and explicitly added here.
README_SOURCE = "docs/operations/windows-delivery.md"
FILES = (
    ".dockerignore",
    ".env.example",
    ".gitignore",
    "LICENSE",
    "COPYING",
    "tools/windows/01-setup.cmd",
    "tools/windows/02-start-login.cmd",
    "tools/windows/03-export-all.cmd",
    "tools/windows/04-stop.cmd",
    "tools/windows/05-publish-online.cmd",
    "compose.yaml",
    "pyproject.toml",
    "uv.lock",
    "config/积分别名表.csv",
    "config/群组简称表.csv",
    "config/赛季时间表.csv",
    "config/在线积分表.json",
    "config/奖惩表.csv",
    "data/历史积分ID确认表.csv",
    "data/赛季历史积分基线.csv",
    "data/炉石萌友小酒馆【内战积分表】.xlsx",
    "deploy/docker/wechat-ai.Dockerfile",
    "deploy/docker/patch_default_config.py",
    # The installer reads the CLI version from SKILL.md; no login is stored here.
    "lib/kdocs/SKILL.md",
    "lib/kdocs/scripts/setup.ps1",
    "src/plugins/group-stats-plugin/pyproject.toml",
    "src/plugins/group-stats-plugin/LICENSE",
    "src/plugins/group-stats-plugin/COPYING",
    "src/plugins/group-stats-plugin/src/wechat_group_stats_plugin/__init__.py",
    "src/plugins/group-stats-plugin/src/wechat_group_stats_plugin/backfill.py",
    "src/plugins/group-stats-plugin/src/wechat_group_stats_plugin/plugin.py",
    "src/plugins/group-stats-plugin/src/wechat_group_stats_plugin/member_query.py",
    "src/plugins/group-stats-plugin/src/wechat_group_stats_plugin/revoke.py",
    "src/plugins/group-stats-plugin/src/wechat_group_stats_plugin/store.py",
    "tools/windows/setup_delivery.ps1",
    "tools/windows/start_collector.ps1",
    "tools/windows/stop_collector.ps1",
    "tools/windows/export_points_excel.ps1",
    "tools/windows/publish_points_online.ps1",
    "tools/windows/export_member_changes.ps1",
    "src/wechat_group_stats/__init__.py",
    "src/wechat_group_stats/cli.py",
    "src/wechat_group_stats/cloud_workbook.py",
    "src/wechat_group_stats/stats_cli.py",
    "src/wechat_group_stats/online_config.py",
    "src/wechat_group_stats/recall_sync.py",
    "src/wechat_group_stats/rooms.py",
    "src/wechat_group_stats/points.py",
    "src/wechat_group_stats/workbook_cli.py",
    "src/wechat_group_stats/online_points.py",
    "src/wechat_group_stats/captain_points.py",
    "src/wechat_group_stats/member_changes.py",
)


def build(root: Path, output: Path) -> int:
    root = root.resolve(strict=True)
    sources = [(name, name) for name in FILES]
    # README.md is also required by pyproject.toml during uv sync.
    sources.append((README_SOURCE, "README.md"))
    payloads: dict[str, bytes] = {}
    for relative, destination in sources:
        source = root / relative
        resolved = source.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise ValueError(f"Delivery input escapes the project: {relative}")
        for component in (source, *source.parents):
            if component == root:
                break
            if component.is_symlink() or component.is_junction():
                raise ValueError(f"Delivery input is a link: {relative}")
        if not source.is_file():
            raise ValueError(f"Not a delivery file: {relative}")
        payloads[destination] = source.read_bytes()

    manifest = {
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "files": {
            name: hashlib.sha256(content).hexdigest()
            for name, content in sorted(payloads.items())
        },
    }
    payloads["MANIFEST.json"] = (
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation preserves earlier delivery archives, even if named alike.
    with output.open("xb") as stream:
        with ZipFile(stream, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
            for name, content in sorted(payloads.items()):
                archive.writestr(f"{PACKAGE_ROOT}/{name}", content)

    with ZipFile(output) as archive:
        if archive.testzip() is not None:
            raise ValueError("Delivery ZIP failed its CRC check")
        expected = {f"{PACKAGE_ROOT}/{name}" for name in payloads}
        if set(archive.namelist()) != expected:
            raise ValueError("Delivery ZIP contains unexpected files")
        for name, content in payloads.items():
            if archive.read(f"{PACKAGE_ROOT}/{name}") != content:
                raise ValueError(f"Delivery ZIP content mismatch: {name}")
    return len(payloads)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    output = args.output or (
        ROOT / "outputs" / "delivery" / f"炉石萌友小酒馆积分工具-交付版-{stamp}.zip"
    )
    count = build(ROOT, output)
    print(f"Verified {count} files: {output.resolve()}")
    print(f"Size: {output.stat().st_size:,} bytes")
    print(f"SHA256: {hashlib.sha256(output.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
