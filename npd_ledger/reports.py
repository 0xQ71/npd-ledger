"""Отчёт о прибыли по товарам: выручка, комиссия площадки, выплата, себестоимость, налог, прибыль."""
import json
from dataclasses import dataclass

from .nalog import INCOME_INDIVIDUAL

RATE = {INCOME_INDIVIDUAL: 0.04}
LEGAL_RATE = 0.06


@dataclass
class ProfitRow:
    sku: str
    name: str
    qty: int = 0
    revenue: int = 0          # копейки: сумма в чеках (цена товара)
    commission: int = 0       # комиссия площадки по данным площадки
    payout: int = 0           # к выплате от площадки (0 — площадка ещё не посчитала или не сообщает)
    cost: int = 0             # себестоимость проданных единиц
    cost_missing: bool = False
    tax: int = 0

    @property
    def income(self) -> int:
        """Что получаем от площадки: выплата, а если её нет — выручка минус известная комиссия."""
        return self.payout if self.payout > 0 else self.revenue - self.commission

    @property
    def profit(self) -> int:
        return self.income - self.cost - self.tax


def profit_report(sales: list[dict], costs: dict[str, int], receipt_types: dict[int, str]) -> list[ProfitRow]:
    """sales — продажи периода (без возвратов); costs — себестоимость единицы по артикулу;
    receipt_types — тип дохода чека (физлицо / организация) по id чека."""
    rows: dict[str, ProfitRow] = {}
    for s in sales:
        rate = LEGAL_RATE if receipt_types.get(s.get("receipt_id"), INCOME_INDIVIDUAL) != INCOME_INDIVIDUAL \
            else RATE[INCOME_INDIVIDUAL]
        items = json.loads(s["items"]) if s.get("items") else [
            {"sku": "", "name": "Продажи без артикула (чеки вручную)" if s["source"] in ("manual", "avito_manual")
             else (s["title"] or "Без названия"), "qty": 1, "price": s["amount"], "commission": 0, "payout": 0}]
        for it in items:
            key = it.get("sku") or it.get("name") or "—"
            r = rows.setdefault(key, ProfitRow(it.get("sku") or "", it.get("name") or key))
            qty = int(it.get("qty") or 1)
            rev = int(it.get("price") or 0) * qty
            r.qty += qty
            r.revenue += rev
            r.commission += int(it.get("commission") or 0)
            r.payout += int(it.get("payout") or 0)
            r.tax += round(rev * rate)
            unit = costs.get(it.get("sku") or "")
            if unit is None:
                r.cost_missing = r.cost_missing or bool(it.get("sku"))
            else:
                r.cost += unit * qty
    return sorted(rows.values(), key=lambda r: -r.revenue)


def total(rows: list[ProfitRow]) -> ProfitRow:
    t = ProfitRow("", "Итого")
    for r in rows:
        for f in ("qty", "revenue", "commission", "payout", "cost", "tax"):
            setattr(t, f, getattr(t, f) + getattr(r, f))
        t.cost_missing = t.cost_missing or r.cost_missing
    # итоговая выплата: по строкам, где выплаты нет, берём выручку минус комиссию
    t.payout = sum(r.income for r in rows)
    return t
