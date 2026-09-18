from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from wechat_group_stats.points import MemberIndex, analyze_points, parse_score_message
from wechat_group_stats_plugin.store import (
    CollectorStore,
    GroupSnapshot,
    MemberSnapshot,
    MessageSnapshot,
)


ROOM = "member-refresh@chatroom"


def _member(index: int, name: str) -> MemberSnapshot:
    return MemberSnapshot(
        ROOM,
        f"wxid_{index}",
        f"{name}#{5000 + index}",
        name,
        "",
        "",
        "",
        0,
    )


class MemberRefreshScoreTests(unittest.TestCase):
    """The mirror must be usable as soon as a roster refresh sees a newcomer."""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.store = CollectorStore(Path(self.temporary_directory.name) / "stats.db")
        self.existing_members = [_member(index, f"玩家{index}") for index in range(1, 8)]
        self.new_member = _member(8, "新玩家")
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1000),
            self.existing_members,
        )

    def tearDown(self) -> None:
        self.store.close()
        self.temporary_directory.cleanup()

    def test_roster_refresh_after_new_player_score_makes_it_immediately_scoreable(self) -> None:
        """A score from a just-joined player must not wait for the next periodic sync."""
        names = [member.room_nickname.split("#", 1)[0] for member in self.existing_members]
        names.append(self.new_member.room_nickname.split("#", 1)[0])
        score_text = "八排内战车队 队长玩家1\n" + "\n".join(
            f"第{rank}名:{name}"
            for rank, name in zip("一二三四五六七八", names)
        ) + "\n@隐蔽之裤#566925"
        snapshot = MessageSnapshot(
            ROOM,
            "测试群",
            1,
            "new-player-score",
            1,
            1,
            self.new_member.member_username,
            self.new_member.global_nickname,
            self.new_member.global_nickname,
            score_text,
            f"{self.new_member.member_username}:\n{score_text}",
            1001,
        )
        self.store.upsert_message(snapshot)

        # Before the live roster sees the newcomer, their template ID cannot
        # be matched. This is the failure mode a score-triggered refresh fixes.
        before = parse_score_message(
            {
                "message_key": snapshot.message_key,
                "sender_username": snapshot.sender_username,
                "sender_room_nickname": snapshot.sender_room_nickname,
                "content": snapshot.content,
                "raw_content": snapshot.raw_content,
                "created_at": snapshot.created_at,
            },
            MemberIndex.from_database(self.store.connection, ROOM),
        )
        self.assertIsNone(before.entries[-1].member)

        # This models the immediate live roster refresh performed for the
        # scoring message, rather than waiting for member_refresh_seconds.
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1001),
            [*self.existing_members, self.new_member],
        )

        sender = self.store.connection.execute(
            """
            select sender_room_nickname, sender_room_nickname_is_explicit
            from messages where room_username=? and message_key=?
            """,
            (ROOM, snapshot.message_key),
        ).fetchone()
        self.assertEqual(sender["sender_room_nickname"], "新玩家#5008")
        self.assertEqual(sender["sender_room_nickname_is_explicit"], 1)

        result = analyze_points(
            self.store.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )
        self.assertEqual(result["valid_message_count"], 1)
        self.assertEqual(result["car_count"], 1)
        self.assertEqual(result["total_points"], 36)
        self.assertEqual(len(result["points_table"]["rows"]), 8)


if __name__ == "__main__":
    unittest.main()
