"""Настройки из .env."""
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

# Папка программы: рядом с npd-ledger.exe (сборка PyInstaller) или корень репозитория.
ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Config:
    nalog_inn: str
    nalog_password: str | None
    ozon_client_id: str | None
    ozon_api_key: str | None
    ozon_fbo: bool
    wb_token: str | None
    ym_api_key: str | None
    ym_business_id: str | None
    start_date: date | None
    db_path: Path
    tz: ZoneInfo


def _req(name: str) -> str:
    v = os.getenv(name, "").strip()
    if not v:
        hint = "" if (ROOT / ".env").exists() else \
            f" Файла .env нет: скопируйте .env.example в {ROOT / '.env'} и заполните."
        raise SystemExit(f"В .env не задан {name}.{hint}")
    return v


def _opt(name: str) -> str | None:
    return os.getenv(name, "").strip() or None


def parse_date(name: str, value: str) -> date:
    """Дата из .env: 01.12.2026 или 2026-12-01."""
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise SystemExit(f"{name}={value} — не понял дату. Пишите как 01.12.2026 или 2026-12-01")


def ozon_client_id(raw: str | None) -> str | None:
    """Client ID Ozon — целое число. Пробелы и кавычки по краям убираем, остальное — понятная ошибка."""
    if not raw:
        return None
    v = raw.strip().strip('"\'').strip()
    if not v.isdigit():
        raise SystemExit("OZON_CLIENT_ID должен быть числом, например 1234567. Это «Client ID» из Ozon Seller → "
                         "Настройки → Seller API (не название ключа и не сам API-ключ). Сейчас там "
                         f"{len(v)} символов, из них не цифр: {sum(not c.isdigit() for c in v)}.")
    return v


def _clean(v: str | None) -> str | None:
    return (v or "").strip('"\'').strip() or None


def _digits(name: str, v: str | None) -> str | None:
    v = _clean(v)
    if v and not v.isdigit():
        raise SystemExit(f"{name} должен быть числом")
    return v


def load_config() -> Config:
    load_dotenv(ROOT / ".env")
    tz = ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow"))
    start = _opt("START_DATE") or _opt("OZON_START_DATE")      # OZON_START_DATE — прежнее название
    return Config(
        nalog_inn=_req("NALOG_INN"),
        nalog_password=_opt("NALOG_PASSWORD"),
        ozon_client_id=ozon_client_id(_opt("OZON_CLIENT_ID")),
        ozon_api_key=_clean(_opt("OZON_API_KEY")),
        ozon_fbo=(_opt("OZON_FBO") or "").lower() in ("1", "true", "yes", "да"),
        wb_token=_clean(_opt("WB_API_TOKEN")),
        ym_api_key=_clean(_opt("YM_API_KEY")),
        ym_business_id=_digits("YM_BUSINESS_ID", _opt("YM_BUSINESS_ID")),
        # продажи раньше этой даты программа не трогает (чтобы не задвоить чеки, пробитые вручную раньше)
        start_date=parse_date("START_DATE", start) if start else None,  # None — дата первого запуска
        db_path=ROOT / os.getenv("DB_PATH", "data/npd.sqlite3"),
        tz=tz,
    )
