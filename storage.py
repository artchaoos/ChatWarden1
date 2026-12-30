"""Постійне сховище: Postgres (Neon), якщо задано DATABASE_URL, інакше файл SQLite.

З'єднання відкривається лише на час операції, щоб Neon міг засинати
і не витрачав безкоштовні години.
"""
import asyncio
import os
import sqlite3
from contextlib import closing
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS user_counts (user_id BIGINT PRIMARY KEY, msg_count INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS scam_examples (text TEXT NOT NULL)",
    # Хто вступив у чат уже при боті
    "CREATE TABLE IF NOT EXISTS chat_joins "
    "(chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL, PRIMARY KEY (chat_id, user_id))",
)


class SQLiteStorage:
    # Локальний диск безкоштовний, тож зберігаємо часто
    flush_interval = 30

    def __init__(self, path: str):
        self.path = path

    def _run(self, sql: str, rows: list[tuple] | None = None) -> list[tuple]:
        with closing(sqlite3.connect(self.path, timeout=30)) as conn, conn:
            for statement in SCHEMA:
                conn.execute(statement)
            if rows is None:
                return conn.execute(sql).fetchall()
            conn.executemany(sql, rows)
            return []

    async def load_counts(self) -> dict[int, int]:
        return dict(await asyncio.to_thread(self._run, "SELECT user_id, msg_count FROM user_counts"))

    async def save_counts(self, counts: dict[int, int]) -> None:
        await asyncio.to_thread(
            self._run,
            "INSERT INTO user_counts VALUES (?, ?) ON CONFLICT (user_id) "
            "DO UPDATE SET msg_count = MAX(msg_count, excluded.msg_count)",
            list(counts.items()),
        )

    async def load_joins(self) -> set[tuple[int, int]]:
        return set(await asyncio.to_thread(self._run, "SELECT chat_id, user_id FROM chat_joins"))

    async def save_joins(self, joins: set[tuple[int, int]]) -> None:
        await asyncio.to_thread(
            self._run, "INSERT INTO chat_joins VALUES (?, ?) ON CONFLICT DO NOTHING", list(joins)
        )

    async def load_examples(self) -> list[str]:
        return [row[0] for row in await asyncio.to_thread(self._run, "SELECT text FROM scam_examples")]

    async def add_example(self, text: str) -> None:
        await asyncio.to_thread(
            self._run,
            "INSERT INTO scam_examples SELECT ?1 "
            "WHERE NOT EXISTS (SELECT 1 FROM scam_examples WHERE text = ?1)",
            [(text,)],
        )


class PostgresStorage:
    # Neon засинає через 5 хв без запитів. Частіший запис тримав би базу
    # активною постійно і вичерпав би безкоштовні години.
    flush_interval = 15 * 60

    def __init__(self, dsn: str):
        # asyncpg не знає channel_binding, який Neon додає в рядок підключення
        parts = urlsplit(dsn)
        query = [(k, v) for k, v in parse_qsl(parts.query) if k != "channel_binding"]
        self.dsn = urlunsplit(parts._replace(query=urlencode(query)))

    async def _run(self, method: str, sql: str, *args):
        import asyncpg

        # statement_cache_size=0 потрібен для pooled-адреси Neon (PgBouncer)
        conn = await asyncpg.connect(self.dsn, statement_cache_size=0, timeout=30, command_timeout=60)
        try:
            for statement in SCHEMA:
                await conn.execute(statement)
            return await getattr(conn, method)(sql, *args)
        finally:
            await conn.close(timeout=10)

    async def load_counts(self) -> dict[int, int]:
        return dict(await self._run("fetch", "SELECT user_id, msg_count FROM user_counts"))

    async def save_counts(self, counts: dict[int, int]) -> None:
        await self._run(
            "execute",
            "INSERT INTO user_counts SELECT * FROM unnest($1::bigint[], $2::int[]) "
            "ON CONFLICT (user_id) DO UPDATE "
            "SET msg_count = GREATEST(user_counts.msg_count, excluded.msg_count)",
            list(counts.keys()),
            list(counts.values()),
        )

    async def load_joins(self) -> set[tuple[int, int]]:
        return {tuple(row) for row in await self._run("fetch", "SELECT chat_id, user_id FROM chat_joins")}

    async def save_joins(self, joins: set[tuple[int, int]]) -> None:
        rows = list(joins)
        await self._run(
            "execute",
            "INSERT INTO chat_joins SELECT * FROM unnest($1::bigint[], $2::bigint[]) ON CONFLICT DO NOTHING",
            [chat_id for chat_id, _ in rows],
            [user_id for _, user_id in rows],
        )

    async def load_examples(self) -> list[str]:
        return [row[0] for row in await self._run("fetch", "SELECT text FROM scam_examples")]

    async def add_example(self, text: str) -> None:
        await self._run(
            "execute",
            "INSERT INTO scam_examples SELECT $1::text "
            "WHERE NOT EXISTS (SELECT 1 FROM scam_examples WHERE text = $1::text)",
            text,
        )


def create_storage() -> SQLiteStorage | PostgresStorage:
    dsn = os.environ.get("DATABASE_URL")
    if dsn:
        return PostgresStorage(dsn)
    return SQLiteStorage(os.environ.get("DB_PATH", "bot.db"))
