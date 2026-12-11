"""Логика: синхронизация продаж, пробитие и аннулирование чеков, возвраты, статистика."""
import asyncio
import logging
import uuid as uuidlib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from .db import Database
from .nalog import REASON_ERROR, REASON_REFUND, NalogClient
from .ozon import OzonClient

log = logging.getLogger(__name__)

NPD_YEAR_LIMIT = 2_400_000_00   # копейки
TAX_RATE_INDIVIDUAL = 0.04

DEFAULTS = {
    "auto_mode": "0",                 # 1 — пробивать новые продажи сразу, без подтверждения
    "name_source": "title",           # title — название товара из заказа; default — наименование по умолчанию
    "default_name": "Товары собственного производства",
}
SOURCES_LABEL = {"ozon": "Ozon", "manual": "Вручную", "avito": "Авито", "avito_manual": "Вручную"}


@dataclass
class ReturnAlert:
    source: str
    posting: str | None
    amount: int
    receipt: dict | None = None          # чек, в который вошла продажа (если пробит и не аннулирован)
    sale: dict | None = None
    receipt_sales: int = 0               # сколько продаж в этом чеке
    note: str = ""


@dataclass
class SyncResult:
    new_sales: list[dict] = field(default_factory=list)
    returns: list[ReturnAlert] = field(default_factory=list)
    returns_error: str | None = None


@dataclass
class IssueResult:
    receipts: list[dict] = field(default_factory=list)
    error: str | None = None


class Service:
    def __init__(self, db: Database, nalog: NalogClient, tz, ozon: OzonClient | None = None,
                 ozon_start: date | None = None):
        self.db, self.nalog, self.tz, self.ozon = db, nalog, tz, ozon
        self.ozon_start = ozon_start
        self.lock = asyncio.Lock()       # не даём двум пробитиям (кнопка + планировщик) идти одновременно

    # --- настройки --------------------------------------------------------
    async def get(self, key: str) -> str:
        return await self.db.kv_get("set_" + key, DEFAULTS[key])

    async def put(self, key: str, value: str) -> None:
        await self.db.kv_set("set_" + key, value)

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def _iso(self, dt: datetime) -> str:
        """Все даты храним в одном поясе — тогда их можно сравнивать как строки в SQL."""
        return dt.astimezone(self.tz).isoformat(timespec="seconds")

    # --- синхронизация ----------------------------------------------------
    async def _ozon_floor(self) -> datetime:
        """С какой даты брать продажи Ozon: OZON_START_DATE из .env или дата первого запуска (запоминается)."""
        start = self.ozon_start
        if start is None:
            saved = await self.db.kv_get("ozon_start")
            if not saved:
                saved = self.now().date().isoformat()
                await self.db.kv_set("ozon_start", saved)
            start = date.fromisoformat(saved)
        return datetime.combine(start, time(), self.tz)

    async def sync_ozon(self) -> SyncResult:
        now = self.now()
        floor = await self._ozon_floor()
        last = await self.db.kv_get("ozon_last_sync")
        # перекрытие 3 дня: статус «доставлен» мог проставиться с задержкой; дубли отсекает UNIQUE по отправлению
        since = max(floor, datetime.fromisoformat(last) - timedelta(days=3)) if last else floor
        res = SyncResult()
        day = since.date()
        while day <= now.date():
            for s in await self.ozon.delivered_on(day, self.tz):
                sid = await self.db.add_sale("ozon", s.posting, s.posting, s.title, s.amount, self._iso(s.time))
                if sid:
                    res.new_sales.append(await self.db.get_sale(sid))
            day += timedelta(days=1)
        await self.db.kv_set("ozon_last_sync", now.isoformat())
        # возвраты: спрашиваем Ozon только про наши отправления за последние 4 месяца
        postings = await self.db.recent_postings("ozon", self._iso(now - timedelta(days=120)))
        try:
            rets = await self.ozon.returns_for(postings, self.tz) if postings else []
        except Exception as e:      # возвраты — дополнительная проверка, продажи из-за неё не теряем
            log.exception("Ozon returns")
            res.returns_error = str(e)
            rets = []
        for r in rets:
            if await self.db.add_return("ozon", r.return_id, r.posting, r.amount, self._iso(r.time or now)):
                res.returns.append(await self._return_alert("ozon", r.posting, r.amount))
        return res

    async def _return_alert(self, source: str, posting: str | None, amount: int) -> ReturnAlert:
        alert = ReturnAlert(source, posting, amount)
        sales = await self.db.sales_by_posting(source, posting) if posting else []
        if not sales:
            alert.note = "Продажа по этому отправлению в базе не найдена — проверьте вручную."
            return alert
        sale = sales[0]
        alert.sale = sale
        if sale["status"] == "new":
            await self.db.set_sales_status([s["id"] for s in sales], "returned")
            alert.note = "Чек по этой продаже ещё не пробивали — пробивать не нужно, продажа снята."
        elif sale["status"] == "receipted":
            rc = await self.db.get_receipt(sale["receipt_id"])
            if rc and not rc["canceled_at"]:
                alert.receipt = rc
                alert.receipt_sales = len(await self.db.sales_of_receipt(rc["id"]))
                alert.note = "Чек пробит — его нужно аннулировать с причиной «Возврат средств»."
        else:
            alert.note = f"Продажа в статусе «{sale['status']}», действий не требуется."
        return alert

    async def pending(self, *sources: str) -> list[dict]:
        return await self.db.pending_sales(sources)

    # --- пробитие ---------------------------------------------------------
    async def _name(self, sale: dict) -> str:
        if sale["title"] and (sale["source"] in ("manual", "avito_manual") or await self.get("name_source") == "title"):
            return sale["title"]
        return await self.get("default_name")

    def _op_time(self, group: list[dict]) -> datetime:
        """Дата дохода: для одиночной продажи — её дата (если она в этом или прошлом месяце), иначе сейчас."""
        now = self.now()
        if len(group) == 1:
            t = datetime.fromisoformat(group[0]["sale_time"])
            prev_month = (now.replace(day=1) - timedelta(days=1)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            if prev_month <= t <= now:
                return t
        return now

    async def _issue_group(self, group: list[dict]) -> dict:
        services = [(await self._name(s), s["amount"]) for s in group]
        op_time = self._op_time(group)
        uuid = await self.nalog.create_income(services, op_time)
        total = sum(a for _, a in services)
        title = services[0][0] if len(services) == 1 else f"{services[0][0]} и ещё {len(services) - 1}"
        rid = await self.db.add_receipt(uuid, group[0]["source"], total, title,
                                         op_time.astimezone(self.tz).isoformat(timespec="seconds"))
        await self.db.set_sales_status([s["id"] for s in group], "receipted", rid)
        return await self.db.get_receipt(rid)

    async def issue(self, sale_ids: list[int]) -> IssueResult:
        """Пробивает по отдельному чеку на каждую ещё не пробитую продажу."""
        res = IssueResult()
        async with self.lock:
            for s in await self.db.get_sales(sale_ids):
                if s["status"] != "new":      # уже пробита/пропущена (например, двойное нажатие кнопки)
                    continue
                try:
                    res.receipts.append(await self._issue_group([s]))
                except Exception as e:   # остальные группы не трогаем, ошибку показываем
                    log.exception("Ошибка пробития чека")
                    res.error = str(e)
                    break
        return res

    async def skip(self, sale_ids: list[int]) -> None:
        async with self.lock:
            ids = [s["id"] for s in await self.db.get_sales(sale_ids) if s["status"] == "new"]
            await self.db.set_sales_status(ids, "skipped")

    async def manual_receipt(self, amount: int, name: str | None) -> IssueResult:
        """Чек вручную — для любой продажи вне Ozon: Авито, соцсети, личная встреча и т. п."""
        sid = await self.db.add_sale("manual", "manual-" + uuidlib.uuid4().hex, None, name, amount,
                                     self._iso(self.now()))
        res = await self.issue([sid])
        if not res.receipts:          # чек не пробился — не оставляем «висящую» ручную продажу
            await self.db.delete_sale(sid)
        return res

    # --- аннулирование ----------------------------------------------------
    async def cancel(self, receipt_id: int, refund: bool) -> dict:
        """refund=False — «Чек сформирован ошибочно»: продажи снова становятся непробитыми.
        refund=True — «Возврат средств»: продажи помечаются возвращёнными."""
        async with self.lock:
            return await self._cancel(receipt_id, refund)

    async def _cancel(self, receipt_id: int, refund: bool) -> dict:
        rc = await self.db.get_receipt(receipt_id)
        if not rc:
            raise ValueError("чек не найден")
        if rc["canceled_at"]:
            return rc
        reason = REASON_REFUND if refund else REASON_ERROR
        await self.nalog.cancel(rc["uuid"], reason)
        await self.db.mark_receipt_canceled(receipt_id, reason)
        ids = [s["id"] for s in await self.db.sales_of_receipt(receipt_id)]
        if refund:
            await self.db.set_sales_status(ids, "returned", keep_receipt=True)
        else:
            await self.db.set_sales_status(ids, "new", None)
        return await self.db.get_receipt(receipt_id)

    # --- статистика -------------------------------------------------------
    async def stats(self) -> dict:
        now = self.now()
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        year = month.replace(month=1)
        nxt = now + timedelta(days=1)
        m = await self.db.income_sum(self._iso(month), self._iso(nxt))
        y = await self.db.income_sum(self._iso(year), self._iso(nxt))
        return {"month": m, "year": y, "month_tax": round(m * TAX_RATE_INDIVIDUAL),
                "year_tax": round(y * TAX_RATE_INDIVIDUAL), "limit_left": NPD_YEAR_LIMIT - y,
                "pending": len(await self.db.pending_sales(("ozon",)))}

    def receipt_url(self, rc: dict) -> str:
        return self.nalog.receipt_url(rc["uuid"])
