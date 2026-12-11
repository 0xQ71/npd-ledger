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
        self.drop_income_response = False   # чек создаётся, но ответ «теряется» (обрыв связи)
        self.incomes: list[dict] = []        # чеки на стороне ФНС
        self.fbo: list[dict] = []
        self.wb_rows: list[dict] = []
        self.ym_orders: list[dict] = []
        self.ym_returns: list[dict] = []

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
            self.incomes.append({"approvedReceiptUuid": f"uuid{self.n}", "name": body["services"][0]["name"],
                                 "totalAmount": float(body["totalAmount"]), "operationTime": body["operationTime"],
                                 "requestTime": body["requestTime"], "incomeType": body["client"]["incomeType"],
                                 "clientInn": body["client"]["inn"], "clientDisplayName": body["client"]["displayName"],
                                 "cancellationInfo": None})
            if self.drop_income_response:
                self.drop_income_response = False
                raise httpx.ReadTimeout("timeout", request=req)
            return httpx.Response(200, json={"approvedReceiptUuid": f"uuid{self.n}"})
        if path == "/api/v1/cancel":
            for i in self.incomes:
                if i["approvedReceiptUuid"] == body["receiptUuid"]:
                    i["cancellationInfo"] = {"comment": body["comment"], "registerTime": body["requestTime"]}
            return httpx.Response(200, json={"incomeInfo": {}})
        if path == "/api/v1/incomes":
            return httpx.Response(200, json={"content": self.incomes, "hasMore": False})
        if path == "/api/v1/taxes":
            return httpx.Response(200, json={"totalForPayment": 0.0, "debt": 0.0, "penalty": 0.0})
        if path == "/v3/posting/fbo/list":
            return httpx.Response(200, json={"postings": self.fbo, "has_next": False, "cursor": ""})
        if path == "/api/v1/supplier/sales":
            assert req.headers["Authorization"] == "wbtoken" and req.url.params["flag"] == "0"
            return httpx.Response(200, json=self.wb_rows)
        if path == "/v1/businesses/77/orders":
            assert req.headers["Api-Key"] == "ymkey" and body["statuses"] == ["DELIVERED"]
            return httpx.Response(200, json={"orders": self.ym_orders, "paging": {}})
        if path == "/v2/campaigns":
            return httpx.Response(200, json={"campaigns": [{"id": 5, "business": {"id": 77}},
                                                           {"id": 6, "business": {"id": 99}}]})
        if path == "/v2/campaigns/5/returns":
            return httpx.Response(200, json={"status": "OK", "result": {"returns": self.ym_returns, "paging": {}}})
        return httpx.Response(404, json={"message": path})


@pytest.fixture
async def env():
    api = FakeApi()
    db = Database(":memory:")
    await db.open()
    http = httpx.AsyncClient(transport=httpx.MockTransport(api.handler))
    nalog = NalogClient("123456789012", "pw", db, http, TZ)
    svc = Service(db, nalog, TZ, markets=[OzonClient("cid", "key", http, fbo=True)],
                  start=date.today() - timedelta(days=10))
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
    res = await svc.sync(fns=False)
    assert sorted(s["posting"] for s in res.new_sales) == ["A-1", "A-2", "A-3"]   # A-3 — со второй страницы
    assert (await svc.sync(fns=False)).new_sales == []                      # повторная синхронизация — без дублей

    pend = await svc.pending()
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
    assert await svc.pending() == []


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
    await svc.sync(fns=False)
    api.fail_income = True
    res = await svc.issue([s["id"] for s in await svc.pending()])
    assert res.receipts == [] and "Сервис недоступен" in res.error
    assert len(await svc.pending()) == 1


async def test_cancel_error_returns_sale_to_pending(env):
    api, svc = env
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    await svc.sync(fns=False)
    rc = (await svc.issue([s["id"] for s in await svc.pending()])).receipts[0]
    rc2 = await svc.cancel(rc["id"], refund=False)
    assert rc2["cancel_reason"] == REASON_ERROR
    assert [b for p, b in api.calls if p == "/api/v1/cancel"][0]["receiptUuid"] == rc["uuid"]
    assert len(await svc.pending()) == 1                         # можно пробить заново
    assert (await svc.stats())["month"] == 0


async def test_return_after_receipt(env):
    api, svc = env
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    await svc.sync(fns=False)
    rc = (await svc.issue([s["id"] for s in await svc.pending()])).receipts[0]
    api.returns = [ret(2, "A-1")]
    res = await svc.sync(fns=False)
    assert len(res.returns) == 1 and res.returns[0].receipt["id"] == rc["id"]
    await svc.cancel(rc["id"], refund=True)
    assert (await svc.db.get_receipt(rc["id"]))["cancel_reason"] == REASON_REFUND
    assert (await svc.sync(fns=False)).returns == []                        # возврат не повторяется


async def test_return_before_receipt_removes_sale(env):
    api, svc = env
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    api.returns = [ret(2, "A-1")]
    res = await svc.sync(fns=False)
    assert res.returns and res.returns[0].receipt is None
    assert await svc.pending() == []


async def test_stats(env):
    api, svc = env
    await svc.manual_receipt(60000, None)
    s = await svc.stats()
    assert s["month"] == 60000 and s["month_tax"] == 2400 and s["limit_left"] == 2_400_000_00 - 60000


async def test_cli_walkthrough(env, monkeypatch, capsys):
    """Проход по меню: запуск → пробить все → чек вручную → статистика → аннулировать → настройки → выход."""
    from npd_ledger.cli import Cli
    api, svc = env
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    answers = iter(["2", "", "д",                 # пробить все непробитые Ozon
                    "3", "600 Бегунок 5 см", "", "д",  # чек вручную, покупатель — физлицо
                    "6",                          # статистика
                    "5", "2", "1", "д",           # аннулировать чек #2 как ошибочный
                    "9", "1", "0",                # включить автопробитие
                    "x", "0"])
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
    await svc.sync(fns=False)
    lims = [b["limit"] for p, b in api.calls if p == "/v4/posting/fbs/list"]
    assert lims and all(0 < x <= 100 for x in lims)



# --- надёжность чеков -----------------------------------------------------
async def test_lost_response_does_not_duplicate(env):
    """ФНС создала чек, но ответ не дошёл: программа находит чек в ФНС и не пробивает второй."""
    api, svc = env
    api.drop_income_response = True
    res = await svc.manual_receipt(60000, "Тест")
    assert res.error is None and res.recovered == 1 and len(res.receipts) == 1
    assert len(income_calls(api)) == 1 and res.receipts[0]["uuid"] == "uuid1"


async def test_reconcile_with_fns(env):
    api, svc = env
    rc = (await svc.manual_receipt(60000, "Тест")).receipts[0]
    sale = (await svc.db.sales_of_receipt(rc["id"]))[0]
    now = datetime.now(TZ).isoformat(timespec="seconds")
    api.incomes.append({"approvedReceiptUuid": "ext1", "name": "Из приложения", "totalAmount": 150.5,
                        "operationTime": now, "incomeType": "FROM_INDIVIDUAL", "cancellationInfo": None})
    api.incomes[0]["cancellationInfo"] = {"comment": REASON_ERROR, "registerTime": now}   # аннулирован в приложении
    res = await svc.reconcile()
    assert (res.imported, res.canceled) == (1, 1)
    assert (await svc.db.get_receipt(rc["id"]))["canceled_at"]
    assert (await svc.db.get_sale(sale["id"]))["status"] == "canceled"          # ручную продажу пробивают заново
    assert (await svc.stats())["month"] == 15050
    assert (await svc.reconcile()).imported == 0                       # повторная сверка ничего не дублирует


async def test_reminders(env):
    api, svc = env
    fixed = datetime(2026, 12, 5, 12, 0, tzinfo=TZ)
    svc.now = lambda: fixed
    await svc.db.add_sale("ozon", "P-1", "P-1", "Товар", 27600, "2026-11-20T12:00:00+03:00")
    await svc.db.kv_set("fns_tax", json.dumps({"at": fixed.isoformat(), "totalForPayment": 110.4}))
    r = await svc.reminders()
    assert any("До 9 декабря" in x and "ноябрь" in x for x in r)
    assert any("110,40 ₽" in x and "до 28 декабря" in x for x in r)
    svc.now = lambda: datetime(2026, 12, 15, tzinfo=TZ)
    assert any("Срок чеков истёк" in x for x in await svc.reminders())


async def test_partial_refund(env):
    api, svc = env
    rc = (await svc.manual_receipt(60000, "Тест")).receipts[0]
    old, new = await svc.partial_refund(rc["id"], 20000)
    assert old["cancel_reason"] == REASON_REFUND and new["amount"] == 40000 and new["name"] == "Тест"
    assert (await svc.db.sales_of_receipt(new["id"]))[0]["status"] == "receipted"
    assert (await svc.stats())["month"] == 40000
    with pytest.raises(ValueError):
        await svc.partial_refund(new["id"], 40000)


async def test_legal_entity_receipt(env):
    from npd_ledger.nalog import Client, valid_inn
    assert valid_inn("7707083893") and valid_inn("500100732259")
    assert not valid_inn("7707083890") and not valid_inn("123")
    api, svc = env
    res = await svc.manual_receipt(100000, "Партия товара", Client("7707083893", "ООО «Ромашка»"))
    body = income_calls(api)[-1]
    assert body["client"] == {"contactPhone": None, "displayName": "ООО «Ромашка»",
                              "incomeType": "FROM_LEGAL_ENTITY", "inn": "7707083893"}
    assert res.receipts[0]["client_inn"] == "7707083893"
    s = await svc.stats()
    assert s["month_legal"] == 100000 and s["month_tax"] == 6000


# --- отчёты ---------------------------------------------------------------
def test_profit_report():
    from npd_ledger.reports import profit_report, total
    items = [{"sku": "b12", "name": "Бегунок 12 см", "qty": 2, "price": 27600, "commission": 12696, "payout": 42504}]
    sales = [{"source": "ozon", "title": "x", "amount": 55200, "receipt_id": 1, "items": json.dumps(items)},
             {"source": "manual", "title": "Рамка", "amount": 60000, "receipt_id": 2, "items": None}]
    rows = profit_report(sales, {"b12": 7677}, {1: "FROM_INDIVIDUAL", 2: "FROM_LEGAL_ENTITY"})
    b12 = next(r for r in rows if r.sku == "b12")
    assert (b12.qty, b12.revenue, b12.income, b12.cost, b12.tax) == (2, 55200, 42504, 15354, 2208)
    assert b12.profit == 42504 - 15354 - 2208 and not b12.cost_missing
    manual = next(r for r in rows if not r.sku)
    assert manual.tax == 3600 and manual.profit == 60000 - 3600
    assert total(rows).profit == b12.profit + manual.profit


async def test_export_xlsx(env, tmp_path):
    from openpyxl import load_workbook
    from npd_ledger.cli import Cli
    api, svc = env
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    await svc.sync(fns=False)
    await svc.issue([s["id"] for s in await svc.pending()])
    await svc.manual_receipt(60000, "Рамка")
    cli = Cli(svc, export_dir=tmp_path)
    label, sales, receipts, rows = await cli._period_data("month")
    from npd_ledger.export import export_xlsx
    from npd_ledger.service import SOURCES_LABEL
    path = export_xlsx(tmp_path / "out.xlsx", label, sales, receipts, rows, SOURCES_LABEL, svc.receipt_url)
    wb = load_workbook(path)
    assert wb.sheetnames == ["Сводка", "Продажи", "Чеки", "Прибыль"]
    assert wb["Сводка"]["B3"].value == 876 and wb["Чеки"].max_row == 3 and wb["Продажи"].max_row == 3


# --- площадки -------------------------------------------------------------
def wb_row(sale_id, srid, price=276.0, for_pay=212.5, date_="2026-12-10T15:00:00"):
    return {"saleID": sale_id, "srid": srid, "priceWithDisc": price, "forPay": for_pay, "date": date_,
            "subject": "Расширитель", "supplierArticle": "b12", "nmId": 1}


def test_parse_wb():
    from npd_ledger.wb import parse_wb
    known = {"old"}
    sales, rets = parse_wb([wb_row("S1", "o1"), wb_row("R1", "o1", price=-276.0), wb_row("R2", "zzz"),
                            wb_row("D1", "o2")], TZ, known)
    assert [(s.ext_id, s.posting, s.amount) for s in sales] == [("S1", "o1", 27600)]
    assert sales[0].items[0]["commission"] == 27600 - 21250 and sales[0].items[0]["payout"] == 21250
    assert [(r.return_id, r.posting, r.amount) for r in rets] == [("R1", "o1", 27600)]


def test_parse_ym():
    from npd_ledger.ym import parse_orders, parse_ym_returns
    now = datetime(2026, 12, 12, tzinfo=TZ)
    o = {"orderId": 101, "status": "DELIVERED", "updateDate": "2026-12-10T10:00:00+03:00",
         "items": [{"offerId": "b12", "offerName": "Бегунок", "count": 2,
                    "prices": {"payment": {"value": 500}, "cashback": {"value": 52}, "subsidy": {"value": 30}}}]}
    sales = parse_orders([o, {**o, "orderId": 102, "status": "CANCELLED"}], TZ, now)
    assert [(s.ext_id, s.amount, s.items[0]["price"], s.items[0]["qty"]) for s in sales] == [("101", 55200, 27600, 2)]
    rets = parse_ym_returns([{"id": 9, "orderId": 101, "returnType": "RETURN", "amount": {"value": 276}},
                             {"id": 10, "orderId": 101, "returnType": "UNREDEEMED", "amount": {"value": 276}}],
                            TZ, {"101"})
    assert [(r.return_id, r.amount) for r in rets] == [("9", 27600)]


async def test_all_markets_sync(env):
    from npd_ledger.wb import WbClient
    from npd_ledger.ym import YmClient
    api, svc = env
    svc.markets += [WbClient("wbtoken", svc.markets[0].http), YmClient("ymkey", "77", svc.markets[0].http)]
    today = datetime.now(TZ).replace(microsecond=0)
    api.fbo = [{**posting("FBO-1"), "status": "delivered"}, {**posting("FBO-2"), "status": "cancelled"}]
    api.wb_rows = [wb_row("S1", "o1", date_=today.replace(tzinfo=None).isoformat())]
    api.ym_orders = [{"orderId": 101, "status": "DELIVERED", "updateDate": today.isoformat(),
                      "items": [{"offerId": "b12", "offerName": "Бегунок", "count": 1,
                                 "prices": {"payment": {"value": 276}, "cashback": {"value": 0}}}]}]
    api.ym_returns = [{"id": 9, "orderId": 101, "returnType": "RETURN", "amount": {"value": 276}}]
    res = await svc.sync(fns=False)
    assert res.errors == []
    assert sorted((s["source"], s["ext_id"]) for s in res.new_sales) == [("ozon", "FBO-1"), ("wb", "S1"), ("ym", "101")]
    assert [(a.source, a.posting) for a in res.returns] == [("ym", "101")]
    assert sorted(s["source"] for s in await svc.pending()) == ["ozon", "wb"]


async def test_market_error_does_not_block_others(env):
    from npd_ledger.wb import WbClient
    api, svc = env
    svc.markets.insert(0, WbClient("wrong", svc.markets[0].http))
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    res = await svc.sync(fns=False)
    assert len(res.errors) == 1 and "Wildberries" in res.errors[0] and len(res.new_sales) == 1


async def test_old_database_is_migrated(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite3"
    con = sqlite3.connect(path)
    con.executescript("""CREATE TABLE receipts (id INTEGER PRIMARY KEY AUTOINCREMENT, uuid TEXT UNIQUE NOT NULL,
        source TEXT NOT NULL, amount INTEGER NOT NULL, name TEXT NOT NULL, operation_time TEXT NOT NULL,
        created_at TEXT NOT NULL, canceled_at TEXT, cancel_reason TEXT);
        INSERT INTO receipts (uuid, source, amount, name, operation_time, created_at)
        VALUES ('u', 'avito_manual', 600, 'x', '2026-12-01T00:00:00+03:00', '2026-12-01');""")
    con.commit()
    con.close()
    db = Database(path)
    await db.open()
    rc = await db.get_receipt(1)
    assert rc["income_type"] == "FROM_INDIVIDUAL" and rc["client_inn"] is None
    await db.close()


async def test_cli_new_features(env, monkeypatch, capsys, tmp_path):
    """Себестоимость → прибыль → Excel → чек компании → частичный возврат."""
    from npd_ledger.cli import Cli
    api, svc = env
    api.delivered = {datetime.now(TZ).date(): [posting("A-1")]}
    answers = iter(["2", "", "д",                                  # пробить Ozon
                    "9", "4", "1 76,77", "", "0",                  # себестоимость b12
                    "7", "1",                                      # прибыль за месяц
                    "8", "1",                                      # Excel за месяц
                    "3", "1000 Партия", "2", "7707083893", "ООО «Ромашка»", "д",   # чек компании
                    "5", "2", "3", "300", "д",                     # частичный возврат 300 из 1000
                    "6", "0"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    await Cli(svc, export_dir=tmp_path).run()
    out = capsys.readouterr().out
    assert "[b12] Бегунок 12 см — 76,77 ₽" in out
    assert "себестоимость 76,77 ₽" in out and "налог 11,04 ₽" in out
    assert "Сохранено:" in out and list(tmp_path.glob("*.xlsx"))
    assert "ООО «Ромашка» (ИНН 7707083893), 6 %" in out
    assert "Чек #2 аннулирован: Возврат средств" in out and "700 ₽" in out
    assert "из них организации и ИП: 700 ₽" in out


async def test_canceled_manual_sale_not_in_profit(env):
    from npd_ledger.cli import Cli
    api, svc = env
    bad = (await svc.manual_receipt(100, "Тест")).receipts[0]
    await svc.manual_receipt(60000, "Рамка")
    await svc.cancel(bad["id"], refund=False)
    assert (await svc.db.sales_of_receipt(bad["id"]))[0]["status"] == "canceled"
    _, sales, _, rows = await Cli(svc)._period_data("month")
    assert [s["amount"] for s in sales] == [60000] and sum(r.revenue for r in rows) == 60000
    assert await svc.pending() == []
