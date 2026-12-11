"""SQLite: продажи (защита от дублей), чеки ФНС, возвраты, себестоимость, настройки и токены."""
import json
from datetime import datetime
from pathlib import Path

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid TEXT UNIQUE NOT NULL,          -- approvedReceiptUuid из «Мой налог»
    source TEXT NOT NULL,               -- ozon | wb | ym | manual | fns (создан не в программе)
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
    ext_id TEXT NOT NULL,               -- номер отправления / заказа площадки; случайный id для чека вручную
    posting TEXT,                       -- номер отправления (по нему ищем возвраты)
    title TEXT,
    amount INTEGER NOT NULL,            -- копейки, полная цена товара
    sale_time TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new', -- new | receipted | skipped | returned | canceled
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

CREATE TABLE IF NOT EXISTS costs (
    sku TEXT PRIMARY KEY,               -- артикул продавца
    cost INTEGER NOT NULL               -- себестоимость единицы, копейки
);
"""

# Колонки, добавленные после первой версии: старые базы дополняются при открытии.
MIGRATIONS = {
    "sales": {"items": "TEXT"},                                   # JSON: позиции с артикулом, комиссией, выплатой
    "receipts": {"income_type": "TEXT NOT NULL DEFAULT 'FROM_INDIVIDUAL'",
                 "client_inn": "TEXT", "client_name": "TEXT"},
}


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
        for table, cols in MIGRATIONS.items():
            async with self.conn.execute(f"PRAGMA table_info({table})") as cur:
                have = {r["name"] for r in await cur.fetchall()}
            for col, decl in cols.items():
                if col not in have:
                    await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        # ручная продажа без чека бывает только после аннулирования «Чек сформирован ошибочно» (версии до 1.1)
        await self.conn.execute("UPDATE sales SET status = 'canceled' WHERE status = 'new' "
                                "AND source IN ('manual', 'avito_manual')")
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    async def _all(self, q: str, args=()) -> list[dict]:
        async with self.conn.execute(q, args) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def _one(self, q: str, args=()) -> dict | None:
        async with self.conn.execute(q, args) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    # --- kv ---------------------------------------------------------------
    async def kv_get(self, key: str, default: str | None = None) -> str | None:
        row = await self._one("SELECT value FROM kv WHERE key = ?", (key,))
        return row["value"] if row else default

    async def kv_set(self, key: str, value: str | None) -> None:
        await self.conn.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value))
        await self.conn.commit()

    # --- продажи ----------------------------------------------------------
    async def add_sale(self, source: str, ext_id: str, posting: str | None, title: str | None,
                       amount: int, sale_time: str, items: list[dict] | None = None) -> int | None:
        """Новая продажа → её id; уже известная (дубль) → None."""
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO sales (source, ext_id, posting, title, amount, sale_time, created_at, items) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (source, ext_id, posting, title, amount, sale_time, _now(),
             json.dumps(items, ensure_ascii=False) if items else None))
        await self.conn.commit()
        return cur.lastrowid if cur.rowcount else None

    async def delete_sale(self, sale_id: int) -> None:
        await self.conn.execute("DELETE FROM sales WHERE id = ? AND status = 'new'", (sale_id,))
        await self.conn.commit()

    async def get_sale(self, sale_id: int) -> dict | None:
        return await self._one("SELECT * FROM sales WHERE id = ?", (sale_id,))

    async def get_sales(self, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        return await self._all(f"SELECT * FROM sales WHERE id IN ({','.join('?' * len(ids))}) ORDER BY sale_time, id",
                               ids)

    async def pending_sales(self, sources: tuple[str, ...]) -> list[dict]:
        if not sources:
            return []
        return await self._all(f"SELECT * FROM sales WHERE status = 'new' AND source IN "
                               f"({','.join('?' * len(sources))}) ORDER BY sale_time, id", sources)

    async def sales_by_posting(self, source: str, posting: str) -> list[dict]:
        return await self._all("SELECT * FROM sales WHERE source = ? AND posting = ?", (source, posting))

    async def recent_postings(self, source: str, since: str) -> list[str]:
        """Номера отправлений непробитых и пробитых продаж — по ним проверяем возвраты."""
        rows = await self._all("SELECT DISTINCT posting FROM sales WHERE source = ? AND posting IS NOT NULL "
                               "AND status IN ('new', 'receipted') AND sale_time >= ?", (source, since))
        return [r["posting"] for r in rows]

    async def sales_of_receipt(self, receipt_id: int) -> list[dict]:
        return await self._all("SELECT * FROM sales WHERE receipt_id = ? ORDER BY id", (receipt_id,))

    async def sales_between(self, since: str, until: str) -> list[dict]:
        """Продажи периода, кроме возвращённых и отменённых — для отчёта о прибыли и выгрузки."""
        return await self._all("SELECT * FROM sales WHERE sale_time >= ? AND sale_time < ? "
                               "AND status NOT IN ('returned', 'canceled') ORDER BY sale_time, id", (since, until))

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

    async def known_skus(self) -> list[tuple[str, str]]:
        """(артикул, название) всех товаров, встречавшихся в продажах маркетплейсов."""
        seen: dict[str, str] = {}
        for r in await self._all("SELECT items FROM sales WHERE items IS NOT NULL ORDER BY id"):
            for it in json.loads(r["items"]):
                if it.get("sku"):
                    seen[str(it["sku"])] = it.get("name") or ""
        return sorted(seen.items())

    # --- себестоимость ----------------------------------------------------
    async def costs(self) -> dict[str, int]:
        return {r["sku"]: r["cost"] for r in await self._all("SELECT sku, cost FROM costs")}

    async def set_cost(self, sku: str, cost: int | None) -> None:
        if cost is None:
            await self.conn.execute("DELETE FROM costs WHERE sku = ?", (sku,))
        else:
            await self.conn.execute("INSERT INTO costs (sku, cost) VALUES (?, ?) "
                                    "ON CONFLICT(sku) DO UPDATE SET cost = excluded.cost", (sku, cost))
        await self.conn.commit()

    # --- чеки -------------------------------------------------------------
    async def add_receipt(self, uuid: str, source: str, amount: int, name: str, operation_time: str,
                          income_type: str = "FROM_INDIVIDUAL", client_inn: str | None = None,
                          client_name: str | None = None, canceled_at: str | None = None,
                          cancel_reason: str | None = None) -> int:
        cur = await self.conn.execute(
            "INSERT INTO receipts (uuid, source, amount, name, operation_time, created_at, income_type, client_inn, "
            "client_name, canceled_at, cancel_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uuid, source, amount, name, operation_time, _now(), income_type, client_inn, client_name,
             canceled_at, cancel_reason))
        await self.conn.commit()
        return cur.lastrowid

    async def get_receipt(self, receipt_id: int) -> dict | None:
        return await self._one("SELECT * FROM receipts WHERE id = ?", (receipt_id,))

    async def receipt_by_uuid(self, uuid: str) -> dict | None:
        return await self._one("SELECT * FROM receipts WHERE uuid = ?", (uuid,))

    async def recent_receipts(self, limit: int = 10) -> list[dict]:
        return await self._all("SELECT * FROM receipts ORDER BY operation_time DESC, id DESC LIMIT ?", (limit,))

    async def receipts_between(self, since: str, until: str) -> list[dict]:
        return await self._all("SELECT * FROM receipts WHERE operation_time >= ? AND operation_time < ? "
                               "ORDER BY operation_time, id", (since, until))

    async def mark_receipt_canceled(self, receipt_id: int, reason: str) -> None:
        await self.conn.execute("UPDATE receipts SET canceled_at = ?, cancel_reason = ? WHERE id = ?",
                                (_now(), reason, receipt_id))
        await self.conn.commit()

    async def income_sum(self, since: str, until: str, income_type: str | None = None) -> int:
        """Сумма действующих (не аннулированных) чеков с operation_time в [since, until).
        income_type: None — все; FROM_INDIVIDUAL — физлица; любое другое значение — компании и ИП."""
        q = ("SELECT COALESCE(SUM(amount), 0) AS s FROM receipts "
             "WHERE canceled_at IS NULL AND operation_time >= ? AND operation_time < ?")
        if income_type == "FROM_INDIVIDUAL":
            q += " AND income_type = 'FROM_INDIVIDUAL'"
        elif income_type:
            q += " AND income_type != 'FROM_INDIVIDUAL'"
        return (await self._one(q, (since, until)))["s"]

    # --- возвраты ---------------------------------------------------------
    async def add_return(self, source: str, ext_id: str, posting: str | None, amount: int, op_time: str) -> bool:
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO returns (source, ext_id, posting, amount, op_time, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (source, ext_id, posting, amount, op_time, _now()))
        await self.conn.commit()
        return bool(cur.rowcount)
