import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import aiosqlite

from services.platforms import Source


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

    def as_document(self) -> "Item":
        return replace(self, kind="document")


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
