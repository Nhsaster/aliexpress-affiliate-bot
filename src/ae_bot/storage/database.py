from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import aiosqlite

from ae_bot.aliexpress.models import CouponRecord

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    language TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS url_cache (
    short_url TEXT PRIMARY KEY,
    product_id TEXT NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS product_cache (
    cache_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS enrichment_cache (
    product_id TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS coupons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    discount_usd REAL NOT NULL,
    min_spend_usd REAL NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS bot_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS request_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL,
    chat_type TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_request_logs_created_at ON request_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_request_logs_product_id ON request_logs(product_id);
"""


class Database:
    """Async SQLite persistence for user preferences, TTL caches, coupons, settings, and stats."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not initialized. Call 'await db.init()' first.")
        return self._conn

    async def init(self) -> None:
        if self._conn is not None:
            return
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._db_path)
        conn.row_factory = aiosqlite.Row
        if self._db_path != ":memory:":
            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.execute("PRAGMA synchronous=NORMAL;")
        await conn.executescript(_SCHEMA_SQL)
        await conn.commit()
        self._conn = conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def __aenter__(self) -> Database:
        await self.init()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    # ---- User preferences ----

    async def get_user_language(self, user_id: int, default: str = "ar") -> str:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT language FROM users WHERE user_id = ?",
            (int(user_id),),
        ) as cursor:
            row = await cursor.fetchone()
            return str(row["language"]) if row else default

    async def set_user_language(self, user_id: int, language: str) -> None:
        conn = self._require_conn()
        now = time.time()
        await conn.execute(
            """
            INSERT INTO users (user_id, language, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                language = excluded.language,
                updated_at = excluded.updated_at
            """,
            (int(user_id), str(language), now),
        )
        await conn.commit()

    # ---- URL resolution cache ----

    async def get_cached_url(self, short_url: str) -> str | None:
        conn = self._require_conn()
        now = time.time()
        async with conn.execute(
            "SELECT product_id, expires_at FROM url_cache WHERE short_url = ?",
            (short_url,),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return None
        if float(row["expires_at"]) <= now:
            await conn.execute("DELETE FROM url_cache WHERE short_url = ?", (short_url,))
            await conn.commit()
            return None
        return str(row["product_id"])

    async def set_cached_url(self, short_url: str, product_id: str, ttl_days: int = 7) -> None:
        conn = self._require_conn()
        expires_at = time.time() + (ttl_days * 86400)
        await conn.execute(
            """
            INSERT INTO url_cache (short_url, product_id, expires_at)
            VALUES (?, ?, ?)
            ON CONFLICT(short_url) DO UPDATE SET
                product_id = excluded.product_id,
                expires_at = excluded.expires_at
            """,
            (short_url, str(product_id), expires_at),
        )
        await conn.commit()

    # ---- Product bundle cache ----

    async def get_cached_product(self, cache_key: str) -> str | None:
        conn = self._require_conn()
        now = time.time()
        async with conn.execute(
            "SELECT payload_json, expires_at FROM product_cache WHERE cache_key = ?",
            (cache_key,),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return None
        if float(row["expires_at"]) <= now:
            await conn.execute("DELETE FROM product_cache WHERE cache_key = ?", (cache_key,))
            await conn.commit()
            return None
        return str(row["payload_json"])

    async def set_cached_product(
        self,
        cache_key: str,
        payload_json: str,
        ttl_minutes: int = 15,
    ) -> None:
        conn = self._require_conn()
        expires_at = time.time() + (ttl_minutes * 60)
        await conn.execute(
            """
            INSERT INTO product_cache (cache_key, payload_json, expires_at)
            VALUES (?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                payload_json = excluded.payload_json,
                expires_at = excluded.expires_at
            """,
            (cache_key, payload_json, expires_at),
        )
        await conn.commit()

    # ---- Enrichment cache ----

    async def get_cached_enrichment(self, product_id: str) -> str | None:
        conn = self._require_conn()
        now = time.time()
        async with conn.execute(
            "SELECT payload_json, expires_at FROM enrichment_cache WHERE product_id = ?",
            (str(product_id),),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return None
        if float(row["expires_at"]) <= now:
            await conn.execute(
                "DELETE FROM enrichment_cache WHERE product_id = ?",
                (str(product_id),),
            )
            await conn.commit()
            return None
        return str(row["payload_json"])

    async def set_cached_enrichment(
        self,
        product_id: str,
        payload_json: str,
        ttl_minutes: int = 20,
    ) -> None:
        conn = self._require_conn()
        expires_at = time.time() + (ttl_minutes * 60)
        await conn.execute(
            """
            INSERT INTO enrichment_cache (product_id, payload_json, expires_at)
            VALUES (?, ?, ?)
            ON CONFLICT(product_id) DO UPDATE SET
                payload_json = excluded.payload_json,
                expires_at = excluded.expires_at
            """,
            (str(product_id), payload_json, expires_at),
        )
        await conn.commit()

    # ---- Admin Algeria USD coupons ----

    async def get_active_coupons(self) -> list[CouponRecord]:
        conn = self._require_conn()
        async with conn.execute(
            """
            SELECT code, discount_usd, min_spend_usd, label, active
            FROM coupons
            WHERE active = 1
            ORDER BY discount_usd DESC, min_spend_usd ASC
            """
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            CouponRecord(
                code=str(row["code"]),
                discount_usd=float(row["discount_usd"]),
                min_spend_usd=float(row["min_spend_usd"]),
                label=str(row["label"] or ""),
                active=bool(row["active"]),
            )
            for row in rows
        ]

    async def replace_coupons(self, coupons: list[CouponRecord]) -> None:
        conn = self._require_conn()
        await conn.execute("DELETE FROM coupons")
        if coupons:
            await conn.executemany(
                """
                INSERT INTO coupons (code, discount_usd, min_spend_usd, label, active)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        c.code.strip(),
                        float(c.discount_usd),
                        float(c.min_spend_usd),
                        c.label.strip(),
                        1 if c.active else 0,
                    )
                    for c in coupons
                ],
            )
        await conn.commit()

    # ---- Runtime key-value settings ----

    async def get_setting(self, key: str) -> str | None:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT value FROM bot_settings WHERE key = ?",
            (key,),
        ) as cursor:
            row = await cursor.fetchone()
        return str(row["value"]) if row else None

    async def set_setting(self, key: str, value: str) -> None:
        conn = self._require_conn()
        now = time.time()
        await conn.execute(
            """
            INSERT INTO bot_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, str(value), now),
        )
        await conn.commit()

    # ---- Usage analytics ----

    async def log_request(self, product_id: str, chat_type: str, status: str) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT INTO request_logs (product_id, chat_type, status, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (str(product_id), str(chat_type), str(status), time.time()),
        )
        await conn.commit()

    async def get_stats(self) -> dict[str, Any]:
        conn = self._require_conn()
        since_24h = time.time() - 86400

        async with conn.execute("SELECT COUNT(*) AS cnt FROM request_logs") as cur:
            total_requests = int((await cur.fetchone())["cnt"])

        async with conn.execute(
            "SELECT COUNT(*) AS cnt FROM request_logs WHERE created_at >= ?",
            (since_24h,),
        ) as cur:
            requests_24h = int((await cur.fetchone())["cnt"])

        async with conn.execute("SELECT COUNT(*) AS cnt FROM users") as cur:
            total_users = int((await cur.fetchone())["cnt"])

        async with conn.execute(
            "SELECT COUNT(DISTINCT product_id) AS cnt FROM request_logs"
        ) as cur:
            unique_products = int((await cur.fetchone())["cnt"])

        async with conn.execute("SELECT COUNT(*) AS cnt FROM coupons WHERE active = 1") as cur:
            active_coupons = int((await cur.fetchone())["cnt"])

        status_counts: dict[str, int] = {}
        async with conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM request_logs GROUP BY status"
        ) as cur:
            for row in await cur.fetchall():
                status_counts[str(row["status"])] = int(row["cnt"])

        chat_type_counts: dict[str, int] = {}
        async with conn.execute(
            "SELECT chat_type, COUNT(*) AS cnt FROM request_logs GROUP BY chat_type"
        ) as cur:
            for row in await cur.fetchall():
                chat_type_counts[str(row["chat_type"])] = int(row["cnt"])

        return {
            "total_requests": total_requests,
            "requests_24h": requests_24h,
            "total_users": total_users,
            "unique_products": unique_products,
            "active_coupons": active_coupons,
            "status_counts": status_counts,
            "chat_type_counts": chat_type_counts,
        }
