"""Собирает docs/demo.gif — запись настоящего консольного меню на вымышленных данных.

Ozon и «Мой налог» подменены (httpx.MockTransport), ИНН и номера чеков вымышленные. Запуск из корня репозитория:

    pip install pillow
    python tools/demo_gif.py
"""
import asyncio
import builtins
import json
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from npd_ledger.cli import Cli  # noqa: E402
from npd_ledger.db import Database  # noqa: E402
from npd_ledger.nalog import NalogClient  # noqa: E402
from npd_ledger.ozon import OzonClient  # noqa: E402
from npd_ledger.service import Service  # noqa: E402

TZ = ZoneInfo("Europe/Moscow")
INN = "123456789012"                  # вымышленный
SCRIPT = ["2", "", "д",              # пробить все продажи Ozon
          "3", "600 Рамка для фото 10×15", "", "д",   # чек вручную
          "0"]


# --- поддельные Ozon и «Мой налог» ------------------------------------------
def fake_api():
    n = {"i": 0}
    uuids = ["200k7qf3vd", "200k7qf9mx", "200k7qfh2a"]
    today = datetime.now(TZ).date()

    def posting(num, name, offer):
        return {"posting_number": num, "status": "delivered",
                "products": [{"name": name, "price": {"amount": "276", "currency": "RUB"}, "quantity": 1,
                              "sku": 1, "offer_id": offer}]}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else {}
        p = req.url.path
        if p == "/v4/posting/fbs/list":
            day = datetime.fromisoformat(body["filter"]["last_changed_status_date"]["from"].replace("Z", "+00:00"))
            items = [posting("48213-0057-1", "Расширитель для ротанга 12 см", "r12"),
                     posting("48213-0061-2", "Расширитель для ротанга 8 см", "r8")] \
                if day.astimezone(TZ).date() == today else []
            return httpx.Response(200, json={"postings": items, "has_next": False, "cursor": ""})
        if p == "/v1/returns/list":
            return httpx.Response(200, json={"returns": [], "has_next": False})
        if p == "/api/v1/auth/lkfl":
            return httpx.Response(200, json={"token": "T", "refreshToken": "R",
                                             "tokenExpireIn": (datetime.now(TZ) + timedelta(hours=1)).isoformat()})
        if p == "/api/v1/income":
            n["i"] += 1
            return httpx.Response(200, json={"approvedReceiptUuid": uuids[n["i"] - 1]})
        if p == "/api/v1/incomes":
            return httpx.Response(200, json={"content": [], "hasMore": False})
        if p == "/api/v1/taxes":
            return httpx.Response(200, json={"totalForPayment": 0})
        return httpx.Response(404)
    return handler


# --- запись сеанса -----------------------------------------------------------
class Recorder:
    def __init__(self):
        self.events: list[tuple] = []

    def write(self, s):
        if s:
            self.events.append(("out", s))
        return len(s)

    def flush(self):
        pass


async def record() -> list[tuple]:
    rec = Recorder()
    answers = iter(SCRIPT)

    def fake_input(prompt=""):
        a = next(answers)
        rec.events.append(("in", prompt, a))
        return a

    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "demo.sqlite3")
        await db.open()
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake_api())) as http:
            nalog = NalogClient(INN, "demo", db, http, TZ)
            svc = Service(db, nalog, TZ, markets=[OzonClient("1", "k", http)], start=date.today() - timedelta(days=3))
            old_out, old_input = sys.stdout, builtins.input
            sys.stdout, builtins.input = rec, fake_input
            try:
                await Cli(svc).run()
            finally:
                sys.stdout, builtins.input = old_out, old_input
        await db.close()
    return rec.events


# --- отрисовка ---------------------------------------------------------------
W, H, PAD, BAR = 1040, 660, 18, 34
BG, FG, DIM, TYPED = (24, 25, 38), (205, 214, 244), (127, 132, 156), (137, 220, 235)
GREEN, YELLOW, RED = (166, 227, 161), (249, 226, 175), (243, 139, 168)
FONTS = Path("C:/Windows/Fonts")
EMOJI = set("✅⏳⚠↩⏰💳ℹ📄❌")


def load_fonts():
    for name in ("CascadiaMono.ttf", "consola.ttf"):
        if (FONTS / name).exists():
            mono = ImageFont.truetype(str(FONTS / name), 16)
            break
    else:
        mono = ImageFont.load_default(16)
    emoji = ImageFont.truetype(str(FONTS / "seguiemj.ttf"), 15) if (FONTS / "seguiemj.ttf").exists() else mono
    return mono, emoji


MONO, EMO = load_fonts()
CW = MONO.getlength("M")
LH = 22
ROWS = (H - BAR - 2 * PAD) // LH


def color_for(line: str):
    t = line.strip()
    if t.startswith("✅"):
        return GREEN
    if t.startswith(("⚠", "❌")):
        return YELLOW if t.startswith("⚠") else RED
    if t.startswith("https://") or t.startswith("─"):
        return DIM
    return FG


def draw(lines: list[list[tuple[str, tuple]]], cursor: bool) -> Image.Image:
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, BAR], fill=(17, 17, 27))
    for i, c in enumerate([(243, 139, 168), (249, 226, 175), (166, 227, 161)]):
        d.ellipse([16 + i * 22, 11, 28 + i * 22, 23], fill=c)
    title = "npd-ledger — печать чека"
    d.text(((W - MONO.getlength(title)) / 2, 8), title, font=MONO, fill=DIM)
    view = lines[-ROWS:]
    y = BAR + PAD
    for li, segs in enumerate(view):
        x = PAD
        for text, col in segs:
            for ch in text:
                if ch == "\ufe0f":
                    continue
                if ch in EMOJI:
                    d.text((x, y + 1), ch, font=EMO, embedded_color=True)
                    x += CW * 2
                else:
                    d.text((x, y), ch, font=MONO, fill=col)
                    x += CW
        if cursor and li == len(view) - 1:
            d.rectangle([x + 1, y + 2, x + CW - 1, y + LH - 3], fill=FG)
        y += LH
    return img


def render(events: list[tuple], out: Path) -> None:
    lines: list[list[tuple[str, tuple]]] = [[]]
    frames: list[tuple[Image.Image, int]] = []

    def put(text: str, col=None):
        for k, part in enumerate(text.split("\n")):
            if k:
                lines.append([])
            if part:
                lines[-1].append((part, col or color_for("".join(s for s, _ in lines[-1]) + part)))

    def snap(ms: int, cursor=False):
        frames.append((draw(lines, cursor), ms))

    for ev in events:
        if ev[0] == "out":
            put(ev[1])
            continue
        _, prompt, answer = ev
        put(prompt)
        hold = 1400 if prompt.strip() == ">" and any("0. Выход" in "".join(s for s, _ in ln) for ln in lines[-3:]) \
            else 900
        snap(hold, cursor=True)
        for ch in answer:
            lines[-1].append((ch, TYPED))
            snap(90, cursor=True)
        if not answer:
            snap(250, cursor=True)
        lines.append([])
        snap(350)
    snap(6000)                                  # итог: пробитые чеки
    imgs = [f.convert("P", palette=Image.ADAPTIVE, colors=96) for f, _ in frames]
    out.parent.mkdir(parents=True, exist_ok=True)
    imgs[0].save(out, save_all=True, append_images=imgs[1:], duration=[ms for _, ms in frames], loop=0,
                 optimize=True, disposal=1)
    print(f"{out} — {len(frames)} кадров, {out.stat().st_size // 1024} КБ")


if __name__ == "__main__":
    evs = asyncio.run(record())
    # последний вызов меню («0» — выход) и всё после него в ролике не нужны
    last = max(i for i, e in enumerate(evs) if e[0] == "in" and e[2] == "0")
    evs = evs[:last]
    # заканчиваем на пробитом чеке: меню, которое печатается после него, отрезаем
    done = max(i for i, e in enumerate(evs) if e[0] == "out" and "Пробито чеков" in e[1])
    cut = next((i for i in range(done, len(evs)) if evs[i][0] == "out" and "───" in evs[i][1]), len(evs))
    render(evs[:cut], ROOT / "docs" / "demo.gif")
