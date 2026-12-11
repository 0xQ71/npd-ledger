"""Деньги храним в копейках (int), чтобы не ловить ошибки округления float."""
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


def to_kop(value) -> int:
    """Рубли (число или строка '600', '600,50') → копейки."""
    try:
        d = Decimal(str(value).replace(",", ".").replace(" ", ""))
    except InvalidOperation as e:
        raise ValueError(f"не похоже на сумму: {value!r}") from e
    return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def rub_str(kop: int) -> str:
    """Копейки → '1 234,50 ₽' (без копеек, если их нет)."""
    sign = "−" if kop < 0 else ""
    kop = abs(kop)
    r, k = divmod(kop, 100)
    s = f"{r:,}".replace(",", " ")
    return f"{sign}{s},{k:02d} ₽" if k else f"{sign}{s} ₽"


def kop_to_decimal(kop: int) -> Decimal:
    return (Decimal(kop) / 100).quantize(Decimal("0.01"))


# «р», «руб» и «₽» после суммы — валюта, но только отдельным словом: «600 Рамка» — это название
_MANUAL = re.compile(r"^\s*((?:\d{1,3}(?: \d{3})+|\d+)(?:[.,]\d{1,2})?)\s*(?:(?:₽|руб\.?|р\.?)(?=\s|$))?\s*(.*?)\s*$", re.S | re.I)


def parse_manual(text: str) -> tuple[int, str | None]:
    """'600 Рамка для фото 10×15' → (60000, 'Рамка для фото 10×15'). Сумма должна быть > 0."""
    m = _MANUAL.match(text or "")
    if not m:
        raise ValueError("Начните сообщение с суммы, например: 600 Рамка для фото 10×15")
    kop = to_kop(m.group(1))
    if kop <= 0:
        raise ValueError("Сумма должна быть больше нуля")
    return kop, (m.group(2) or None)
