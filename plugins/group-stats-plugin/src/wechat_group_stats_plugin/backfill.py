from __future__ import annotations

from typing import Any


INITIAL_UNBOUNDED_FETCH_SIZE = 4096


def get_backfill_rows(
    database: Any,
    room_username: str,
    configured_limit: int | None,
    *,
    created_after: int | None = None,
) -> list[tuple]:
    """Read the configured history, with ``None``/negative meaning all rows.

    The upstream public API requires an integer count and slices its result,
    so SQLite's ``LIMIT -1`` cannot be passed through directly. Grow the
    request until it returns fewer rows than requested; this has no fixed
    upper bound and stays compatible with both native and container runtimes.
    """
    if configured_limit == 0:
        return []
    if configured_limit is not None and configured_limit > 0:
        return list(
            database.get_messages_by_username(
                room_username,
                count=configured_limit,
                order="desc",
            )
        )

    request_size = INITIAL_UNBOUNDED_FETCH_SIZE
    while True:
        rows = list(
            database.get_messages_by_username(
                room_username,
                count=request_size,
                order="desc",
            )
        )
        if created_after is not None:
            # Rows are returned newest first and create_time is column 5. Grow
            # only until the tail reaches the persisted mirror watermark.
            # The caller supplies an overlap window, so updates arriving out
            # of order are still re-upserted without replaying all history.
            reached_watermark = any(
                len(row) > 5 and int(row[5] or 0) <= created_after for row in rows
            )
            if reached_watermark or len(rows) < request_size:
                return [
                    row for row in rows
                    if len(row) <= 5 or int(row[5] or 0) >= created_after
                ]
        elif len(rows) < request_size:
            return rows
        request_size *= 2
