"""Ozon Seller API: доставленные отправления FBS (продажи) и возвраты.

Методы /v3/finance/transaction/list и /v3/posting/fbs/list Ozon отключил в 2026 году. Продажи берём из
/v4/posting/fbs/list со статусом «delivered»: цена товара — products[].price × quantity (до вычета комиссии,
логистики и эквайринга Ozon). Дату доставки определяем фильтром last_changed_status_date, запрашивая по
одному дню. Возвраты — /v1/returns/list по номерам наших отправлений.
"""
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import httpx

from .money import to_kop

log = logging.getLogger(__name__)

BASE = "https://api-seller.ozon.ru"
LOOKBACK_PROCESSING = timedelta(days=90)   # заказ мог быть оформлен задолго до доставки


class OzonError(Exception):
    pass


@dataclass(frozen=True)
class OzonSale:
    posting: str
    title: str | None
    amount: int          # копейки: сумма цен товаров в отправлении
    time: datetime       # день доставки


@dataclass(frozen=True)
class OzonReturn:
    return_id: str
    posting: str
    amount: int
    time: datetime | None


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
    """price бывает строкой '276.0000', числом или объектом {amount|price, currency}."""
    if isinstance(p, dict):
        p = p.get("amount", p.get("price"))
    return to_kop(p or 0)


PRICE_KEYS = ("price", "old_price", "client_price", "customer_price", "payout", "total_discount_value",
              "commission_amount")


def log_prices(p: dict) -> None:
    """Пишем в лог все цены по заказу: по ним видно, какое поле совпадает с «Начислено за продажу»."""
    prods = [{k: x.get(k) for k in ("name", "price", "quantity")} for x in p.get("products") or []]
    fin = [{k: x.get(k) for k in PRICE_KEYS if k in x} for x in (p.get("financial_data") or {}).get("products") or []]
    log.info("Ozon цены %s: products=%s financial_data=%s", p.get("posting_number"), prods, fin)


def parse_postings(postings: list[dict], day_time: datetime) -> list[OzonSale]:
    out = []
    for p in postings:
        log_prices(p)
        products = p.get("products") or []
        amount = sum(_price(x.get("price")) * int(x.get("quantity") or 1) for x in products)
        if not p.get("posting_number") or amount <= 0:
            log.warning("Ozon: пропускаю отправление без суммы: %s", str(p)[:300])
            continue
        names = [f"{x.get('name')}" + (f" ×{x['quantity']}" if int(x.get("quantity") or 1) > 1 else "")
                 for x in products if x.get("name")]
        out.append(OzonSale(p["posting_number"], "; ".join(names) or None, amount, day_time))
    return out


def parse_returns(items: list[dict], tz) -> list[OzonReturn]:
    out = []
    for r in items:
        prod = r.get("product") or {}
        amount = _price(prod.get("price")) * int(prod.get("quantity") or 1)
        if r.get("id") is None or not r.get("posting_number"):
            continue
        when = _parse_dt((r.get("logistic") or {}).get("return_date"), tz) or \
            _parse_dt((r.get("visual") or {}).get("change_moment"), tz)
        out.append(OzonReturn(str(r["id"]), r["posting_number"], amount, when))
    return out


class OzonClient:
    def __init__(self, client_id: str, api_key: str, http: httpx.AsyncClient):
        self.http = http
        self.headers = {"Client-Id": client_id, "Api-Key": api_key, "Content-Type": "application/json"}

    async def _post(self, path: str, body: dict) -> dict:
        r = await self.http.post(BASE + path, json=body, headers=self.headers)
        if r.status_code != 200:
            raise OzonError(f"Ozon {path}: HTTP {r.status_code}: {r.text[:300]}")
        return r.json()

    async def delivered_on(self, day: date, tz) -> list[OzonSale]:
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
            data = await self._post("/v4/posting/fbs/list", body)
            res = data.get("result") if isinstance(data.get("result"), dict) else data
            sales += parse_postings(res.get("postings") or [], min(start + timedelta(hours=12), now))
            cursor = res.get("cursor") or ""
            if not res.get("has_next") or not cursor:
                return sales

    async def returns_for(self, postings: list[str], tz) -> list[OzonReturn]:
        out = []
        for i in range(0, len(postings), 50):
            last_id = 0
            while True:
                data = await self._post("/v1/returns/list", {
                    "filter": {"posting_numbers": postings[i:i + 50]}, "limit": 100, "last_id": last_id})
                items = data.get("returns") or (data.get("result") or {}).get("returns") or []
                out += parse_returns(items, tz)
                if not data.get("has_next") or not items:
                    break
                last_id = items[-1].get("id") or 0
        return out
