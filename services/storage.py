import json
import logging
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import aiosqlite

from services.platforms import Source

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UsageReport:
    events: dict[str, tuple[int, int, int]]
    users: tuple[int, int, int]
    delivered_videos: tuple[int, int, int]
    platforms: list[tuple[str, int]]


@dataclass(frozen=True)
class Item:
    file_id: str
    kind: str
    original_size: int
    final_size: int
    was_compressed: bool
    duration: float | None
    is_video: bool = False

    def with_delivery(self, file_id: str, kind: str) -> "Item":
        return replace(self, file_id=file_id, kind=kind, is_video=self.is_video or self.kind == "video")

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
CREATE TABLE IF NOT EXISTS cache (
    chat_id INTEGER NOT NULL,
    source_url TEXT NOT NULL,
    items TEXT NOT NULL,
    PRIMARY KEY (chat_id, source_url)
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    source_url TEXT NOT NULL,
    platform TEXT NOT NULL,
    file_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    original_size INTEGER NOT NULL,
    final_size INTEGER NOT NULL,
    was_compressed INTEGER NOT NULL,
    duration REAL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS history_chat_url ON history(chat_id, source_url, id);
CREATE TABLE IF NOT EXISTS usage_events (
    event TEXT NOT NULL,
    platform TEXT NOT NULL,
    amount INTEGER NOT NULL,
    user_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS usage_events_type_time ON usage_events(event, created_at);
"""


class Storage:
    def __init__(self, path: Path):
        self.path = path
        self.db: aiosqlite.Connection

    async def __aenter__(self) -> "Storage":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Autocommit makes each write atomic even on a connection shared by handlers.
        self.db = await aiosqlite.connect(self.path, isolation_level=None)
        try:
            async with self.db.executescript(SCHEMA):
                pass
        except BaseException:
            await self.db.close()
            raise
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.db.close()

    async def cached(self, chat: int, url: str) -> list[Item]:
        async with self.db.execute(
            "SELECT items FROM cache WHERE chat_id=? AND source_url=?", (chat, url),
        ) as cursor:
            row = await cursor.fetchone()
        return [Item(**item) for item in json.loads(row[0])] if row else []

    async def cache(self, chat: int, url: str, items: list[Item]) -> None:
        async with self.db.execute(
            "INSERT INTO cache VALUES (?, ?, ?) ON CONFLICT(chat_id, source_url) "
            "DO UPDATE SET items=excluded.items",
            (chat, url, json.dumps([asdict(item) for item in items])),
        ):
            pass

    async def invalidate(self, chat: int, url: str) -> None:
        async with self.db.execute("DELETE FROM cache WHERE chat_id=? AND source_url=?", (chat, url)):
            pass

    async def record(self, chat: int, source: Source, item: Item) -> None:
        async with self.db.execute(
            "INSERT INTO history (chat_id, source_url, platform, file_id, kind, original_size, "
            "final_size, was_compressed, duration) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (chat, source.url, source.platform, item.file_id, item.kind, item.original_size,
             item.final_size, item.was_compressed, item.duration),
        ):
            pass

    async def track(self, event: str, platform: str, amount: int = 1, *, user_id: int | None = None) -> None:
        try:
            async with self.db.execute(
                "INSERT INTO usage_events (event, platform, amount, user_id) VALUES (?, ?, ?, ?)",
                (event, platform, amount, user_id),
            ):
                pass
        except aiosqlite.Error:
            logger.exception("Could not save usage event type=%s", event)

    async def usage_report(self) -> UsageReport:
        # A single statement gives all sections the same SQLite snapshot and UTC time.
        sql = """
        WITH cutoffs AS (
            SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-24 hours') AS day,
                   strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-7 days') AS week
        )
        SELECT 'event', event,
               SUM(CASE WHEN created_at >= day THEN amount ELSE 0 END),
               SUM(CASE WHEN created_at >= week THEN amount ELSE 0 END), SUM(amount)
        FROM usage_events, cutoffs GROUP BY event
        UNION ALL
        SELECT 'summary', 'users',
               COUNT(DISTINCT CASE WHEN created_at >= day THEN user_id END),
               COUNT(DISTINCT CASE WHEN created_at >= week THEN user_id END), COUNT(DISTINCT user_id)
        FROM usage_events, cutoffs WHERE event = 'request'
        UNION ALL
        SELECT 'summary', 'delivered',
               COUNT(CASE WHEN created_at >= day THEN 1 END),
               COUNT(CASE WHEN created_at >= week THEN 1 END), COUNT(*)
        FROM history, cutoffs WHERE kind IN ('video', 'animation')
        UNION ALL
        SELECT 'platform', platform, 0, COUNT(*), 0
        FROM usage_events, cutoffs WHERE event = 'request' AND created_at >= week GROUP BY platform
        """
        async with self.db.execute(sql) as cursor:
            rows = await cursor.fetchall()
        events = {name: (day, week, total) for group, name, day, week, total in rows if group == "event"}
        summaries = {name: (day, week, total) for group, name, day, week, total in rows if group == "summary"}
        platforms = sorted(
            ((name, week) for group, name, _, week, _ in rows if group == "platform"),
            key=lambda row: (-row[1], row[0]),
        )
        return UsageReport(events, summaries["users"], summaries["delivered"], platforms)
