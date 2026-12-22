"""Reconcile YouTube viewpoints in Doris with the product PostgreSQL inbox."""

import argparse
import asyncio
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row
from pydantic import Field, SecretStr

from ..config.config import YouTubeCryptoSettings
from ..repositories import ResearchViewpointRepository
from ..utils.viewpoint_url import build_youtube_viewpoint_url

logger = logging.getLogger(__name__)
RECONCILIATION_WINDOW = timedelta(days=7)
BATCH_SIZE = 250
LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended('youtube_crypto.viewpoint_publication', 0))"
INSERT_SQL = """
    INSERT INTO predx_news
        (news_id, title, source, content, summary, source_url, source_handle, publish_time)
    VALUES (%s, %s, 'Youtube', %s, %s, %s, %s, %s)
    ON CONFLICT (news_id) DO NOTHING
"""


class PublicationSettings(YouTubeCryptoSettings):
    youtube_data_api_key: str = Field(default="", alias="YOUTUBE_DATA_API_KEY", repr=False)
    product_database_url: SecretStr = Field(alias="YOUTUBE_PREDX_DATABASE_URL", repr=False)


def publication_row_is_valid(row: dict[str, Any]) -> bool:
    if not all(row.get(key) for key in ("viewpoint_id", "source_id", "source_url", "source_published_at")):
        return False
    if not (row.get("title") or "").strip() or not (row.get("core_judgment") or "").strip():
        return False
    prefix = build_youtube_viewpoint_url(row["source_id"], 1)[:-1]
    if not row["source_url"].startswith(prefix):
        return False
    ordinal = row["source_url"][len(prefix):]
    return ordinal.isascii() and ordinal.isdecimal() and not ordinal.startswith("0")


async def _by_id(connection, ids: list[str]) -> dict[str, dict[str, Any]]:
    cursor = await connection.execute(
        "SELECT news_id, source_url, source FROM predx_news WHERE news_id = ANY(%s)",
        (ids,),
    )
    return {row["news_id"]: row for row in await cursor.fetchall()}


def _same_viewpoint(target: dict[str, Any], source: dict[str, Any]) -> bool:
    return (target["source"] or "").strip().lower() == "youtube" and target["source_url"] == source["source_url"]


async def publish_batch(connection, rows: list[dict[str, Any]], *, apply: bool) -> Counter:
    """Publish once per UUID or canonical URL without changing existing product rows."""
    stats = Counter(scanned=len(rows))
    valid = []
    for row in rows:
        if publication_row_is_valid(row):
            valid.append(row)
        else:
            stats["rejected"] += 1
            logger.warning("Invalid source viewpoint viewpoint_id=%s", row.get("viewpoint_id"))
    if not valid:
        return stats

    async with connection.transaction():
        if apply:
            await connection.execute(LOCK_SQL)
        existing = await _by_id(connection, [row["viewpoint_id"] for row in valid])
        missing = []
        for row in valid:
            saved = existing.get(row["viewpoint_id"])
            if saved is None:
                missing.append(row)
            elif _same_viewpoint(saved, row):
                stats["present"] += 1
            else:
                stats["rejected"] += 1
                logger.error("Conflicting product UUID viewpoint_id=%s", row["viewpoint_id"])
        if not missing:
            return stats

        cursor = await connection.execute(
            """
            SELECT source_url FROM predx_news
            WHERE lower(btrim(source))='youtube' AND source_url = ANY(%s)
            """,
            ([row["source_url"] for row in missing],),
        )
        present_urls = {row["source_url"] for row in await cursor.fetchall()}
        pending = []
        for row in missing:
            if row["source_url"] in present_urls:
                stats["present_by_url"] += 1
                continue
            pending.append(row)
            present_urls.add(row["source_url"])
        stats["ready"] = len(pending)
        if not apply or not pending:
            return stats

        async with connection.cursor() as cursor:
            await cursor.executemany(
                INSERT_SQL,
                [
                    (row["viewpoint_id"], row["title"], row["core_judgment"], row["core_judgment"],
                     row["source_url"], row["source_author_handle"], row["source_published_at"])
                    for row in pending
                ],
            )
            stats["inserted"] = cursor.rowcount
        written = await _by_id(connection, [row["viewpoint_id"] for row in pending])
        for row in pending:
            saved = written.get(row["viewpoint_id"])
            if saved is None or not _same_viewpoint(saved, row):
                logger.error("Product verification failed viewpoint_id=%s", row["viewpoint_id"])
                raise RuntimeError("Product verification failed")
    return stats


async def run_once(
    settings: PublicationSettings, *, since: datetime, before: datetime, apply: bool
) -> Counter:
    connection = await psycopg.AsyncConnection.connect(
        settings.product_database_url.get_secret_value(),
        autocommit=True,
        connect_timeout=10,
        options="-c statement_timeout=25000 -c lock_timeout=5000 -c TimeZone=UTC",
        row_factory=dict_row,
    )
    async with connection:
        if not apply:
            await connection.execute("SET default_transaction_read_only = on")

        pool = await settings.create_db_pool()
        try:
            source = ResearchViewpointRepository(pool)
            position = (since, "")
            stats = Counter()
            while True:
                rows = await asyncio.wait_for(
                    source.list_for_publication(since=since, before=before, cursor=position, limit=BATCH_SIZE),
                    timeout=30,
                )
                if not rows:
                    return stats
                stats.update(await publish_batch(connection, rows, apply=apply))
                position = (rows[-1]["captured_at"], rows[-1]["viewpoint_id"])
                if len(rows) < BATCH_SIZE:
                    return stats
        finally:
            pool.close()
            await pool.wait_closed()


def _utc_timestamp(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            raise ValueError
    except ValueError:
        raise argparse.ArgumentTypeError("Use an ISO-8601 timestamp with a time zone") from None
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


async def run(args: argparse.Namespace) -> int:
    settings = PublicationSettings()
    while True:
        before = args.before or datetime.now(timezone.utc).replace(tzinfo=None)
        since = args.since or before - RECONCILIATION_WINDOW
        try:
            stats = await run_once(settings, since=since, before=before, apply=args.apply)
            logger.info(
                "YouTube publication apply=%s from_utc=%s before_utc=%s stats=%s",
                args.apply, since, before, dict(stats),
            )
            if not args.watch:
                return 1 if stats["rejected"] else 0
        except Exception as error:
            logger.error(
                "YouTube publication failed error=%s sqlstate=%s",
                type(error).__name__, getattr(error, "sqlstate", None),
            )
            if not args.watch:
                return 1
        await asyncio.sleep(args.interval_seconds)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Write missing viewpoints to the product database")
    parser.add_argument("--watch", action="store_true", help="Run independently of YouTube polling and retry")
    parser.add_argument("--since", type=_utc_timestamp, help="Inclusive capture time. Defaults to the last 7 days")
    parser.add_argument("--before", type=_utc_timestamp, help="Exclusive capture time for a bounded one-off run")
    parser.add_argument("--interval-seconds", type=int, default=300)
    args = parser.parse_args()
    if args.interval_seconds < 1:
        parser.error("--interval-seconds must be positive")
    if args.watch and args.before is not None:
        parser.error("--before is only supported for one-off runs")
    if args.since is not None and args.since >= (args.before or datetime.now(timezone.utc).replace(tzinfo=None)):
        parser.error("--since must be earlier than the end of the scan")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
