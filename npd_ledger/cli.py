"""Консольное меню: при запуске программа проверяет площадки и «Мой налог», дальше управление цифрами."""
import asyncio
import logging
import webbrowser
from pathlib import Path

from .money import parse_manual, rub_str, to_kop
from .nalog import Client, valid_inn
from .reports import profit_report, total
from .service import SOURCES_LABEL, IssueResult, ReturnAlert, Service

log = logging.getLogger(__name__)
LINE = "─" * 64


async def ask(prompt: str) -> str:
    try:
        return (await asyncio.to_thread(input, prompt)).strip()
    except EOFError:
        return "0"


async def yes(prompt: str) -> bool:
    return (await ask(prompt + " [д/н]: ")).lower() in ("д", "да", "y", "yes", "l")


def src(s: str) -> str:
    return SOURCES_LABEL.get(s, s)


def sale_line(n: int, s: dict) -> str:
    post = f" · {s['posting']}" if s.get("posting") else ""
    return (f"  {n:>2}. {s['sale_time'][:10]} · {src(s['source'])}{post} — {rub_str(s['amount'])}\n"
            f"      {s['title'] or 'без названия'}")


def receipt_line(service: Service, rc: dict) -> str:
    st = f"АННУЛИРОВАН ({rc['cancel_reason']})" if rc["canceled_at"] else "действует"
    buyer = "" if rc.get("income_type", "FROM_INDIVIDUAL") == "FROM_INDIVIDUAL" else \
        f" · {rc.get('client_name') or 'организация'} (ИНН {rc.get('client_inn')}), 6 %"
    return (f"  #{rc['id']:<4} {rc['operation_time'][:10]} · {src(rc['source'])} · "
            f"{rub_str(rc['amount'])} · {st}{buyer}\n        {rc['name']}\n        {service.receipt_url(rc)}")


def print_issue(service: Service, res: IssueResult) -> None:
    if res.receipts:
        print(f"\n✅ Пробито чеков: {len(res.receipts)} на {rub_str(sum(r['amount'] for r in res.receipts))}")
        for rc in res.receipts:
            print(receipt_line(service, rc))
    if res.recovered:
        print(f"ℹ️  Связь с ФНС прерывалась, но чеки создались ({res.recovered} шт.) — повторно не пробивал.")
    if res.error:
        print(f"\n⚠️  Ошибка ФНС: {res.error}\n    Непробитые продажи остались в списке — можно повторить.")
    if not res.receipts and not res.error:
        print("\nНечего пробивать — все выбранные продажи уже обработаны.")


def print_return(a: ReturnAlert) -> None:
    print(f"\n↩️  Возврат {src(a.source)}: отправление {a.posting}, {rub_str(a.amount)}")
    print(f"    {a.note}")
    if a.receipt:
        print(f"    Чек #{a.receipt['id']} — пункт 5.")


def parse_numbers(text: str, n: int) -> list[int] | None:
    """'1,3 5-7' → индексы (с нуля). None — если ввод некорректный."""
    out: set[int] = set()
    for part in text.replace(",", " ").split():
        if "-" in part:
            a, _, b = part.partition("-")
            if not (a.isdigit() and b.isdigit()):
                return None
            out.update(range(int(a), int(b) + 1))
        elif part.isdigit():
            out.add(int(part))
        else:
            return None
    if not out or min(out) < 1 or max(out) > n:
        return None
    return sorted(i - 1 for i in out)


def parse_rub(text: str) -> int | None:
    try:
        v = to_kop(text.replace(" ", "").replace(",", ".").rstrip("₽р.").strip())
    except Exception:
        return None
    return v if v > 0 else None


class Cli:
    def __init__(self, service: Service, export_dir: Path | None = None):
        self.s = service
        self.export_dir = export_dir or Path("exports")

    # --- «Мой налог» ------------------------------------------------------
    async def nalog_login(self) -> None:
        n = self.s.nalog
        print("\nВход в «Мой налог»:\n"
              "  1. Перенести сессию из браузера (refresh.token)\n"
              "  2. По ИНН и паролю (NALOG_PASSWORD из .env)\n"
              "  0. Назад")
        c = await ask("> ")
        try:
            if c == "1":
                print("В консоли браузера (F12 → Console) на lknpd.nalog.ru выполните:\n"
                      "   copy(sessionStorage.getItem('refresh.token'))\n"
                      "и вставьте сюда (Ctrl+V или правая кнопка мыши).")
                rt = await ask("refresh.token (Enter — отмена): ")
                if not rt:
                    return
                print("Теперь выполните в консоли:  copy(localStorage.getItem('sourceDeviceId'))")
                dev = await ask("sourceDeviceId (Enter — пропустить): ")
                await n.import_session(rt, dev or None)
            elif c == "2":
                await n.login()
            else:
                return
        except Exception as e:
            log.exception("nalog login")
            print(f"⚠️  Не удалось войти: {e}")
            return
        print("✅ Вход в «Мой налог» выполнен. Дальше программа будет продлевать его сама.")

    # --- синхронизация ----------------------------------------------------
    async def sync(self) -> None:
        names = ", ".join(m.label for m in self.s.markets)
        fns = await self.s.nalog.has_session()
        if not names and not fns:
            print("\nМаркетплейсы не подключены (см. .env), вход в «Мой налог» не выполнен (меню 9 → 5).")
            return
        print(f"\n⏳ Проверяю {' и '.join(x for x in (names, '«Мой налог»' if fns else '') if x)}…")
        res = await self.s.sync(fns=fns)
        if names:
            print(f"Новых продаж: {len(res.new_sales)}" + (f", возвратов: {len(res.returns)}" if res.returns else ""))
        for a in res.returns:
            print_return(a)
        if res.fns and (res.fns.imported or res.fns.canceled):
            print(f"«Мой налог»: подтянуто чеков, созданных вне программы: {res.fns.imported}; "
                  f"аннулированных там: {res.fns.canceled}.")
        for e in res.errors:
            print(f"⚠️  {e}")
        if res.new_sales and await self.s.get("auto_mode") == "1":
            print("Автопробитие включено — пробиваю чеки по новым продажам…")
            print_issue(self.s, await self.s.issue([x["id"] for x in res.new_sales]))

    async def pending_menu(self) -> None:
        sales = await self.s.pending()
        if not sales:
            print("\nНепробитых продаж нет ✅")
            return
        print(f"\nНепробитые продажи: {len(sales)} на {rub_str(sum(x['amount'] for x in sales))}")
        for i, x in enumerate(sales, 1):
            print(sale_line(i, x))
        print("\n  Enter — пробить ВСЕ   ·   номера (1,3 5-7) — пробить выбранные\n"
              "  п номера — пропустить (чек уже пробит вручную)   ·   0 — назад")
        cmd = await ask("> ")
        if cmd == "0":
            return
        skip = cmd.lower().startswith("п")
        if skip:
            cmd = cmd[1:].strip()
        idx = list(range(len(sales))) if not cmd else parse_numbers(cmd, len(sales))
        if idx is None:
            print("Не понял номера.")
            return
        chosen = [sales[i] for i in idx]
        total_ = rub_str(sum(x["amount"] for x in chosen))
        if skip:
            if await yes(f"Пропустить {len(chosen)} продаж на {total_}? Программа больше не будет их предлагать"):
                await self.s.skip([x["id"] for x in chosen])
                print("Пропущено.")
            return
        if await yes(f"Пробить {len(chosen)} чек(ов) на {total_} (доход от физлица, 4 %)?"):
            print_issue(self.s, await self.s.issue([x["id"] for x in chosen]))

    # --- чек вручную -----------------------------------------------------
    async def ask_client(self) -> Client | None | bool:
        """→ None — физлицо, Client — организация/ИП, False — отмена."""
        c = await ask("Покупатель: Enter — физлицо (4 %), 2 — организация или ИП (6 %): ")
        if c != "2":
            return None
        inn = await ask("ИНН покупателя (10 или 12 цифр): ")
        if not valid_inn(inn):
            print("⚠️  ИНН некорректный (неверная длина или контрольная сумма).")
            return False
        name = await ask("Название покупателя (например, ООО «Ромашка» или ИП Иванов И. И.): ")
        if not name:
            return False
        return Client(inn, name)

    async def manual(self) -> None:
        print("\nЧек вручную — для любой продажи: Авито, соцсети, при встрече и т. д.\n"
              "В чек идёт вся сумма, полученная за товар (без доставки, комиссии площадок не вычитаются).\n"
              "Введите сумму и, если нужно, наименование: 600   или   600 Рамка для фото 10×15\n"
              "Пустая строка — назад.")
        text = await ask("> ")
        if not text:
            return
        try:
            amount, name = parse_manual(text)
        except ValueError as e:
            print(f"⚠️  {e}")
            return
        client = await self.ask_client()
        if client is False:
            return
        name = name or await self.s.get("default_name")
        who = f"{client.name}, ИНН {client.inn} (6 %)" if client else "физлицо (4 %)"
        print(f"\nЧек: {rub_str(amount)} — {name}\nПокупатель: {who}. Безналичный расчёт, дата — сейчас.")
        if await yes("Пробить?"):
            res = await self.s.manual_receipt(amount, name, client)
            if res.error:
                print(f"\n⚠️  Ошибка ФНС: {res.error}\n    Чек не пробит, ничего не сохранено — можно повторить.")
            else:
                print_issue(self.s, res)

    # --- чеки -------------------------------------------------------------
    async def history(self) -> list[dict]:
        rcs = await self.s.db.recent_receipts(10)
        if not rcs:
            print("\nЧеков пока нет.")
            return []
        print("\nПоследние чеки:")
        for rc in rcs:
            print(receipt_line(self.s, rc))
        return rcs

    async def open_receipt(self) -> None:
        if not await self.history():
            return
        num = await ask("\nНомер чека, чтобы открыть его в браузере (Enter — назад): #")
        if num.isdigit():
            rc = await self.s.db.get_receipt(int(num))
            if rc:
                webbrowser.open(self.s.receipt_url(rc))
            else:
                print("Нет такого чека.")

    async def cancel(self) -> None:
        if not await self.history():
            return
        num = await ask("\nНомер чека (Enter — назад): #")
        if not num.isdigit():
            return
        rc = await self.s.db.get_receipt(int(num))
        if not rc or rc["canceled_at"]:
            print("Нет такого действующего чека.")
            return
        print(f"\nЧек #{rc['id']} на {rub_str(rc['amount'])}. Что сделать:\n"
              "  1. Аннулировать: чек сформирован ошибочно (продажа вернётся в список непробитых)\n"
              "  2. Аннулировать: возврат средств (весь товар вернули)\n"
              "  3. Частичный возврат: аннулировать и пробить новый чек на остаток\n"
              "  0. Назад")
        reason = await ask("> ")
        try:
            if reason in ("1", "2"):
                if await yes("Аннулировать?"):
                    rc = await self.s.cancel(rc["id"], refund=(reason == "2"))
                    print(f"❌ Чек #{rc['id']} аннулирован: {rc['cancel_reason']}")
            elif reason == "3":
                ref = parse_rub(await ask("Сумма возврата, ₽: "))
                if not ref or ref >= rc["amount"]:
                    print(f"⚠️  Нужна сумма больше 0 и меньше {rub_str(rc['amount'])}.")
                    return
                if await yes(f"Аннулировать чек #{rc['id']} и пробить новый на {rub_str(rc['amount'] - ref)}?"):
                    old, new = await self.s.partial_refund(rc["id"], ref)
                    print(f"❌ Чек #{old['id']} аннулирован: {old['cancel_reason']}")
                    print(f"✅ Новый чек:\n{receipt_line(self.s, new)}")
        except Exception as e:
            log.exception("cancel")
            print(f"⚠️  Не удалось: {e}")

    # --- статистика и отчёты ---------------------------------------------
    async def stats(self) -> None:
        s = await self.s.stats()

        def legal(k: str) -> str:
            return f" (из них организации и ИП: {rub_str(s[k + '_legal'])})" if s[k + "_legal"] else ""
        print(f"\nДействующие чеки:\n"
              f"  Этот месяц: {rub_str(s['month'])}{legal('month')}, налог ≈ {rub_str(s['month_tax'])}\n"
              f"  Этот год:   {rub_str(s['year'])}{legal('year')}, налог ≈ {rub_str(s['year_tax'])}\n"
              f"  До лимита НПД 2 400 000 ₽: {rub_str(s['limit_left'])}\n"
              f"  Непробитых продаж маркетплейсов: {s['pending']}\n"
              "  (Налог — оценка без вычета 10 000 ₽.)")
        t = s["fns_tax"]
        if t:
            print(f"\nПо данным «Мой налог» на {t['at'][:16].replace('T', ' ')}:\n"
                  f"  К уплате: {rub_str(to_kop(t.get('totalForPayment') or 0))}"
                  + (f", задолженность: {rub_str(to_kop(t['debt']))}" if t.get("debt") else "")
                  + (f", пени: {rub_str(to_kop(t['penalty']))}" if t.get("penalty") else "")
                  + (f", переплата: {rub_str(to_kop(t['overpayment']))}" if t.get("overpayment") else ""))

    async def ask_period(self) -> str | None:
        c = await ask("Период: 1 — этот месяц, 2 — прошлый месяц, 3 — этот год, 4 — всё время, 0 — назад: ")
        return {"1": "month", "2": "prev", "3": "year", "4": "all"}.get(c)

    async def _period_data(self, kind: str):
        a, b, label = self.s.period(kind)
        sales = await self.s.db.sales_between(self.s._iso(a), self.s._iso(b))
        receipts = await self.s.db.receipts_between(self.s._iso(a), self.s._iso(b))
        types = {r["id"]: r["income_type"] for r in receipts}
        for s in sales:          # чек продажи мог быть пробит в другом периоде
            if s["receipt_id"] and s["receipt_id"] not in types:
                rc = await self.s.db.get_receipt(s["receipt_id"])
                types[s["receipt_id"]] = rc["income_type"] if rc else "FROM_INDIVIDUAL"
        rows = profit_report(sales, await self.s.db.costs(), types)
        return label, sales, receipts, rows

    async def profit(self) -> None:
        kind = await self.ask_period()
        if not kind:
            return
        label, _, _, rows = await self._period_data(kind)
        if not rows:
            print(f"\nПродаж за период «{label}» нет.")
            return
        print(f"\nПрибыль за {label}:")
        for r in rows + [total(rows)]:
            sku = f" [{r.sku}]" if r.sku else ""
            print(f"  {r.name}{sku}\n"
                  f"     {r.qty} шт. · выручка {rub_str(r.revenue)} · к выплате {rub_str(r.income)} · "
                  f"себестоимость {rub_str(r.cost)}{' (не для всех)' if r.cost_missing else ''} · "
                  f"налог {rub_str(r.tax)} → прибыль {rub_str(r.profit)}")
        print("\n  К выплате — по данным площадки; если площадка ещё не посчитала — выручка минус комиссия.\n"
              "  Логистика и прочие удержания, которых нет в выплате, не учтены.")
        if any(r.cost_missing for r in rows):
            print("  Себестоимость задаётся в меню 9 → 4.")

    async def export(self) -> None:
        kind = await self.ask_period()
        if not kind:
            return
        from .export import export_xlsx
        label, sales, receipts, rows = await self._period_data(kind)
        path = self.export_dir / f"npd-ledger {label}.xlsx"
        try:
            export_xlsx(path, label, sales, receipts, rows, SOURCES_LABEL, self.s.receipt_url)
        except PermissionError:
            print(f"⚠️  Не удалось записать {path} — файл открыт в Excel? Закройте его и повторите.")
            return
        print(f"📄 Сохранено: {path.resolve()}")

    # --- настройки --------------------------------------------------------
    async def costs(self) -> None:
        while True:
            skus = await self.s.db.known_skus()
            if not skus:
                print("\nАртикулы появятся после первых продаж на маркетплейсах.")
                return
            costs = await self.s.db.costs()
            print("\nСебестоимость единицы товара:")
            for i, (sku, name) in enumerate(skus, 1):
                c = rub_str(costs[sku]) if sku in costs else "не указана"
                print(f"  {i:>2}. [{sku}] {name} — {c}")
            cmd = await ask("Номер и сумма (например: 1 45,90), номер и «-» — удалить, Enter — назад: ")
            if not cmd:
                return
            num, _, val = cmd.partition(" ")
            if not num.isdigit() or not 1 <= int(num) <= len(skus):
                print("Не понял номер.")
                continue
            sku = skus[int(num) - 1][0]
            if val.strip() == "-":
                await self.s.db.set_cost(sku, None)
                continue
            v = parse_rub(val)
            if v is None:
                print("Не понял сумму.")
                continue
            await self.s.db.set_cost(sku, v)

    async def settings(self) -> None:
        while True:
            auto = await self.s.get("auto_mode") == "1"
            titles = await self.s.get("name_source") == "title"
            print(f"\nНастройки:\n"
                  f"  1. Новые продажи при запуске: {'пробивать автоматически' if auto else 'ждать подтверждения'}\n"
                  f"  2. Наименование в чеке: {'название товара из заказа' if titles else 'по умолчанию'}\n"
                  f"  3. Наименование по умолчанию: {await self.s.get('default_name')}\n"
                  "  4. Себестоимость товаров (для отчёта о прибыли)\n"
                  "  5. Вход в «Мой налог»\n"
                  "  0. Назад")
            c = await ask("> ")
            if c == "1":
                await self.s.put("auto_mode", "0" if auto else "1")
            elif c == "2":
                await self.s.put("name_source", "default" if titles else "title")
            elif c == "3":
                name = await ask("Новое наименование: ")
                if 0 < len(name) <= 256:
                    await self.s.put("default_name", name)
            elif c == "4":
                await self.costs()
            elif c == "5":
                await self.nalog_login()
            else:
                return

    # --- главный цикл -----------------------------------------------------
    async def run(self) -> None:
        print("npd-ledger — чеки «Мой налог» для самозанятых")
        try:
            await self.sync()
        except Exception as e:
            log.exception("sync")
            print(f"⚠️  {e}")
        actions = {"1": self.sync, "2": self.pending_menu, "3": self.manual, "4": self.open_receipt,
                   "5": self.cancel, "6": self.stats, "7": self.profit, "8": self.export, "9": self.settings}
        while True:
            pend = await self.s.pending()
            print(f"\n{LINE}\nНепробитых продаж: {len(pend)}"
                  + (f" на {rub_str(sum(x['amount'] for x in pend))}" if pend else ""))
            for r in await self.s.reminders():
                print(r)
            print("  1. Проверить новые продажи на маркетплейсах\n"
                  "  2. Пробить чеки по продажам маркетплейсов\n"
                  "  3. Пробить чек вручную (Авито, соцсети, при встрече…)\n"
                  "  4. История чеков / открыть чек\n"
                  "  5. Аннулировать чек или оформить частичный возврат\n"
                  "  6. Статистика и налог\n"
                  "  7. Отчёт о прибыли по товарам\n"
                  "  8. Выгрузка в Excel\n"
                  "  9. Настройки, себестоимость, вход в «Мой налог»\n"
                  "  0. Выход")
            c = await ask("> ")
            if c == "0":
                return
            act = actions.get(c)
            if not act:
                print("Введите цифру из меню.")
                continue
            try:
                await act()
            except Exception as e:   # сеть, ФНС, площадки — показываем и остаёмся в меню
                log.exception("Ошибка в пункте %s", c)
                print(f"⚠️  Ошибка: {e}")
