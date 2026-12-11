"""Общие типы для маркетплейсов: продажа, возврат и интерфейс клиента площадки."""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class MarketSale:
    ext_id: str              # уникальный номер продажи на площадке (отправление, заказ, saleID)
    posting: str | None      # номер, по которому площадка сообщает о возврате
    title: str | None
    amount: int              # копейки: сумма в чек (цена товара, без вычета комиссий площадки)
    time: datetime           # дата продажи (доставки / выкупа)
    # позиции для отчёта о прибыли: {"sku", "name", "qty", "price", "commission", "payout"} — суммы в копейках
    items: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class MarketReturn:
    return_id: str
    posting: str
    amount: int
    time: datetime | None


class Marketplace(Protocol):
    source: str              # ozon | wb | ym — ключ в базе
    label: str               # название для людей

    async def fetch(self, since: datetime, now: datetime, tz,
                    postings: list[str]) -> tuple[list[MarketSale], list[MarketReturn]]:
        """Продажи, завершённые начиная с since, и возвраты по уже известным отправлениям postings."""
        ...
