from __future__ import annotations

import unittest

from wechat_group_stats_plugin.member_query import is_member_query


ROOM = "45374759787@chatroom"
OTHER_CONFIGURED_ROOMS = (
    "48268933807@chatroom",  # 1群
    "49288330907@chatroom",  # 2群
    "48872334474@chatroom",  # 4群
    "45702448107@chatroom",  # 6群
)


def matches(room: str, content: str, *, enabled: bool = True, local_type: int = 1) -> bool:
    return is_member_query(
        room_username=room,
        local_type=local_type,
        content=content,
        query_room_username=ROOM,
        query_command="@萌友小鹿机器人 查询成员",
        enabled=enabled,
    )


class MemberQueryTests(unittest.TestCase):
    def test_exact_management_room_command_accepts_wechat_spacing(self):
        self.assertTrue(matches(ROOM, "\u200b@萌友小鹿机器人\u2005查询成员"))
        self.assertTrue(matches(ROOM, "@萌友小鹿机器人 查詢成員"))

    def test_other_room_or_extra_text_does_not_trigger(self):
        for room in (*OTHER_CONFIGURED_ROOMS, "other@chatroom"):
            with self.subTest(room=room):
                self.assertFalse(matches(room, "@萌友小鹿机器人 查询成员"))
        self.assertFalse(matches(ROOM, "@萌友小鹿机器人 查询成员吧"))

    def test_disabled_or_non_text_does_not_trigger(self):
        self.assertFalse(matches(ROOM, "@萌友小鹿机器人 查询成员", enabled=False))
        self.assertFalse(matches(ROOM, "@萌友小鹿机器人 查询成员", local_type=3))


if __name__ == "__main__":
    unittest.main()
