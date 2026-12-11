"""Логика: синхронизация продаж, пробитие и аннулирование чеков, возвраты, сверка с ФНС, статистика."""
import asyncio
import json
import logging
import uuid as uuidlib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

import httpx

from .db import Database
from .market import Marketplace
from .money import rub_str, to_kop
from .nalog import INCOME_INDIVIDUAL, REASON_ERROR, REASON_REFUND, Client, NalogClient, NalogError

log = logging.getLogger(__name__)

NPD_YEAR_LIMIT = 2_400_000_00   # копейки
TAX_RATE = {INCOME_INDIVIDUAL: 0.04, "LEGAL": 0.06}
MARKET_SOURCES = ("ozon", "wb", "ym")
RECEIPT_DEADLINE_DAY = 9        # чек за продажу через площадку — до 9-го числа следующего месяца
TAX_DEADLINE_DAY = 28           # налог за месяц — до 28-го числа следующего месяца

DEFAULTS = {
    "auto_mode": "0",                 # 1 — пробивать новые продажи сразу, без подтверждения
    "name_source": "title",           # title — название товара из заказа; default — наименование по умолчанию
    "default_name": "Товары собственного производства",
}
SOURCES_LABEL = {"ozon": "Ozon", "wb": "Wildberries", "ym": "Яндекс Маркет", "manual": "Вручную",
                 "avito": "Авито", "avito_manual": "Вручную", "fns": "Создан в «Мой налог»"}
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
              "ноября", "декабря"]
MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь",
          "декабрь"]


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
class ReconcileResult:
    imported: int = 0                    # чеков, созданных не в программе (в приложении «Мой налог» и т. п.)
    canceled: int = 0                    # чеков, аннулированных в «Мой налог», а у нас ещё действующих
    tax: dict | None = None              # ответ ФНС о налоге к уплате


@dataclass
class SyncResult:
    new_sales: list[dict] = field(default_factory=list)
    returns: list[ReturnAlert] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    fns: ReconcileResult | None = None


@dataclass
class IssueResult:
    receipts: list[dict] = field(default_factory=list)
    error: str | None = None
    recovered: int = 0                   # чеков, найденных в ФНС после обрыва связи (не пробиты повторно)


def _recoverable(e: Exception) -> bool:
    """Ошибка, после которой чек мог всё-таки создаться: связь оборвалась или сервер ФНС ответил 5xx."""
    return isinstance(e, httpx.TransportError) or (isinstance(e, NalogError) and (e.status or 0) >= 500)


class Service:
    def __init__(self, db: Database, nalog: NalogClient, tz, markets: list[Marketplace] | None = None,
                 start: date | None = None):
        self.db, self.nalog, self.tz = db, nalog, tz
        self.markets = list(markets or [])
        self.start = start
        self.lock = asyncio.Lock()       # не даём двум пробитиям идти одновременно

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

    def month_start(self, dt: datetime, shift: int = 0) -> datetime:
        m = dt.year * 12 + dt.month - 1 + shift
        return datetime(m // 12, m % 12 + 1, 1, tzinfo=self.tz)

    # --- синхронизация ----------------------------------------------------
    async def _floor(self, source: str) -> datetime:
        """С какой даты брать продажи площадки: START_DATE из .env или дата первого запуска (запоминается)."""
        start = self.start
        if start is None:
            saved = await self.db.kv_get(f"{source}_start")
            if not saved:
                saved = self.now().date().isoformat()
                await self.db.kv_set(f"{source}_start", saved)
            start = date.fromisoformat(saved)
        return datetime.combine(start, time(), self.tz)

    async def sync(self, fns: bool = True) -> SyncResult:
        """Новые продажи и возвраты со всех площадок, затем сверка с «Мой налог»."""
        res = SyncResult()
        for m in self.markets:
            try:
                await self._sync_market(m, res)
            except Exception as e:      # одна площадка не мешает остальным
                log.exception("sync %s", m.source)
                res.errors.append(f"{m.label}: {e}")
        if fns and await self.nalog.has_session():
            try:
                res.fns = await self.reconcile()
            except Exception as e:
                log.exception("reconcile")
                res.errors.append(f"Сверка с «Мой налог»: {e}")
        return res

    async def _sync_market(self, m: Marketplace, res: SyncResult) -> None:
        now = self.now()
        floor = await self._floor(m.source)
        last = await self.db.kv_get(f"{m.source}_last_sync")
        # перекрытие 3 дня: статус «доставлен» мог проставиться с задержкой; дубли отсекает UNIQUE
        since = max(floor, datetime.fromisoformat(last) - timedelta(days=3)) if last else floor
        postings = await self.db.recent_postings(m.source, self._iso(now - timedelta(days=120)))
        sales, rets = await m.fetch(since, now, self.tz, postings)
        for s in sales:
            if s.time < floor:
                continue
            sid = await self.db.add_sale(m.source, s.ext_id, s.posting, s.title, s.amount, self._iso(s.time), s.items)
            if sid:
                res.new_sales.append(await self.db.get_sale(sid))
        await self.db.kv_set(f"{m.source}_last_sync", now.isoformat())
        for r in rets:
            if await self.db.add_return(m.source, r.return_id, r.posting, r.amount, self._iso(r.time or now)):
                res.returns.append(await self._return_alert(m.source, r.posting, r.amount))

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
                alert.note = ("Чек пробит — аннулируйте его с причиной «Возврат средств»"
                              + (" или оформите частичный возврат." if amount < rc["amount"] else "."))
        else:
            alert.note = f"Продажа в статусе «{sale['status']}», действий не требуется."
        return alert

    async def pending(self, *sources: str) -> list[dict]:
        return await self.db.pending_sales(sources or MARKET_SOURCES)

    # --- сверка с «Мой налог» ---------------------------------------------
    async def reconcile(self) -> ReconcileResult:
        """Подтягивает чеки, созданные или аннулированные вне программы, и налог к уплате."""
        now = self.now()
        since = self.month_start(now, -1).replace(month=1)          # с 1 января (в январе — прошлого года)
        res = ReconcileResult()
        for inc in await self.nalog.list_incomes(since, now + timedelta(days=1)):
            uuid = inc.get("approvedReceiptUuid")
            if not uuid:
                continue
            cancel = inc.get("cancellationInfo")
            local = await self.db.receipt_by_uuid(uuid)
            if not local:
                op = datetime.fromisoformat(inc["operationTime"])
                await self.db.add_receipt(
                    uuid, "fns", to_kop(inc.get("totalAmount") or 0), inc.get("name") or "—", self._iso(op),
                    income_type=inc.get("incomeType") or INCOME_INDIVIDUAL, client_inn=inc.get("clientInn"),
                    client_name=inc.get("clientDisplayName"),
                    canceled_at=(cancel or {}).get("registerTime") if cancel else None,
                    cancel_reason=(cancel or {}).get("comment") if cancel else None)
                res.imported += 1
            elif cancel and not local["canceled_at"]:
                reason = cancel.get("comment") or REASON_ERROR
                await self.db.mark_receipt_canceled(local["id"], reason)
                await self._release_sales(local["id"], reason == REASON_REFUND)
                res.canceled += 1
        res.tax = await self.nalog.taxes()
        await self.db.kv_set("fns_tax", json.dumps({"at": now.isoformat(), **res.tax}, ensure_ascii=False))
        return res

    async def fns_tax(self) -> dict | None:
        raw = await self.db.kv_get("fns_tax")
        return json.loads(raw) if raw else None

    # --- пробитие ---------------------------------------------------------
    async def _name(self, sale: dict) -> str:
        if sale["title"] and (sale["source"] in ("manual", "avito_manual") or await self.get("name_source") == "title"):
            return sale["title"]
        return await self.get("default_name")

    def _op_time(self, sale_time: datetime) -> datetime:
        """Дата дохода — дата продажи, если она в этом или прошлом месяце; иначе сейчас."""
        now = self.now()
        return sale_time if self.month_start(now, -1) <= sale_time <= now else now

    async def _find_issued(self, total: int, name: str, op_time: datetime, started: datetime) -> str | None:
        """После обрыва связи: ищем в ФНС чек, который мог создаться по нашему запросу."""
        try:
            incomes = await self.nalog.list_incomes(op_time - timedelta(days=1), op_time + timedelta(days=1))
        except Exception:
            log.exception("Не удалось проверить, создан ли чек")
            return None
        for inc in incomes:
            req = inc.get("requestTime") or inc.get("registerTime")
            try:
                fresh = req and datetime.fromisoformat(req) >= started - timedelta(minutes=2)
            except ValueError:
                fresh = False
            if (fresh and not inc.get("cancellationInfo") and to_kop(inc.get("totalAmount") or 0) == total
                    and (inc.get("name") or "").startswith(name[:50])
                    and not await self.db.receipt_by_uuid(inc.get("approvedReceiptUuid") or "")):
                return inc["approvedReceiptUuid"]
        return None

    async def _create(self, services: list[tuple[str, int]], op_time: datetime, client: Client | None,
                      res: IssueResult | None = None) -> str:
        """create_income с защитой от двойного чека: если ответ потерялся, ищем созданный чек в ФНС."""
        started = self.now()
        try:
            return await self.nalog.create_income(services, op_time, client)
        except Exception as e:
            if not _recoverable(e):
                raise
            uuid = await self._find_issued(sum(a for _, a in services), services[0][0], op_time, started)
            if not uuid:
                raise
            log.warning("Ответ ФНС потерялся, но чек создан: %s", uuid)
            if res is not None:
                res.recovered += 1
            return uuid

    async def _issue_sale(self, sale: dict, client: Client | None, res: IssueResult) -> dict:
        services = [(await self._name(sale), sale["amount"])]
        op_time = self._op_time(datetime.fromisoformat(sale["sale_time"]))
        uuid = await self._create(services, op_time, client, res)
        rid = await self.db.add_receipt(uuid, sale["source"], sale["amount"], services[0][0], self._iso(op_time),
                                        income_type="FROM_LEGAL_ENTITY" if client else INCOME_INDIVIDUAL,
                                        client_inn=client.inn if client else None,
                                        client_name=client.name if client else None)
        await self.db.set_sales_status([sale["id"]], "receipted", rid)
        return await self.db.get_receipt(rid)

    async def issue(self, sale_ids: list[int], client: Client | None = None) -> IssueResult:
        """Пробивает по отдельному чеку на каждую ещё не пробитую продажу."""
        res = IssueResult()
        async with self.lock:
            for s in await self.db.get_sales(sale_ids):
                if s["status"] != "new":      # уже пробита/пропущена (например, повторный выбор)
                    continue
                try:
                    res.receipts.append(await self._issue_sale(s, client, res))
                except Exception as e:   # остальные продажи не трогаем, ошибку показываем
                    log.exception("Ошибка пробития чека")
                    res.error = str(e) or type(e).__name__
                    break
        return res

    async def skip(self, sale_ids: list[int]) -> None:
        async with self.lock:
            ids = [s["id"] for s in await self.db.get_sales(sale_ids) if s["status"] == "new"]
            await self.db.set_sales_status(ids, "skipped")

    async def manual_receipt(self, amount: int, name: str | None, client: Client | None = None) -> IssueResult:
        """Чек вручную — для любой продажи вне маркетплейсов: Авито, соцсети, личная встреча и т. п."""
        sid = await self.db.add_sale("manual", "manual-" + uuidlib.uuid4().hex, None, name, amount,
                                     self._iso(self.now()))
        res = await self.issue([sid], client)
        if not res.receipts:          # чек не пробился — не оставляем «висящую» ручную продажу
            await self.db.delete_sale(sid)
        return res

    # --- аннулирование и возвраты -----------------------------------------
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
        await self._release_sales(receipt_id, refund)
        return await self.db.get_receipt(receipt_id)

    async def _release_sales(self, receipt_id: int, refund: bool) -> None:
        """Продажи аннулированного чека: возврат → returned; ошибочный чек → продажа площадки снова ждёт чека,
        а ручная продажа отменяется (её пробивают заново через «чек вручную»)."""
        sales = await self.db.sales_of_receipt(receipt_id)
        if refund:
            await self.db.set_sales_status([s["id"] for s in sales], "returned", keep_receipt=True)
            return
        await self.db.set_sales_status([s["id"] for s in sales if s["source"] in MARKET_SOURCES], "new", None)
        await self.db.set_sales_status([s["id"] for s in sales if s["source"] not in MARKET_SOURCES], "canceled",
                                       keep_receipt=True)

    async def partial_refund(self, receipt_id: int, refund_amount: int) -> tuple[dict, dict]:
        """Частичный возврат: ФНС не умеет уменьшать чек, поэтому аннулируем его («Возврат средств»)
        и пробиваем новый на оставшуюся сумму. → (аннулированный чек, новый чек)."""
        async with self.lock:
            rc = await self.db.get_receipt(receipt_id)
            if not rc or rc["canceled_at"]:
                raise ValueError("нет такого действующего чека")
            if not 0 < refund_amount < rc["amount"]:
                raise ValueError(f"сумма возврата должна быть больше 0 и меньше суммы чека {rub_str(rc['amount'])}")
            client = Client(rc["client_inn"], rc["client_name"] or "") if rc["client_inn"] else None
            rest = rc["amount"] - refund_amount
            await self.nalog.cancel(rc["uuid"], REASON_REFUND)
            await self.db.mark_receipt_canceled(receipt_id, REASON_REFUND)
            op_time = self._op_time(datetime.fromisoformat(rc["operation_time"]))
            try:
                uuid = await self._create([(rc["name"], rest)], op_time, client)
            except Exception as e:
                raise NalogError(f"Чек #{rc['id']} аннулирован, но новый на {rub_str(rest)} не пробился ({e}). "
                                 "Пробейте его вручную через пункт 3.") from e
            new_id = await self.db.add_receipt(uuid, rc["source"], rest, rc["name"], self._iso(op_time),
                                               income_type=rc["income_type"], client_inn=rc["client_inn"],
                                               client_name=rc["client_name"])
            ids = [s["id"] for s in await self.db.sales_of_receipt(receipt_id)]
            await self.db.set_sales_status(ids, "receipted", new_id)
            return await self.db.get_receipt(receipt_id), await self.db.get_receipt(new_id)

    # --- статистика и напоминания -----------------------------------------
    async def stats(self) -> dict:
        now = self.now()
        month, year = self.month_start(now), self.month_start(now).replace(month=1)
        nxt = self._iso(now + timedelta(days=1))
        out = {}
        for key, since in (("month", month), ("year", year)):
            ind = await self.db.income_sum(self._iso(since), nxt, INCOME_INDIVIDUAL)
            leg = await self.db.income_sum(self._iso(since), nxt, "LEGAL")
            out[key] = ind + leg
            out[key + "_legal"] = leg
            out[key + "_tax"] = round(ind * TAX_RATE[INCOME_INDIVIDUAL] + leg * TAX_RATE["LEGAL"])
        out["limit_left"] = NPD_YEAR_LIMIT - out["year"]
        out["pending"] = len(await self.pending())
        out["fns_tax"] = await self.fns_tax()
        return out

    async def reminders(self) -> list[str]:
        """Сроки: чеки за прошлый месяц — до 9-го, налог за прошлый месяц — до 28-го."""
        now = self.now()
        cur, prev = self.month_start(now), self.month_start(now, -1)
        out = []
        late = [s for s in await self.pending() if s["sale_time"] < self._iso(cur)]
        if late:
            total = rub_str(sum(s["amount"] for s in late))
            older = [s for s in late if s["sale_time"] < self._iso(prev)]
            if now.day <= RECEIPT_DEADLINE_DAY and not older:
                out.append(f"⏰ До {RECEIPT_DEADLINE_DAY} {MONTHS_GEN[now.month - 1]} пробейте чеки за "
                           f"{MONTHS[prev.month - 1]}: {len(late)} шт. на {total} (пункт 2).")
            else:
                out.append(f"⚠️  Срок чеков истёк: {len(late)} продаж прошлых месяцев на {total} без чека. "
                           "Пробейте их как можно скорее (пункт 2).")
        tax = await self.fns_tax()
        if tax and float(tax.get("totalForPayment") or 0) > 0:
            amount = rub_str(to_kop(tax["totalForPayment"]))
            if now.day <= TAX_DEADLINE_DAY:
                out.append(f"💳 Налог к уплате по данным ФНС: {amount} — до {TAX_DEADLINE_DAY} "
                           f"{MONTHS_GEN[now.month - 1]}.")
            else:
                out.append(f"💳 Налог к уплате по данным ФНС: {amount}. Если уже оплатили — обновится после "
                           "следующей сверки.")
        return out

    def period(self, kind: str) -> tuple[datetime, datetime, str]:
        """month — этот месяц, prev — прошлый, year — этот год, all — всё время."""
        now = self.now()
        if kind == "prev":
            a, b = self.month_start(now, -1), self.month_start(now)
            return a, b, f"{MONTHS[a.month - 1]} {a.year}"
        if kind == "year":
            return self.month_start(now).replace(month=1), now + timedelta(days=1), f"{now.year} год"
        if kind == "all":
            return datetime(2000, 1, 1, tzinfo=self.tz), now + timedelta(days=1), "всё время"
        a = self.month_start(now)
        return a, now + timedelta(days=1), f"{MONTHS[a.month - 1]} {a.year}"

    def receipt_url(self, rc: dict) -> str:
        return self.nalog.receipt_url(rc["uuid"])
