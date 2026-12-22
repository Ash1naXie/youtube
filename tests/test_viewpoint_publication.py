import asyncio
from contextlib import asynccontextmanager
from datetime import datetime

import pytest
from youtube_crypto.jobs.viewpoint_publication import publication_row_is_valid, publish_batch


def source_row(viewpoint_id, ordinal):
    return {
        "viewpoint_id": viewpoint_id,
        "source_id": "DLzxrzFCyOs",
        "source_url": f"https://www.youtube.com/watch?v=DLzxrzFCyOs&o={ordinal}",
        "title": "A title",
        "core_judgment": "The original opinion",
        "source_author_handle": "@author",
        "source_published_at": datetime(2026, 12, 22, 1),
    }


class ProductInbox:
    def __init__(self, *, fail_verification=False):
        self.rows = {}
        self.fail_verification = fail_verification
        self.inserted = []
        self.rowcount = 0
        self.selected = []

    @asynccontextmanager
    async def transaction(self):
        before = self.rows.copy()
        try:
            yield
        except Exception:
            self.rows = before
            raise

    @asynccontextmanager
    async def cursor(self):
        yield self

    async def execute(self, sql, params=None):
        if "pg_advisory_xact_lock" in sql:
            return self
        if "WHERE news_id" in sql:
            self.selected = [row for key, row in self.rows.items() if key in params[0]]
        else:
            self.selected = [row for row in self.rows.values() if row["source_url"] in params[0]]
        return self

    async def fetchall(self):
        return self.selected

    async def executemany(self, sql, params):
        assert "ON CONFLICT (news_id) DO NOTHING" in sql
        self.inserted.extend(params)
        self.rowcount = 0
        for news_id, title, content, summary, url, handle, publish_time in params:
            if news_id not in self.rows:
                self.rows[news_id] = {
                    "news_id": news_id, "source": "Youtube", "source_url": url,
                    "title": title, "content": content, "summary": summary,
                    "source_handle": handle, "publish_time": publish_time,
                }
                self.rowcount += 1
        if self.fail_verification:
            self.rows[params[-1][0]] = {**self.rows[params[-1][0]], "source": "X"}


def test_reconciliation_preserves_product_rows_and_deduplicates_retries():
    first = source_row("first", 1)
    second = source_row("second", 2)
    duplicate = source_row("different-id-same-url", 1)
    destination = ProductInbox()

    assert asyncio.run(publish_batch(destination, [first, second], apply=False))["ready"] == 2
    assert destination.inserted == []
    assert asyncio.run(publish_batch(destination, [first, second], apply=True))["inserted"] == 2
    destination.rows["first"]["title"] = "Edited in product"

    retry = asyncio.run(publish_batch(destination, [first, second, duplicate], apply=True))
    assert retry["present"] == 2
    assert retry["present_by_url"] == 1
    assert retry["inserted"] == 0
    assert destination.rows["first"]["title"] == "Edited in product"
    assert destination.rows["second"]["publish_time"] == second["source_published_at"]
    assert destination.rows["second"]["content"] == second["core_judgment"]


def test_failed_verification_leaves_batch_available_for_next_attempt():
    destination = ProductInbox(fail_verification=True)
    rows = [source_row("first", 1), source_row("second", 2)]

    with pytest.raises(RuntimeError, match="Product verification failed"):
        asyncio.run(publish_batch(destination, rows, apply=True))
    assert destination.rows == {}

    destination.fail_verification = False
    assert asyncio.run(publish_batch(destination, rows, apply=True))["inserted"] == 2


def test_invalid_url_is_rejected_without_blocking_the_next_viewpoint():
    invalid = {**source_row("bad", 1), "source_url": "123"}
    valid = source_row("valid", 2)
    assert not publication_row_is_valid(invalid)

    result = asyncio.run(publish_batch(ProductInbox(), [invalid, valid], apply=True))
    assert result["rejected"] == 1
    assert result["inserted"] == 1
