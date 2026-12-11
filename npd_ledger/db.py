"""SQLite: продажи (защита от дублей), чеки ФНС, возвраты, настройки и токены."""
from datetime import datetime
from pathlib import Path

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid TEXT UNIQUE NOT NULL,          -- approvedReceiptUuid из «Мой налог»
    source TEXT NOT NULL,               -- ozon | manual
    amount INTEGER NOT NULL,            -- копейки
    name TEXT NOT NULL,
    operation_time TEXT NOT NULL,       -- дата дохода, ISO с поясом
    created_at TEXT NOT NULL,
    canceled_at TEXT,
    cancel_reason TEXT
);

CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    ext_id TEXT NOT NULL,               -- номер отправления Ozon / случайный id для чека вручную
    posting TEXT,                       -- номер отправления
    title TEXT,
    amount INTEGER NOT NULL,            -- копейки, полная цена товара
    sale_time TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new', -- new | receipted | skipped | returned
    receipt_id INTEGER REFERENCES receipts(id),
    created_at TEXT NOT NULL,
    UNIQUE (source, ext_id)
);
CREATE INDEX IF NOT EXISTS sales_posting ON sales (source, posting);

CREATE TABLE IF NOT EXISTS returns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    ext_id TEXT NOT NULL,
    posting TEXT,
    amount INTEGER NOT NULL,
    op_time TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (source, ext_id)
);
"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self.conn: aiosqlite.Connection | None = None

    async def open(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript(SCHEMA)
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    # --- kv ---------------------------------------------------------------
    async def kv_get(self, key: str, default: str | None = None) -> str | None:
        async with self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
        return row["value"] if row else default

    async def kv_set(self, key: str, value: str | None) -> None:
        await self.conn.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value))
        await self.conn.commit()

    # --- продажи ----------------------------------------------------------
    async def add_sale(self, source: str, ext_id: str, posting: str | None, title: str | None,
                       amount: int, sale_time: str) -> int | None:
        """Новая продажа → её id; уже известная (дубль) → None."""
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO sales (source, ext_id, posting, title, amount, sale_time, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", (source, ext_id, posting, title, amount, sale_time, _now()))
        await self.conn.commit()
        return cur.lastrowid if cur.rowcount else None

    async def delete_sale(self, sale_id: int) -> None:
        await self.conn.execute("DELETE FROM sales WHERE id = ? AND status = 'new'", (sale_id,))
        await self.conn.commit()

    async def get_sale(self, sale_id: int) -> dict | None:
        async with self.conn.execute("SELECT * FROM sales WHERE id = ?", (sale_id,)) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def get_sales(self, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        q = f"SELECT * FROM sales WHERE id IN ({','.join('?' * len(ids))}) ORDER BY sale_time, id"
        async with self.conn.execute(q, ids) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def pending_sales(self, sources: tuple[str, ...]) -> list[dict]:
        q = f"SELECT * FROM sales WHERE status = 'new' AND source IN ({','.join('?' * len(sources))}) ORDER BY sale_time, id"
        async with self.conn.execute(q, sources) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def sales_by_posting(self, source: str, posting: str) -> list[dict]:
        async with self.conn.execute("SELECT * FROM sales WHERE source = ? AND posting = ?", (source, posting)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def recent_postings(self, source: str, since: str) -> list[str]:
        """Номера отправлений непробитых и пробитых продаж — по ним проверяем возвраты."""
        async with self.conn.execute(
                "SELECT DISTINCT posting FROM sales WHERE source = ? AND posting IS NOT NULL "
                "AND status IN ('new', 'receipted') AND sale_time >= ?", (source, since)) as cur:
            return [r["posting"] for r in await cur.fetchall()]

    async def sales_of_receipt(self, receipt_id: int) -> list[dict]:
        async with self.conn.execute("SELECT * FROM sales WHERE receipt_id = ? ORDER BY id", (receipt_id,)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def set_sales_status(self, ids: list[int], status: str, receipt_id: int | None = None,
                               keep_receipt: bool = False) -> None:
        if not ids:
            return
        marks = ",".join("?" * len(ids))
        if keep_receipt:
            await self.conn.execute(f"UPDATE sales SET status = ? WHERE id IN ({marks})", (status, *ids))
        else:
            await self.conn.execute(f"UPDATE sales SET status = ?, receipt_id = ? WHERE id IN ({marks})",
                                    (status, receipt_id, *ids))
        await self.conn.commit()

    # --- чеки -------------------------------------------------------------
    async def add_receipt(self, uuid: str, source: str, amount: int, name: str, operation_time: str) -> int:
        cur = await self.conn.execute(
            "INSERT INTO receipts (uuid, source, amount, name, operation_time, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (uuid, source, amount, name, operation_time, _now()))
        await self.conn.commit()
        return cur.lastrowid

    async def get_receipt(self, receipt_id: int) -> dict | None:
        async with self.conn.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def recent_receipts(self, limit: int = 10) -> list[dict]:
        async with self.conn.execute("SELECT * FROM receipts ORDER BY id DESC LIMIT ?", (limit,)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def mark_receipt_canceled(self, receipt_id: int, reason: str) -> None:
        await self.conn.execute("UPDATE receipts SET canceled_at = ?, cancel_reason = ? WHERE id = ?",
                                (_now(), reason, receipt_id))
        await self.conn.commit()

    async def income_sum(self, since: str, until: str) -> int:
        """Сумма действующих (не аннулированных) чеков с operation_time в [since, until)."""
        async with self.conn.execute(
                "SELECT COALESCE(SUM(amount), 0) AS s FROM receipts "
                "WHERE canceled_at IS NULL AND operation_time >= ? AND operation_time < ?", (since, until)) as cur:
            return (await cur.fetchone())["s"]

    # --- возвраты ---------------------------------------------------------
    async def add_return(self, source: str, ext_id: str, posting: str | None, amount: int, op_time: str) -> bool:
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO returns (source, ext_id, posting, amount, op_time, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (source, ext_id, posting, amount, op_time, _now()))
        await self.conn.commit()
        return bool(cur.rowcount)
