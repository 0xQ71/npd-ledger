"""Выгрузка продаж, чеков и прибыли за период в Excel (.xlsx)."""
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .reports import ProfitRow, total

MONEY = '#,##0.00 "₽"'
HEAD = PatternFill("solid", fgColor="E8EEF7")
STATUS = {"new": "без чека", "receipted": "чек пробит", "skipped": "пропущена", "returned": "возврат",
          "canceled": "чек аннулирован"}


def _rub(kop: int | None) -> float | None:
    return None if kop is None else kop / 100


def _sheet(wb: Workbook, title: str, header: list[str], rows: list[list], money_cols: set[int],
           first: bool = False):
    ws = wb.active if first else wb.create_sheet()
    ws.title = title
    ws.append(header)
    for c in ws[1]:
        c.font, c.fill, c.alignment = Font(bold=True), HEAD, Alignment(vertical="center", wrap_text=True)
    for row in rows:
        ws.append(row)
    for i, h in enumerate(header, 1):
        width = max([len(str(h))] + [len(str(r[i - 1])) for r in rows if r[i - 1] is not None])
        ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 60)
        if i in money_cols:
            for cell in ws.iter_cols(min_col=i, max_col=i, min_row=2):
                for c in cell:
                    c.number_format = MONEY
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    return ws


def export_xlsx(path: Path, label: str, sales: list[dict], receipts: list[dict], profit: list[ProfitRow],
                labels: dict[str, str], receipt_url) -> Path:
    wb = Workbook()
    active = [r for r in receipts if not r["canceled_at"]]
    ind = sum(r["amount"] for r in active if r["income_type"] == "FROM_INDIVIDUAL")
    leg = sum(r["amount"] for r in active if r["income_type"] != "FROM_INDIVIDUAL")
    _sheet(wb, "Сводка", ["Показатель", "Значение"], [
        ["Период", label],
        ["Доход по действующим чекам", _rub(ind + leg)],
        ["  от физлиц (4 %)", _rub(ind)],
        ["  от организаций и ИП (6 %)", _rub(leg)],
        ["Налог (оценка, без вычета)", _rub(round(ind * 0.04 + leg * 0.06))],
        ["Чеков действующих / аннулированных", f"{len(active)} / {len(receipts) - len(active)}"],
        ["Продаж без чека", sum(1 for s in sales if s["status"] == "new")],
    ], set(), first=True)
    for row in wb["Сводка"].iter_rows(min_row=3, max_row=6, min_col=2, max_col=2):
        for c in row:
            c.number_format = MONEY
    _sheet(wb, "Продажи", ["Дата", "Площадка", "Отправление", "Товар", "Сумма", "Статус", "Чек №"], [
        [s["sale_time"][:10], labels.get(s["source"], s["source"]), s["posting"], s["title"], _rub(s["amount"]),
         STATUS.get(s["status"], s["status"]), s["receipt_id"]] for s in sales], {5})
    _sheet(wb, "Чеки", ["№", "Дата дохода", "Источник", "Наименование", "Сумма", "Покупатель", "ИНН покупателя",
                        "Состояние", "Ссылка"], [
        [r["id"], r["operation_time"][:10], labels.get(r["source"], r["source"]), r["name"], _rub(r["amount"]),
         "физлицо" if r["income_type"] == "FROM_INDIVIDUAL" else (r["client_name"] or "организация / ИП"),
         r["client_inn"], f"аннулирован: {r['cancel_reason']}" if r["canceled_at"] else "действует",
         receipt_url(r)] for r in receipts], {5})
    rows = profit + ([total(profit)] if profit else [])
    _sheet(wb, "Прибыль", ["Артикул", "Товар", "Шт.", "Выручка", "Комиссия", "К выплате", "Себестоимость", "Налог",
                           "Прибыль", "Примечание"], [
        [r.sku, r.name, r.qty, _rub(r.revenue), _rub(r.commission), _rub(r.income), _rub(r.cost), _rub(r.tax),
         _rub(r.profit), "себестоимость указана не для всех товаров" if r.cost_missing else None] for r in rows],
        {4, 5, 6, 7, 8, 9})
    if profit:
        for c in wb["Прибыль"][wb["Прибыль"].max_row]:
            c.font = Font(bold=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path
