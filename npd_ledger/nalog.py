"""Клиент REST API веб-кабинета «Мой налог» (lknpd.nalog.ru/api/v1).

API неофициальный: это тот же API, которым пользуется сайт lknpd.nalog.ru. ФНС может изменить его без
предупреждения — тогда ошибки будут видны в логе и в консоли.
"""
import logging
import uuid as uuidlib
from datetime import datetime, timedelta, timezone

import httpx

from .db import Database
from .money import kop_to_decimal

log = logging.getLogger(__name__)

BASE = "https://lknpd.nalog.ru/api/v1/"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) npd-ledger/1.0"

REASON_ERROR = "Чек сформирован ошибочно"
REASON_REFUND = "Возврат средств"


class NalogError(Exception):
    pass


class NalogAuthError(NalogError):
    pass


def _error_text(r: httpx.Response) -> str:
    try:
        data = r.json()
        msg = data.get("message") or data.get("code") or r.text
    except ValueError:
        msg = r.text
    return f"HTTP {r.status_code}: {str(msg)[:300]}"


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class NalogClient:
    def __init__(self, inn: str, password: str | None, db: Database, http: httpx.AsyncClient, tz):
        """Вход: по ИНН и паролю (password) либо сессией, перенесённой из браузера (import_session)."""
        self.inn, self.password, self.db, self.http, self.tz = inn, password, db, http, tz

    # --- авторизация -----------------------------------------------------
    async def _device_info(self) -> dict:
        dev = await self.db.kv_get("nalog_device_id")
        if not dev:
            dev = uuidlib.uuid4().hex[:21]
            await self.db.kv_set("nalog_device_id", dev)
        return {"sourceDeviceId": dev, "sourceType": "WEB", "appVersion": "1.0.0",
                "metaDetails": {"userAgent": UA}}

    async def _save_tokens(self, data: dict) -> None:
        if not data.get("token"):
            raise NalogAuthError(f"в ответе нет token: {str(data)[:200]}")
        await self.db.kv_set("nalog_token", data["token"])
        await self.db.kv_set("nalog_token_exp", data.get("tokenExpireIn"))
        if data.get("refreshToken"):
            await self.db.kv_set("nalog_refresh", data["refreshToken"])

    async def login(self) -> None:
        if not self.password:
            raise NalogAuthError("Нет входа в «Мой налог»: перенесите сессию из браузера (пункт 8 меню) "
                                 "или укажите NALOG_PASSWORD в .env")
        log.info("Мой налог: вход по ИНН и паролю")
        r = await self.http.post(BASE + "auth/lkfl", json={
            "username": self.inn, "password": self.password, "deviceInfo": await self._device_info()},
            headers=self._headers())
        if r.status_code != 200:
            raise NalogAuthError("Не удалось войти в «Мой налог»: " + _error_text(r))
        await self._save_tokens(r.json())

    async def import_session(self, refresh_token: str, device_id: str | None = None) -> None:
        """Перенос входа из браузера: пользователь сам входит на lknpd.nalog.ru (например, через Госуслуги)
        и вставляет refresh.token и sourceDeviceId — программа получает по ним свой токен доступа."""
        refresh_token = refresh_token.strip().strip('"')
        if device_id:
            await self.db.kv_set("nalog_device_id", device_id.strip().strip('"'))
        r = await self.http.post(BASE + "auth/token", json={
            "deviceInfo": await self._device_info(), "refreshToken": refresh_token}, headers=self._headers())
        if r.status_code != 200:
            raise NalogAuthError("ФНС не приняла refresh.token: " + _error_text(r))
        data = r.json()
        data.setdefault("refreshToken", refresh_token)
        await self._save_tokens(data)
        log.info("Мой налог: вход перенесён из браузера")

    async def _refresh(self) -> None:
        rt = await self.db.kv_get("nalog_refresh")
        if rt:
            r = await self.http.post(BASE + "auth/token", json={
                "deviceInfo": await self._device_info(), "refreshToken": rt}, headers=self._headers())
            if r.status_code == 200:
                log.info("Мой налог: токен обновлён")
                await self._save_tokens(r.json())
                return
            log.warning("Мой налог: refresh не прошёл (%s), вхожу заново", _error_text(r))
        await self.login()

    async def _token(self) -> str:
        tok = await self.db.kv_get("nalog_token")
        if not tok:
            await self.login()
            return await self.db.kv_get("nalog_token")
        exp = await self.db.kv_get("nalog_token_exp")
        if exp:
            try:
                if datetime.fromisoformat(exp) - timedelta(seconds=60) <= datetime.now(timezone.utc):
                    await self._refresh()
                    return await self.db.kv_get("nalog_token")
            except ValueError:
                pass
        return tok

    @staticmethod
    def _headers(token: str | None = None) -> dict:
        h = {"Accept": "application/json, text/plain, */*", "Content-Type": "application/json",
             "Referer": "https://lknpd.nalog.ru/", "User-Agent": UA}
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    async def _call(self, method: str, path: str, json: dict | None = None) -> dict:
        r = None
        for attempt in range(2):
            token = await self._token()
            r = await self.http.request(method, BASE + path, json=json, headers=self._headers(token))
            if r.status_code == 401 and attempt == 0:
                log.info("Мой налог: 401, обновляю токен")
                await self._refresh()
                continue
            break
        if r.status_code >= 400:
            raise NalogError(_error_text(r))
        return r.json() if r.content else {}

    # --- чеки -------------------------------------------------------------
    async def create_income(self, services: list[tuple[str, int]], operation_time: datetime) -> str:
        """Чек «доход от физлица» (4 %). services: [(наименование, сумма в копейках)]. → approvedReceiptUuid."""
        if not services:
            raise ValueError("пустой чек")
        total = sum(a for _, a in services)
        body = {
            "paymentType": "WIRE",
            "ignoreMaxTotalIncomeRestriction": False,
            "client": {"contactPhone": None, "displayName": None, "incomeType": "FROM_INDIVIDUAL", "inn": None},
            "requestTime": iso(datetime.now(self.tz)),
            "operationTime": iso(operation_time.astimezone(self.tz)),
            "services": [{"name": n[:256], "amount": float(kop_to_decimal(a)), "quantity": 1} for n, a in services],
            "totalAmount": str(kop_to_decimal(total)),
        }
        data = await self._call("POST", "income", body)
        uuid = data.get("approvedReceiptUuid")
        if not uuid:
            raise NalogError(f"ФНС не вернула номер чека: {str(data)[:300]}")
        log.info("Чек создан: %s на %s", uuid, body["totalAmount"])
        return uuid

    async def cancel(self, receipt_uuid: str, reason: str) -> None:
        now = iso(datetime.now(self.tz))
        await self._call("POST", "cancel", {"operationTime": now, "requestTime": now, "comment": reason,
                                            "receiptUuid": receipt_uuid, "partnerCode": None})
        log.info("Чек аннулирован: %s (%s)", receipt_uuid, reason)

    def receipt_url(self, receipt_uuid: str) -> str:
        return f"{BASE}receipt/{self.inn}/{receipt_uuid}/print"
