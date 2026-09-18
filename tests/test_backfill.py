from __future__ import annotations

import unittest

from wechat_group_stats_plugin.backfill import get_backfill_rows


class FakeDatabase:
    def __init__(self, rows: list[tuple]):
        self.rows = rows
        self.requests: list[int] = []

    def get_messages_by_username(self, username: str, count: int, order: str):
        self.requests.append(count)
        return self.rows[-count:]


class BackfillTest(unittest.TestCase):
    def test_none_fetches_every_row_without_a_fixed_upper_limit(self):
        database = FakeDatabase([(index,) for index in range(5000)])

        rows = get_backfill_rows(database, "room@chatroom", None)

        self.assertEqual(len(rows), 5000)
        self.assertEqual(database.requests, [4096, 8192])

    def test_negative_limit_is_also_unbounded(self):
        database = FakeDatabase([(index,) for index in range(3)])

        rows = get_backfill_rows(database, "room@chatroom", -1)

        self.assertEqual(rows, database.rows)
        self.assertEqual(database.requests, [4096])

    def test_positive_limit_and_zero_keep_explicit_semantics(self):
        database = FakeDatabase([(index,) for index in range(10)])

        self.assertEqual(len(get_backfill_rows(database, "room@chatroom", 4)), 4)
        self.assertEqual(get_backfill_rows(database, "room@chatroom", 0), [])
        self.assertEqual(database.requests, [4])

    def test_completed_backfill_stops_at_persisted_time_watermark(self):
        # Preserve the upstream tuple positions: create_time is column 5.
        rows = [
            (index, 0, 1, index, 0, index, "payload")
            for index in range(10_000)
        ]
        database = FakeDatabase(rows)

        result = get_backfill_rows(
            database,
            "room@chatroom",
            None,
            created_after=8_500,
        )

        self.assertEqual(database.requests, [4096])
        self.assertEqual(result[0][5], 8_500)
        self.assertEqual(result[-1][5], 9999)
        self.assertTrue(all(row[5] >= 8_500 for row in result))


if __name__ == "__main__":
    unittest.main()
