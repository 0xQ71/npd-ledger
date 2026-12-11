"""Яндекс Маркет Partner API: доставленные заказы и возвраты. Экспериментально.

Заказы — POST /v1/businesses/{businessId}/orders со статусом DELIVERED и фильтром по дате изменения.
Сумма в чек — стоимость товаров по данным Маркета: items[].prices.payment + cashback (за все единицы).
Возвраты — GET /v2/campaigns/{campaignId}/returns, тип RETURN.
"""
import logging
from datetime import datetime, timedelta, timezone

import httpx

from .market import MarketReturn, MarketSale
from .money import to_kop

log = logging.getLogger(__name__)

BASE = "https://api.partner.market.yandex.ru"


class YmError(Exception):
    pass


def _val(x) -> float:
    return float((x or {}).get("value") or 0) if isinstance(x, dict) else float(x or 0)


def _dt(s, tz) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


def parse_orders(orders: list[dict], tz, now: datetime) -> list[MarketSale]:
    out = []
    for o in orders:
        if o.get("status") != "DELIVERED" or o.get("orderId") is None:
            continue
        items = []
        for it in o.get("items") or []:
            p = it.get("prices") or {}
            price = to_kop(_val(p.get("payment")) + _val(p.get("cashback")))
            qty = int(it.get("count") or 1)
            items.append({"sku": str(it.get("offerId") or ""), "name": it.get("offerName"), "qty": qty,
                          "price": price // qty if qty else price, "commission": 0, "payout": 0})
        amount = sum(i["price"] * i["qty"] for i in items)
        if amount <= 0:
            continue
        dates = (o.get("delivery") or {}).get("dates") or {}
        when = _dt(dates.get("realDeliveryDate"), tz) or _dt(o.get("updateDate"), tz) or now
        names = [f"{i['name']}" + (f" ×{i['qty']}" if i["qty"] > 1 else "") for i in items if i["name"]]
        oid = str(o["orderId"])
        out.append(MarketSale(oid, oid, "; ".join(names) or None, amount, min(when, now), items))
    return out


def parse_ym_returns(items: list[dict], tz, postings: set[str]) -> list[MarketReturn]:
    out = []
    for r in items:
        oid = str(r.get("orderId") or "")
        if r.get("returnType", "RETURN") != "RETURN" or oid not in postings or r.get("id") is None:
            continue
        amount = to_kop(_val(r.get("amount")))
        out.append(MarketReturn(str(r["id"]), oid, amount, _dt(r.get("updateDate") or r.get("creationDate"), tz)))
    return out


class YmClient:
    source, label = "ym", "Яндекс Маркет"

    def __init__(self, api_key: str, business_id: str, http: httpx.AsyncClient):
        self.http, self.business_id = http, business_id
        self.headers = {"Api-Key": api_key, "Content-Type": "application/json"}

    async def _req(self, method: str, path: str, **kw) -> dict:
        r = await self.http.request(method, BASE + path, headers=self.headers, **kw)
        if r.status_code != 200:
            raise YmError(f"Яндекс Маркет {path}: HTTP {r.status_code}: {r.text[:300]}")
        return r.json()

    async def fetch(self, since: datetime, now: datetime, tz, postings: list[str]):
        sales, token = [], None
        while True:
            params = {"limit": 50, **({"pageToken": token} if token else {})}
            data = await self._req("POST", f"/v1/businesses/{self.business_id}/orders", params=params, json={
                "statuses": ["DELIVERED"], "fake": False,
                "dates": {"updateDateFrom": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                          "updateDateTo": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}})
            sales += parse_orders(data.get("orders") or [], tz, now)
            token = (data.get("paging") or {}).get("nextPageToken")
            if not token:
                break
        known = set(postings) | {s.posting for s in sales}
        return sales, (await self._returns(now, tz, known) if known else [])

    async def _campaigns(self) -> list[int]:
        data = await self._req("GET", "/v2/campaigns", params={"pageSize": 100})
        return [c["id"] for c in data.get("campaigns") or []
                if str((c.get("business") or {}).get("id")) == str(self.business_id)]

    async def _returns(self, now: datetime, tz, postings: set[str]) -> list[MarketReturn]:
        out = []
        for cid in await self._campaigns():
            for k in range(4):                      # последние 120 дней окнами по 30 дней
                to = (now - timedelta(days=30 * k)).date() + timedelta(days=1)
                frm = to - timedelta(days=31)
                token = None
                while True:
                    params = {"fromDate": frm.isoformat(), "toDate": to.isoformat(), "type": "RETURN", "limit": 100,
                              **({"pageToken": token} if token else {})}
                    res = (await self._req("GET", f"/v2/campaigns/{cid}/returns", params=params)).get("result") or {}
                    out += parse_ym_returns(res.get("returns") or [], tz, postings)
                    token = (res.get("paging") or {}).get("nextPageToken")
                    if not token:
                        break
        uniq = {r.return_id: r for r in out}
        return list(uniq.values())
