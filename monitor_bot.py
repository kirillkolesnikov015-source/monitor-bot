# -*- coding: utf-8 -*-
"""
Мониторинг активов -> Telegram. Режим ОТЧЁТОВ.

Запускается workflow main.yml каждые 5 часов: собирает цены, события,
новости и отправляет отчёт. Никаких кнопок и ожидания сообщений здесь нет —
нажатия обрабатывает отдельный файл tg_poll.py (workflow poll.yml).

Дедупликация экстренных оповещений (>±20%) держится в prices.json;
workflow main.yml восстанавливает его из кэша Actions.

Запуск локально:
  py -3 monitor_bot.py   (нужны переменные TELEGRAM_TOKEN, TELEGRAM_CHAT_ID)
"""
import os
import re
import json
import requests
from urllib.parse import quote_plus
import urllib3
from datetime import datetime, timedelta, timezone
from html import escape

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
SESSION = requests.Session()
SESSION.verify = False  # MOEX ISS: самоподписанный сертификат при доступе из GitHub Actions
UA = {"User-Agent": "Mozilla/5.0 (compatible; monitor-bot/1.0)"}

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
STATE_FILE = "prices.json"
MSK = timezone(timedelta(hours=3))
DISCLAIMER = "\n\nАгент только информирует. Проконсультируйся с родителем или советуйся со взрослым."

# Порог экстренного оповещения: движение цены за один интервал отчёта
URGENT_PCT = 20.0

# Ключ Gemini для кнопки «Совет аналитика» в tg_poll.py (Secrets -> GEMINI_API_KEY)
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")

# (название, запрос/секкод, рынок, доски MOEX)
SECURITIES = [
    ("ОФЗ-ПД 26232", "26232", "bonds", ("TQOB",)),
    ("ОФЗ-ПД 26248", "26248", "bonds", ("TQOB",)),
    ("Сбербанк", "SBER", "shares", ()),
    ("Татнефть ао", "TATN", "shares", ()),
    ("Татнефть нап", "TATNP", "shares", ()),
    ("ТМК", "TMKN", "shares", ()),
    ("Ростелеком", "RTMP", "shares", ()),
    ("ДОМ.РФ", "DOMD", "shares", ()),
]

# Ключевые события. date — None или строка "YYYY-MM-DD": показывать,
# пока не прошёл день окончания / не наступил день начала.
EVENTS = [
    {"title": "Заседание ЦБ по ставке", "date": "2026-12-18"},
    {"title": "Дивиденды Сбербанка", "event_title": "сегодня 09:00 МСК, див. 4,75 ₽/акцию (доходность ~6,8%)", "date": "2026-12-17"},
    {"title": "Дивиденды Татнефти ао", "event_title": "12:00 МСК, див. 260 ₽/акцию (~9% доходности)", "date": None},
]

WEEKEND_NOTE = "Рынок закрыт (выходной). Данные актуальны на предыдущую торговую сессию."
ROSTELECOM_QUERY = "Ростелеком"
FEEDS = {
    "market": ["https://www.interfax.ru/rss.asp"],          # рынок/экономика, на русском
    "rbc": [f"https://news.google.com/rss/search?q={quote_plus('site:rbc.ru')}&hl=ru&gl=RU&ceid=RU:ru"],  # замена RBC
}

# Панель быстрого доступа: кнопки-команды, которые tg_poll.py отрабатывает.
MENU_KEYBOARD = json.dumps({"reply_markup": {"inline_keyboard": [
    [{"text": "📈 Мои бумаги", "callback_data": "prices"}],
    [{"text": "📅 События", "callback_data": "events"}],
    [{"text": "💵 Доллар и MOEX", "callback_data": "usd"}],
    [{"text": "📰 Новости", "callback_data": "news"}],
    [{"text": "🧠 Совет аналитика", "callback_data": "advise"}]
]}})


def send(text):
    if not TOKEN or not CHAT_ID:
        print("ERR: нет TELEGRAM_TOKEN / TELEGRAM_CHAT_ID")
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                  "reply_markup": MENU_KEYBOARD},
            timeout=30,
        )
        if r.status_code != 200:
            print("ERR Telegram:", r.text[:200])
            return False
    except Exception as e:
        print("ERR Telegram:", str(e)[:150])
        return False
    return True


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("sent", {})
        return d
    except Exception:
        return {"sent": {}}


def save_state(d):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def find_secid(code):
    code_l = code.lower()
    for _, sec_code, _, _ in SECURITIES:
        if code_l == sec_code[1].lower():
            return sec_code
    return code.upper()


def get_price(code):
    """Последняя цена с MOEX ISS; при ошибке — текст-заглушку."""
    url = f"https://iss.moex.com/iss/securitysecurities/{find_secid(code)}.json?security_id={code}&iss.meta=off"
    try:
        r = SESSION.get(url, timeout=15)
        d = json.loads(r.text)
        sec = next((s for s in d["securitysecurities"]["data"] if s[0] == code), None)
        board = next((b for b in d["boards"]["data"] if b[0] == "TQOB"), None)
        if sec and board:
            return float(sec[2])  # LAST
    except Exception:
        pass
    return None


def moex_week():
    """Индекс IMOEX + движение за неделю (%)."""
    try:
        r = SESSION.get("https://iss.moex.com/iss/indices/imoex.json?iss.meta=off", timeout=15)
        d = json.loads(r.text)
        cur = next((i for i in d["indices"]["data"] if i[0] == "IMOEX"), None)
        hist_url = "https://iss.moex.com/iss/history/engines/market/indexes/boards/SINDX/securities.json?from=interleave&days=8&iss.meta=off"
        h = SESSION.get(hist_url, timeout=15).json()
        rows = [row for row in h["history"]["data"] if row[0] == "IMOEX"]
        if cur and len(rows) >= 2:
            last_close = float(rows[-1][7])   # CLOSE предыдущей сессии
            week_ago = float(rows[-6][7])     # цена ~неdelу назад (8 закрытий в списке)
            pct = (last_close / week_ago - 1) * 100
            return f"{cur[2]:.0f} {cur[3]:+.2f} ({pct:+.2f}% за нед.)" if cur[3] is not None else f"{cur[2]:.0f}"
    except Exception:
        pass
    return "нет данных"


def usdrub():
    try:
        r = SESSION.get("https://iss.moex.com/iss/securities.json?usd&eur&secid=CBR&iss.meta=off", timeout=15)
        d = json.loads(r.text)
        usd = next((s for s in d["securities"]["data"] if s[0] == "USD"), None)
        eur = next((s for s in d["securities"]["data"] if s[0] == "EUR"), None)
        if usd:
            out = f"${usd[6]:.2f}₽"  # RURLAST? проверим по индексам
            return out
    except Exception:
        pass
    try:
        r = SESSION.get("https://www.cbr-xml-daily.ru/daily_json.js", timeout=15)
        d = r.json()
        usd_rate = d["Valute"]["USD"]["Value"] / 100
        eur_rate = d["Valute"]["EUR"]["Value"] / 100
        return f"ЦБ ${usd_rate:.2f}₽, EUR {eur_rate:.2f}₽"
    except Exception:
        return "нет данных"


def fetch_rss(url):
    """Заголовок+описание первых новостей из RSS-ленты (по одной строке на новость)."""
    try:
        r = SESSION.get(url, headers=UA, timeout=15)
        text = r.text
        items = re.findall(r"<item>\s*<title>(.*?)</title>(?:\s*<description>(.*?)</description>)?", text, re.S)[:4]
        out = []
        for title, desc in items:
            t = escape(title.strip()) or "?"
            d = escape((desc or "").strip()[:90])
            out.append(f"• {t}" + (f" — {d}" if d else ""))
        return out
    except Exception as e:
        print("ERR RSS:", url, str(e)[:80])
        return []


def fetch_google_news(query):
    """Рубрика новостей РБК/компаний через Google News RSS (RBC отдал 404 на свой фид)."""
    try:
        r = SESSION.get(
            f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=ru&gl=RU&ceid=RU:ru",
            headers=UA, timeout=15)
        items = re.findall(r"<item>\s*<title>(.*?)</title>", r.text, re.S)[:4]
        return [f"• {escape(t.strip())[:90]}" for t in items if t.strip()]
    except Exception as e:
        print("ERR GoogleNews:", str(e)[:80])
        return []


def main():
    now = datetime.now(MSK)
    weekday = now.weekday()  # 0=пн ... 6=вс

    if not TOKEN or not CHAT_ID:
        print("ERR: нет TELEGRAM_TOKEN / TELEGRAM_CHAT_ID")
        return 1

    # --- Выходной: без цен, только справка ---
    if weekday >= 5:
        ok = send(
            f"📊 <b>Мониторинг</b> — {now.strftime('%d.%m')} {now.hour}:00 МСК\n\n{WEEKEND_NOTE}\n\n"
            "Понедельник обычно возвращает рынку к работе. В следующий отчёт цены придут заново."
            + DISCLAIMER)
        print("weekend report sent" if ok else "ERR: weekend send failed")
        return 0 if ok else 1

    state = load_state()

    # --- Сбор данных ---
    lines = [f"📊 <b>Мониторинг</b> — {now.strftime('%d.%m %H:%M')} МСК"]
    price_rows = []
    urgent = []

    for name, code, mkt, _boards in SECURITIES:
        price = get_price(code)
        if price is None:
            price_rows.append(f"• {name}: <b>н/д</b>")
            continue
        prev = state["sent"].get(code)
        delta_txt = ""
        if prev:
            pct = (price - prev) / prev * 100
            delta_txt = f" ({pct:+.2f}%)"
            if abs(pct) >= URGENT_PCT:
                urgent.append((name, code, pct, prev, price))
        price_rows.append(f"• {name}: <b>{price:.2f}₽</b>{delta_txt}")
        state["sent"][code] = price

    lines += ["<b>Цены:</b>"] + price_rows
    moex_txt = moex_week()
    usd_txt = usdrub()
    lines += [f"<b>Доллар:</b> {usd_txt}", f"<b>Индекс IMOEX:</b> {moex_txt}"]

    # --- События ---
    ev_lines = []
    for ev in EVENTS:
        if "date" not in ev or not ev["date"]:
            continue  # событие без даты — пропускаем (уточним позже)
        d = datetime.strptime(ev["date"], "%Y-%m-%d").date()
        days_left = (d - now.date()).days
        if days_left < 0:
            continue  # прошло
        ev_lines.append(f"• {ev['title']} — через {days_left} дн. ({d.strftime('%d.%m')})")

    lines += ["<b>Ближайшие события:</b>"] + (ev_lines or ["• на этой неделе не запланировано"])

    # --- Новости ---
    news = []
    market_items = [i for feed in FEEDS["market"] for i in fetch_rss(feed)]
    if market_items:
        news.extend(["<b>📰 Рынок:</b>"] + market_items)
    rbc_items = fetch_google_news("site:rbc.ru экономика")
    if rbc_items:
        news.extend(["<b>РБК (замена RBC):</b>"] + rbc_items)
    rost_items = fetch_google_news(ROSTELECOM_QUERY)
    if rost_items:
        news.extend(["<b>🔧 Ростелеком:</b>"] + rost_items)
    if news:
        lines += news

    ok = send("\n".join(lines) + DISCLAIMER)

    # --- Экстренные сообщения (>±20% от последней отправленной цены) ---
    for name, code, pct, prev, now_price in urgent:
        sign = "📈" if pct > 0 else "📉"
        msg = (f"{sign} <b>Резкое движение!</b>\n{name}: {pct:+.1f}% — с {prev:.2f}₽ до {now_price:.2f}₽.\n"
               + "Причина и контекст появятся в следующем отчёте.")
        send(msg + DISCLAIMER)
        print(f"URGENT sent: {name} {pct:+.1f}%")

    save_state(state)
    print("report sent" if ok else "ERR: report send failed")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())