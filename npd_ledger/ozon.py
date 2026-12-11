"""Ozon Seller API: доставленные отправления FBS и FBO (продажи) и возвраты.

Методы /v3/finance/transaction/list, /v3/posting/fbs/list и /v2/posting/fbo/list Ozon отключил в 2026 году.
FBS — /v4/posting/fbs/list со статусом «delivered»; дату доставки определяем фильтром last_changed_status_date,
запрашивая по одному дню. FBO — /v3/posting/fbo/list. Сумма в чек — products[].price × quantity: цена
продавца, без скидок за счёт Ozon и до вычета комиссии. Возвраты — /v1/returns/list по номерам отправлений.
"""
import logging
from datetime import date, datetime, time, timedelta, timezone

import httpx

from .market import MarketReturn, MarketSale
from .money import to_kop

log = logging.getLogger(__name__)

BASE = "https://api-seller.ozon.ru"
LOOKBACK_PROCESSING = timedelta(days=90)   # заказ мог быть оформлен задолго до доставки


class OzonError(Exception):
    pass


def _api_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse_dt(s, tz) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


def _price(p) -> int:
    """price бывает строкой '276.0000', числом или объектом {amount|price|value, currency}."""
    if isinstance(p, dict):
        p = p.get("amount", p.get("price", p.get("value")))
    return to_kop(p or 0)


def _items(p: dict) -> list[dict]:
    """Позиции отправления с комиссией и выплатой из financial_data (если Ozon их уже посчитал)."""
    fin = (p.get("financial_data") or {}).get("products") or []
    by_id = {f.get("product_id"): f for f in fin}
    out = []
    for i, x in enumerate(p.get("products") or []):
        f = by_id.get(x.get("sku")) or (fin[i] if i < len(fin) else {})
        com = f.get("commission")
        out.append({"sku": str(x.get("offer_id") or x.get("sku") or ""), "name": x.get("name"),
                    "qty": int(x.get("quantity") or 1), "price": _price(x.get("price")),
                    "commission": _price(com) if com is not None else to_kop(f.get("commission_amount") or 0),
                    "payout": to_kop(f.get("payout") or 0)})
    return out


def parse_postings(postings: list[dict], day_time: datetime, tz=None) -> list[MarketSale]:
    out = []
    for p in postings:
        items = _items(p)
        amount = sum(it["price"] * it["qty"] for it in items)
        if not p.get("posting_number") or amount <= 0:
            log.warning("Ozon: пропускаю отправление без суммы: %s", p.get("posting_number"))
            continue
        names = [f"{it['name']}" + (f" ×{it['qty']}" if it["qty"] > 1 else "") for it in items if it["name"]]
        out.append(MarketSale(p["posting_number"], p["posting_number"], "; ".join(names) or None, amount,
                              day_time, items))
    return out


def parse_returns(items: list[dict], tz) -> list[MarketReturn]:
    out = []
    for r in items:
        prod = r.get("product") or {}
        amount = _price(prod.get("price")) * int(prod.get("quantity") or 1)
        if r.get("id") is None or not r.get("posting_number"):
            continue
        when = _parse_dt((r.get("logistic") or {}).get("return_date"), tz) or \
            _parse_dt((r.get("visual") or {}).get("change_moment"), tz)
        out.append(MarketReturn(str(r["id"]), r["posting_number"], amount, when))
    return out


class OzonClient:
    source, label = "ozon", "Ozon"

    def __init__(self, client_id: str, api_key: str, http: httpx.AsyncClient, fbo: bool = False):
        self.http, self.fbo = http, fbo
        self.headers = {"Client-Id": client_id, "Api-Key": api_key, "Content-Type": "application/json"}

    async def _post(self, path: str, body: dict) -> dict:
        r = await self.http.post(BASE + path, json=body, headers=self.headers)
        if r.status_code != 200:
            raise OzonError(f"Ozon {path}: HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
        return data.get("result") if isinstance(data.get("result"), dict) else data

    async def fetch(self, since: datetime, now: datetime, tz, postings: list[str]):
        sales: list[MarketSale] = []
        day = since.astimezone(tz).date()
        while day <= now.date():
            sales += await self.delivered_on(day, tz)
            day += timedelta(days=1)
        if self.fbo:
            sales += await self.fbo_delivered(since, now, tz)
        known = list(dict.fromkeys([*postings, *(s.posting for s in sales if s.posting)]))  # и только что найденные
        return sales, (await self.returns_for(known, tz) if known else [])

    async def delivered_on(self, day: date, tz) -> list[MarketSale]:
        """Отправления FBS, перешедшие в статус «доставлен» в этот день (по поясу tz)."""
        start = datetime.combine(day, time(), tz)
        end = start + timedelta(days=1)
        now = datetime.now(tz)
        sales, cursor = [], ""
        while True:
            body = {"sort_dir": "ASC", "limit": 100,   # Ozon v4: limit в диапазоне (0, 100]
                    "filter": {"since": _api_dt(start - LOOKBACK_PROCESSING), "to": _api_dt(min(end, now)),
                               "statuses": ["delivered"],
                               "last_changed_status_date": {"from": _api_dt(start), "to": _api_dt(min(end, now))}},
                    "with": {"analytics_data": False, "financial_data": True}}
            if cursor:
                body["cursor"] = cursor
            res = await self._post("/v4/posting/fbs/list", body)
            sales += parse_postings(res.get("postings") or [], min(start + timedelta(hours=12), now))
            cursor = res.get("cursor") or ""
            if not res.get("has_next") or not cursor:
                return sales

    async def fbo_delivered(self, since: datetime, now: datetime, tz) -> list[MarketSale]:
        """Доставленные отправления FBO, созданные за 90 дней до since и позже. Дата продажи — дата обнаружения:
        FBO не сообщает день доставки, а повторы отсекает база по номеру отправления."""
        sales, cursor = [], ""
        while True:
            body = {"sort_dir": "ASC", "limit": 100,
                    "filter": {"since": _api_dt(since - LOOKBACK_PROCESSING), "to": _api_dt(now),
                               "statuses": ["delivered"]},
                    "with": {"analytics_data": False, "financial_data": True}}
            if cursor:
                body["cursor"] = cursor
            res = await self._post("/v3/posting/fbo/list", body)
            got = [p for p in res.get("postings") or [] if p.get("status") == "delivered"]
            sales += parse_postings(got, now)
            cursor = res.get("cursor") or ""
            if not res.get("has_next") or not cursor:
                return sales

    async def returns_for(self, postings: list[str], tz) -> list[MarketReturn]:
        out = []
        for i in range(0, len(postings), 50):
            last_id = 0
            while True:
                data = await self._post("/v1/returns/list", {
                    "filter": {"posting_numbers": postings[i:i + 50]}, "limit": 100, "last_id": last_id})
                items = data.get("returns") or []
                out += parse_returns(items, tz)
                if not data.get("has_next") or not items:
                    break
                last_id = items[-1].get("id") or 0
        return out
