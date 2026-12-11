"""Тесты без сети: Ozon и «Мой налог» подменены httpx.MockTransport."""
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from npd_ledger.cli import parse_numbers
from npd_ledger.db import Database
from npd_ledger.money import parse_manual, rub_str, to_kop
from npd_ledger.nalog import REASON_ERROR, REASON_REFUND, NalogClient
from npd_ledger.ozon import OzonClient, parse_postings, parse_returns
from npd_ledger.service import Service

TZ = ZoneInfo("Europe/Moscow")


def posting(num, price="276.0000", name="Бегунок 12 см", qty=1):
    p = price if isinstance(price, dict) else {"amount": price, "currency": "RUB"}   # v4: money-объект
    return {"posting_number": num, "status": "delivered",
            "products": [{"name": name, "price": p, "quantity": qty, "sku": 1, "offer_id": "b12"}]}


def ret(rid, num, price=276.0):
    return {"id": rid, "posting_number": num, "product": {"name": "Бегунок", "price": {"price": price, "currency_code": "RUB"},
                                                          "quantity": 1}, "logistic": {"return_date": None}}


class FakeApi:
    """Ozon + «Мой налог» в одном транспорте. Записывает все запросы."""

    def __init__(self):
        self.delivered: dict[date, list[dict]] = {}   # день доставки (МСК) → отправления
        self.returns: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.n = 0
        self.expire_token_once = False
        self.fail_income = False

    def handler(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else {}
        path = req.url.path
        self.calls.append((path, body))
        if path == "/v4/posting/fbs/list":
            assert req.headers["Client-Id"] == "cid" and req.headers["Api-Key"] == "key"
            f = body["filter"]
            assert f["statuses"] == ["delivered"] and f["since"] < f["to"]
            day = datetime.fromisoformat(f["last_changed_status_date"]["from"].replace("Z", "+00:00")).astimezone(TZ).date()
            items = self.delivered.get(day, [])
            if not body.get("cursor"):           # первая страница — первое отправление, дальше по курсору
                return httpx.Response(200, json={"postings": items[:1], "has_next": len(items) > 1,
                                                 "cursor": "c1" if len(items) > 1 else ""})
            return httpx.Response(200, json={"postings": items[1:], "has_next": False, "cursor": ""})
        if path == "/v1/returns/list":
            nums = set(body["filter"]["posting_numbers"])
            return httpx.Response(200, json={"returns": [r for r in self.returns if r["posting_number"] in nums],
                                             "has_next": False})
        if path == "/api/v1/auth/lkfl":
            assert body["username"] == "123456789012" and body["password"] == "pw"
            return httpx.Response(200, json={"token": "T1", "refreshToken": "R1",
                                             "tokenExpireIn": (datetime.now(TZ) + timedelta(hours=1)).isoformat()})
        if path == "/api/v1/auth/token":
            assert body["refreshToken"] == "R1"
            return httpx.Response(200, json={"token": "T2", "tokenExpireIn": (datetime.now(TZ) + timedelta(hours=1)).isoformat()})
        if path == "/api/v1/income":
            if self.expire_token_once:
                self.expire_token_once = False
                return httpx.Response(401, json={"message": "expired"})
            if self.fail_income:
                return httpx.Response(422, json={"message": "Сервис недоступен"})
            self.n += 1
            return httpx.Response(200, json={"approvedReceiptUuid": f"uuid{self.n}"})
        if path == "/api/v1/cancel":
            return httpx.Response(200, json={"incomeInfo": {}})
        return httpx.Response(404, json={"message": path})


@pytest.fixture
async def env():
    api = FakeApi()
    db = Database(":memory:")
    await db.open()
    http = httpx.AsyncClient(transport=httpx.MockTransport(api.handler))
    nalog = NalogClient("123456789012", "pw", db, http, TZ)
    svc = Service(db, nalog, TZ, ozon=OzonClient("cid", "key", http), ozon_start=date.today() - timedelta(days=10))
    yield api, svc
    await http.aclose()
    await db.close()


def income_calls(api):
    return [b for p, b in api.calls if p == "/api/v1/income"]


# --- деньги ---------------------------------------------------------------
def test_money():
    assert to_kop("276") == 27600 and to_kop("276,5") == 27650 and to_kop(299.99) == 29999
    assert rub_str(27600) == "276 ₽" and rub_str(123456789) == "1 234 567,89 ₽"
    assert parse_manual("600 Расширители 5 и 7 см") == (60000, "Расширители 5 и 7 см")
    assert parse_manual("600,50") == (60050, None)
    assert parse_manual("600 р. Бегунок") == (60000, "Бегунок") and parse_manual("1 200 руб") == (120000, None)
    assert parse_manual("600 Р5") == (60000, "Р5")
    assert parse_manual("600 5 и 7 см") == (60000, "5 и 7 см")
    with pytest.raises(ValueError):
        parse_manual("Расширители")
    with pytest.raises(ValueError):
        parse_manual("0")


def test_parse_numbers():
    assert parse_numbers("1,3 5-6", 6) == [0, 2, 4, 5]
    assert parse_numbers("7", 6) is None and parse_numbers("абв", 3) is None


# --- Ozon -----------------------------------------------------------------
def test_parse_postings_full_price():
    now = datetime.now(TZ)
    sales = parse_postings([posting("A-1"), posting("A-2", price={"amount": "150", "currency": "RUB"}, qty=2),
                            posting("A-3", price="0")], now)
    assert [(s.posting, s.amount) for s in sales] == [("A-1", 27600), ("A-2", 30000)]
    assert sales[1].title == "Бегунок 12 см ×2"
    rets = parse_returns([ret(7, "A-1")], TZ)
    assert [(r.return_id, r.posting, r.amount) for r in rets] == [("7", "A-1", 27600)]


# --- полный цикл --------------------------------------------------------
async def test_sync_issue_no_duplicates(env):
    api, svc = env
    today = datetime.now(TZ).date()
    api.delivered = {today - timedelta(days=1): [posting("A-1")],
                     today: [posting("A-2", "300", "Бегунок 5 см"), posting("A-3", "276")],
                     today - timedelta(days=30): [posting("OLD", "500")]}   # раньше OZON_START_DATE
    res = await svc.sync_ozon()
    assert sorted(s["posting"] for s in res.new_sales) == ["A-1", "A-2", "A-3"]   # A-3 — со второй страницы
    assert (await svc.sync_ozon()).new_sales == []                      # повторная синхронизация — без дублей

    pend = await svc.pending("ozon")
    out = await svc.issue([s["id"] for s in pend])
    assert out.error is None and len(out.receipts) == 3                 # чек на каждый заказ
    calls = income_calls(api)
    assert len(calls) == 3
    c = calls[0]
    assert c["client"]["incomeType"] == "FROM_INDIVIDUAL" and c["paymentType"] == "WIRE"
    assert c["services"] == [{"name": "Бегунок 12 см", "amount": 276.0, "quantity": 1}]
    assert c["totalAmount"] == "276.00" and c["operationTime"].endswith("+03:00")

    again = await svc.issue([s["id"] for s in pend])                    # двойное нажатие
    assert again.receipts == [] and len(income_calls(api)) == 3
    assert await svc.pending("ozon") == []


async def test_token_refresh_on_401(env):
    api, svc = env
    sid = (await svc.manual_receipt(60000, None)).receipts
    assert sid and api.calls[0][0] == "/api/v1/auth/lkfl"
    api.expire_token_once = True
    res = await svc.manual_receipt(1000, "Тест")
    assert res.error is None and len(res.receipts) == 1
    assert [p for p, _ in api.calls].count("/api/v1/auth/token") == 1
    assert res.receipts[0]["name"] == "Тест"


async def test_error_keeps_sale_pending(env):
    api, svc = env
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    await svc.sync_ozon()
    api.fail_income = True
    res = await svc.issue([s["id"] for s in await svc.pending("ozon")])
    assert res.receipts == [] and "Сервис недоступен" in res.error
    assert len(await svc.pending("ozon")) == 1


async def test_cancel_error_returns_sale_to_pending(env):
    api, svc = env
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    await svc.sync_ozon()
    rc = (await svc.issue([s["id"] for s in await svc.pending("ozon")])).receipts[0]
    rc2 = await svc.cancel(rc["id"], refund=False)
    assert rc2["cancel_reason"] == REASON_ERROR
    assert [b for p, b in api.calls if p == "/api/v1/cancel"][0]["receiptUuid"] == rc["uuid"]
    assert len(await svc.pending("ozon")) == 1                         # можно пробить заново
    assert (await svc.stats())["month"] == 0


async def test_return_after_receipt(env):
    api, svc = env
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    await svc.sync_ozon()
    rc = (await svc.issue([s["id"] for s in await svc.pending("ozon")])).receipts[0]
    api.returns = [ret(2, "A-1")]
    res = await svc.sync_ozon()
    assert len(res.returns) == 1 and res.returns[0].receipt["id"] == rc["id"]
    await svc.cancel(rc["id"], refund=True)
    assert (await svc.db.get_receipt(rc["id"]))["cancel_reason"] == REASON_REFUND
    assert (await svc.sync_ozon()).returns == []                        # возврат не повторяется


async def test_return_before_receipt_removes_sale(env):
    api, svc = env
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    api.returns = [ret(2, "A-1")]
    res = await svc.sync_ozon()
    assert res.returns and res.returns[0].receipt is None
    assert await svc.pending("ozon") == []


async def test_stats(env):
    api, svc = env
    await svc.manual_receipt(60000, None)
    s = await svc.stats()
    assert s["month"] == 60000 and s["month_tax"] == 2400 and s["limit_left"] == 2_400_000_00 - 60000


async def test_cli_walkthrough(env, monkeypatch, capsys):
    """Проход по меню: запуск → пробить все → Авито → статистика → аннулировать → настройки → выход."""
    from npd_ledger.cli import Cli
    api, svc = env
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    answers = iter(["2", "", "д",                 # пробить все непробитые Ozon
                    "3", "600 Бегунок 5 см", "д", # чек Авито вручную
                    "6",                          # статистика
                    "5", "2", "1", "д",           # аннулировать чек #2 как ошибочный
                    "7", "1", "0",                # включить автопробитие
                    "9", "0"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    await Cli(svc).run()
    out = capsys.readouterr().out
    assert "Новых продаж: 1" in out
    assert "Пробито чеков: 1 на 276 ₽" in out
    assert "Пробито чеков: 1 на 600 ₽" in out
    assert "Этот месяц: 876 ₽" in out
    assert "Чек #2 аннулирован: Чек сформирован ошибочно" in out
    assert "Введите цифру из меню" in out
    assert await svc.get("auto_mode") == "1"


def test_start_date_formats():
    from npd_ledger.config import parse_date
    assert parse_date("X", "01.12.2026") == parse_date("X", "2026-12-01") == date(2026, 12, 1)
    with pytest.raises(SystemExit, match="01.12.2026"):
        parse_date("X", "1 декабря")


async def test_failed_manual_sale_not_kept(env):
    api, svc = env
    api.fail_income = True
    res = await svc.manual_receipt(60000, "Тест")
    assert res.error and not res.receipts
    async with svc.db.conn.execute("SELECT COUNT(*) AS n FROM sales") as cur:
        assert (await cur.fetchone())["n"] == 0


async def test_import_session():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else {}
        seen.append((req.url.path, body))
        if req.url.path == "/api/v1/auth/token":
            if body["refreshToken"] != "RB":
                return httpx.Response(401, json={"message": "bad"})
            return httpx.Response(200, json={"token": "TB", "tokenExpireIn": (datetime.now(TZ) + timedelta(hours=1)).isoformat()})
        if req.url.path == "/api/v1/income":
            assert req.headers["Authorization"] == "Bearer TB"
            return httpx.Response(200, json={"approvedReceiptUuid": "u1"})
        return httpx.Response(404)

    from npd_ledger.nalog import NalogAuthError
    db = Database(":memory:")
    await db.open()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        nalog = NalogClient("123456789012", None, db, http, TZ)
        with pytest.raises(NalogAuthError, match="не приняла"):
            await nalog.import_session("WRONG")
        await nalog.import_session('"RB"', "dev123")
        assert seen[-1][1]["deviceInfo"]["sourceDeviceId"] == "dev123"
        assert await db.kv_get("nalog_refresh") == "RB"
        assert await nalog.create_income([("Тест", 100)], datetime.now(TZ)) == "u1"
    await db.close()


def test_ozon_client_id_validation():
    from npd_ledger.config import ozon_client_id
    assert ozon_client_id(' "1234567" ') == "1234567" and ozon_client_id(None) is None
    with pytest.raises(SystemExit, match="должен быть числом"):
        ozon_client_id("Мой ключ")


async def test_ozon_v4_limit(env):
    api, svc = env
    await svc.sync_ozon()
    lims = [b["limit"] for p, b in api.calls if p == "/v4/posting/fbs/list"]
    assert lims and all(0 < x <= 100 for x in lims)

