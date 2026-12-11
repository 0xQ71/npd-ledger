"""Wildberries: выкупы и возвраты из Statistics API (/api/v1/supplier/sales). Экспериментально.

Одна строка отчёта — одна единица товара. saleID на «S» — продажа (выкуп), на «R» — возврат; srid — номер
заказа, общий у продажи и возврата. Сумма в чек — priceWithDisc: цена продавца после его скидки, без скидки
за счёт WB (СПП) и до вычета комиссии. Лимит площадки — 1 запрос в минуту, поэтому всё забираем одним
запросом: flag=0 возвращает строки, изменённые начиная с dateFrom.
"""
import logging
from datetime import datetime

import httpx

from .market import MarketReturn, MarketSale
from .money import to_kop

log = logging.getLogger(__name__)

URL = "https://statistics-api.wildberries.ru/api/v1/supplier/sales"


class WbError(Exception):
    pass


def _dt(s: str | None, tz) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)   # WB отдаёт московское время без пояса


def parse_wb(rows: list[dict], tz, postings: set[str]) -> tuple[list[MarketSale], list[MarketReturn]]:
    sales, rets = [], []
    for r in rows:
        sid, srid = str(r.get("saleID") or ""), str(r.get("srid") or "")
        price = to_kop(abs(float(r.get("priceWithDisc") or 0)))
        when = _dt(r.get("date"), tz)
        if not sid or not srid or price <= 0 or when is None:
            continue
        if sid.startswith("S"):
            pay = to_kop(float(r.get("forPay") or 0))
            title = ", ".join(x for x in (r.get("subject"), r.get("supplierArticle")) if x) or None
            item = {"sku": str(r.get("supplierArticle") or r.get("nmId") or ""), "name": title, "qty": 1,
                    "price": price, "commission": max(price - pay, 0), "payout": pay}
            sales.append(MarketSale(sid, srid, title, price, when, [item]))
            postings.add(srid)
        elif sid.startswith("R") and srid in postings:
            rets.append(MarketReturn(sid, srid, price, when))
    return sales, rets


class WbClient:
    source, label = "wb", "Wildberries"

    def __init__(self, token: str, http: httpx.AsyncClient):
        self.http, self.headers = http, {"Authorization": token}

    async def fetch(self, since: datetime, now: datetime, tz, postings: list[str]):
        r = await self.http.get(URL, params={"dateFrom": since.astimezone(tz).strftime("%Y-%m-%dT%H:%M:%S"),
                                             "flag": 0}, headers=self.headers)
        if r.status_code == 429:
            raise WbError("Wildberries: слишком частые запросы (лимит — раз в минуту). Повторите позже.")
        if r.status_code != 200:
            raise WbError(f"Wildberries: HTTP {r.status_code}: {r.text[:300]}")
        rows = r.json() or []
        return parse_wb(rows, tz, set(postings))
