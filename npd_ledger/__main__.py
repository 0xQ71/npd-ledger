"""Запуск: python -m npd_ledger"""
import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler

import httpx

from .cli import Cli
from .config import ROOT, load_config
from .db import Database
from .nalog import NalogClient
from .ozon import OzonClient
from .service import Service


def setup_logging() -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    fh = RotatingFileHandler(ROOT / "logs" / "npd-ledger.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[fh])
    logging.getLogger("httpx").setLevel(logging.WARNING)   # не пишем в лог URL и заголовки запросов


async def main() -> None:
    cfg = load_config()
    db = Database(cfg.db_path)
    await db.open()
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as http:
        nalog = NalogClient(cfg.nalog_inn, cfg.nalog_password, db, http, cfg.tz)
        ozon = OzonClient(cfg.ozon_client_id, cfg.ozon_api_key, http) if cfg.ozon_client_id and cfg.ozon_api_key else None
        service = Service(db, nalog, cfg.tz, ozon=ozon, ozon_start=cfg.ozon_start_date)
        try:
            await Cli(service).run()
        finally:
            await db.close()


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    setup_logging()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
