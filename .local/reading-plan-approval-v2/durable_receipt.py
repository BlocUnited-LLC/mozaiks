"""Validate independent owner-scoped Mongo snapshots from the preview's peer store."""

from fixture_v2 import BOOKS


def verify_book_snapshots(rows, expected):
    """Validate exactly one row per owner/book and each atomically recorded save."""
    if set(expected) - set(BOOKS):
        raise ValueError("unexpected receipt book")
    actual = {}
    for row in rows:
        book = row["book_id"]
        if book in actual or book not in expected:
            raise ValueError("unexpected or duplicate durable book")
        subject, plan, count = expected[book]
        if (row["user_id"] != subject or row["marker"] != BOOKS[book]
                or row.get("reading_plan") != plan or row.get("committed_plan_writes") != count
                or type(row.get("committed_plan_writes")) is not int):
            raise ValueError("durable reading plan state mismatch")
        actual[book] = True
    if set(actual) != set(expected):
        raise ValueError("durable reading plan state missing")
