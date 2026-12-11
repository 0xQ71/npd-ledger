"""Консольное меню: при запуске программа проверяет Ozon, дальше управление цифрами."""
import asyncio
import logging
import webbrowser

from .money import parse_manual, rub_str
from .service import SOURCES_LABEL, IssueResult, ReturnAlert, Service

log = logging.getLogger(__name__)
LINE = "─" * 60


async def ask(prompt: str) -> str:
    try:
        return (await asyncio.to_thread(input, prompt)).strip()
    except EOFError:
        return "0"


async def yes(prompt: str) -> bool:
    return (await ask(prompt + " [д/н]: ")).lower() in ("д", "да", "y", "yes", "l")


def sale_line(n: int, s: dict) -> str:
    post = f" · {s['posting']}" if s.get("posting") else ""
    return f"  {n:>2}. {s['sale_time'][:10]}{post} — {rub_str(s['amount'])}\n      {s['title'] or 'без названия'}"


def receipt_line(service: Service, rc: dict) -> str:
    st = f"АННУЛИРОВАН ({rc['cancel_reason']})" if rc["canceled_at"] else "действует"
    return (f"  #{rc['id']:<4} {rc['operation_time'][:10]} · {SOURCES_LABEL.get(rc['source'], rc['source'])} · "
            f"{rub_str(rc['amount'])} · {st}\n        {rc['name']}\n        {service.receipt_url(rc)}")


def print_issue(service: Service, res: IssueResult) -> None:
    if res.receipts:
        print(f"\n✅ Пробито чеков: {len(res.receipts)} на {rub_str(sum(r['amount'] for r in res.receipts))}")
        for rc in res.receipts:
            print(receipt_line(service, rc))
    if res.error:
        print(f"\n⚠️  Ошибка ФНС: {res.error}\n    Непробитые продажи остались в списке — можно повторить.")
    if not res.receipts and not res.error:
        print("\nНечего пробивать — все выбранные продажи уже обработаны.")


def print_return(a: ReturnAlert) -> None:
    print(f"\n↩️  Возврат {SOURCES_LABEL.get(a.source, a.source)}: отправление {a.posting}, {rub_str(a.amount)}")
    print(f"    {a.note}")
    if a.receipt:
        print(f"    Чек #{a.receipt['id']} — аннулируйте его через пункт 5 с причиной «Возврат средств».")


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


class Cli:
    def __init__(self, service: Service):
        self.s = service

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

    # --- Ozon -------------------------------------------------------------
    async def sync(self) -> None:
        if not self.s.ozon:
            print("\nOzon не настроен: заполните OZON_CLIENT_ID и OZON_API_KEY в .env")
            return
        print("\n⏳ Проверяю Ozon…")
        try:
            res = await self.s.sync_ozon()
        except Exception as e:
            log.exception("Ozon sync")
            print(f"⚠️  Не удалось получить данные Ozon: {e}")
            return
        print(f"Новых продаж: {len(res.new_sales)}" + (f", возвратов: {len(res.returns)}" if res.returns else ""))
        for a in res.returns:
            print_return(a)
        if res.returns_error:
            print(f"⚠️  Возвраты проверить не удалось: {res.returns_error}")
        if res.new_sales and await self.s.get("auto_mode") == "1":
            print("Автопробитие включено — пробиваю чеки по новым продажам…")
            print_issue(self.s, await self.s.issue([x["id"] for x in res.new_sales]))

    async def pending_menu(self) -> None:
        sales = await self.s.pending("ozon")
        if not sales:
            print("\nНепробитых продаж Ozon нет ✅")
            return
        print(f"\nНепробитые продажи Ozon: {len(sales)} на {rub_str(sum(x['amount'] for x in sales))}")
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
        total = rub_str(sum(x["amount"] for x in chosen))
        if skip:
            if await yes(f"Пропустить {len(chosen)} продаж на {total}? Программа больше не будет их предлагать"):
                await self.s.skip([x["id"] for x in chosen])
                print("Пропущено.")
            return
        if await yes(f"Пробить {len(chosen)} чек(ов) на {total} (доход от физлица, 4 %)?"):
            print_issue(self.s, await self.s.issue([x["id"] for x in chosen]))

    # --- чек вручную -----------------------------------------------------
    async def manual(self) -> None:
        print("\nЧек вручную — для любой продажи физлицу: Авито, соцсети, при встрече и т. д.\n"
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
        name = name or await self.s.get("default_name")
        print(f"\nЧек: {rub_str(amount)} — {name}\nДоход от физлица (4 %), безналичный расчёт, дата — сейчас.")
        if await yes("Пробить?"):
            res = await self.s.manual_receipt(amount, name)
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
        num = await ask("\nНомер чека для аннулирования (Enter — назад): #")
        if not num.isdigit():
            return
        rc = await self.s.db.get_receipt(int(num))
        if not rc or rc["canceled_at"]:
            print("Нет такого действующего чека.")
            return
        print(f"\nЧек #{rc['id']} на {rub_str(rc['amount'])}. Причина:\n"
              "  1. Чек сформирован ошибочно (продажа вернётся в список непробитых)\n"
              "  2. Возврат средств\n  0. Назад")
        reason = await ask("> ")
        if reason not in ("1", "2"):
            return
        if not await yes("Аннулировать?"):
            return
        try:
            rc = await self.s.cancel(rc["id"], refund=(reason == "2"))
        except Exception as e:
            log.exception("cancel")
            print(f"⚠️  Не удалось аннулировать: {e}")
            return
        print(f"❌ Чек #{rc['id']} аннулирован: {rc['cancel_reason']}")

    # --- статистика и настройки ------------------------------------------
    async def stats(self) -> None:
        s = await self.s.stats()
        print(f"\nДействующие чеки:\n"
              f"  Этот месяц: {rub_str(s['month'])}, налог 4 % ≈ {rub_str(s['month_tax'])}\n"
              f"  Этот год:   {rub_str(s['year'])}, налог 4 % ≈ {rub_str(s['year_tax'])}\n"
              f"  До лимита НПД 2 400 000 ₽: {rub_str(s['limit_left'])}\n"
              f"  Непробитых продаж Ozon: {s['pending']}\n"
              "  (Налог — оценка без вычета 10 000 ₽, точная сумма — в «Мой налог».)")

    async def settings(self) -> None:
        while True:
            auto = await self.s.get("auto_mode") == "1"
            titles = await self.s.get("name_source") == "title"
            print(f"\nНастройки:\n"
                  f"  1. Новые продажи Ozon при запуске: {'пробивать автоматически' if auto else 'ждать подтверждения'}\n"
                  f"  2. Наименование в чеке: {'название товара из заказа' if titles else 'по умолчанию'}\n"
                  f"  3. Наименование по умолчанию: {await self.s.get('default_name')}\n"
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
            else:
                return

    # --- главный цикл -----------------------------------------------------
    async def run(self) -> None:
        print("Учёт продаж для «Мой налог» (самозанятый, доход от физлиц 4 %)")
        await self.sync()
        actions = {"1": self.sync, "2": self.pending_menu, "3": self.manual, "4": self.open_receipt,
                   "5": self.cancel, "6": self.stats, "7": self.settings, "8": self.nalog_login}
        while True:
            pend = await self.s.pending("ozon")
            print(f"\n{LINE}\nНепробитых продаж Ozon: {len(pend)}"
                  + (f" на {rub_str(sum(x['amount'] for x in pend))}" if pend else "") +
                  "\n  1. Ozon: проверить новые продажи\n"
                  "  2. Ozon: пробить чеки по непробитым продажам\n"
                  "  3. Пробить чек вручную (Авито и любые другие продажи)\n"
                  "  4. История чеков / открыть чек\n"
                  "  5. Аннулировать чек\n"
                  "  6. Статистика за месяц и год\n"
                  "  7. Настройки\n"
                  "  8. Войти в «Мой налог» заново\n"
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
            except Exception as e:   # сеть, ФНС, Ozon — показываем и остаёмся в меню
                log.exception("Ошибка в пункте %s", c)
                print(f"⚠️  Ошибка: {e}")
