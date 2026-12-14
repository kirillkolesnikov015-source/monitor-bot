# -*- coding: utf-8 -*-
"""Мониторинг активов -> Telegram. Запускается в GitHub Actions каждые 5 часов."""
import os
import re
import json
import requests
import urllib3
from datetime import datetime, timedelta, date, timezone

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
SESSION = requests.Session()
SESSION.verify = False  # MOEX ISS: самоподписанный сертификат при доступе из GitHub Actions

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
STATE_FILE = "prices.json"
MSK = timezone(timedelta(hours=3))
DISCLAIMER = ("\n\nАгент только информирует. "
              "Проконсультируйся с родителем или советуйся со взрослым.")

KEYBOARD = {"inline_keyboard": [
    [{"text": "\U0001F4C8 Мои бумаги", "callback_data": "prices"},
     {"text": "\U0001F4C5 События", "callback_data": "events"}],
    [{"text": "\U0001F4B5 Доллар и MOEX", "callback_data": "usd"},
     {"text": "\U0001F4F0 Новости", "callback_data": "news"}],
]}

# (название, запрос/секкод, рынок, доски MOEX)
SECURITIES = [
    ("ОФЗ-ПД 26232", "26232", "bonds", ("TQOB",)),
    ("ОФЗ-ПД 26248", "26248", "bonds", ("TQOB",)),
    ("Фонд LQDT", "LQDT", "shares", ("TQTF", "TQBR")),
    ("Фонд TMOS", "TMOS", "shares", ("TQTF", "TQBR")),
    ("Сбербанк", "SBER", "shares", ("TQBR",)),
    ("Татнефть ап", "TATNP", "shares", ("TQBR",)),
    ("Облигация Ростелеком 001P-17R", "001P-17R", "bonds", ("TQCB",)),
]

EVENTS = [
    (date(2026, 12, 17), "Завтра заседание ЦБ (18.12) - решение по ставке"),
    (date(2026, 12, 18), "Сегодня заседание ЦБ - решение по ключевой ставке"),
    (date(2026, 12, 30), "Ожидается отсечение по дивидендам Сбербанка"),
    (date(2027, 1, 6), "Ожидается отсечение по дивидендам Татнефти"),
]


def send(text, chat_id=None, markup=None):
    cid = chat_id or CHAT_ID
    if not TOKEN or not cid:
        print("ERR: нет TELEGRAM_TOKEN / TELEGRAM_CHAT_ID в переменных окружения")
        return
    payload = {"chat_id": cid, "text": text + DISCLAIMER,
               "disable_web_page_preview": True}
    if markup:
        payload["reply_markup"] = markup
    try:
        r = requests.post(
            "https://api.telegram.org/bot%s/sendMessage" % TOKEN,
            json=payload, timeout=20,
        )
        r.raise_for_status()
        print("OK: сообщение отправлено")
    except Exception as e:
        print("ERR:", e)


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print("ERR state:", e)
    return {"prices": {}, "base": {}, "notified": {}, "secids": {}}


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def find_secid(query, board, st):
    """Ищет SECID облигации по коду выпуска (26232, 001P-17R...) на доске."""
    cached = st.get("secids", {})
    if query in cached:
        return cached[query]
    try:
        j = SESSION.get(
            "https://iss.moex.com/iss/engines/stock/markets/bonds/boards/%s/securities.json" % board,
            params={"iss.only": "securities",
                    "securities.columns": "SECID,SHORTNAME,SECNAME"},
            timeout=40,
        ).json()
        cols = j["securities"]["columns"]
        for row in j["securities"]["data"]:
            joined = " ".join(str(x) for x in row).lower()
            if query.lower() in joined:
                secid = row[cols.index("SECID")]
                st.setdefault("secids", {})[query] = secid
                print("secid %s -> %s" % (query, secid))
                return secid
        print("ERR find_secid: не найден %s на доске %s" % (query, board))
    except Exception as e:
        print("ERR find_secid:", e)
    return None


def get_price(query, market, boards, st):
    if market in ("shares", "index"):
        secid = query
    else:
        secid = find_secid(query, boards[0], st)
    if not secid:
        return None
    for board in boards:
        url = ("https://iss.moex.com/iss/engines/stock/markets/%s"
               "/boards/%s/securities/%s.json" % (market, board, secid))
        try:
            j = SESSION.get(url, timeout=20).json()
            md = j.get("marketdata", {})
            cols = md.get("columns", [])
            rows = md.get("data", [])
            if rows and "LAST" in cols:
                v = rows[0][cols.index("LAST")]
                if v not in (None, "", 0, "0"):
                    return float(v)
            sec = j.get("securities", {})
            scols = sec.get("columns", [])
            srows = sec.get("data", [])
            if srows and "LEGALCLOSEPRICE" in scols:
                v = srows[0][scols.index("LEGALCLOSEPRICE")]
                if v not in (None, "", 0, "0"):
                    return float(v)
        except Exception:
            pass
    return None


def moex_week():
    """(значение неделю назад, сейчас) по индексу IMOEX."""
    today = datetime.now(MSK).date()
    try:
        r = SESSION.get(
            "https://iss.moex.com/iss/engines/stock/markets/index/boards/SNDX/securities/IMOEX/candles.csv",
            params={"from": (today - timedelta(days=10)).isoformat(),
                    "till": today.isoformat(), "interval": 24},
            timeout=30,
        )
        lines = [l for l in r.text.strip().splitlines()[1:] if l]
        closes = []
        for l in lines:
            parts = l.split(";")
            if len(parts) > 1:
                try:
                    closes.append(float(parts[1]))
                except ValueError:
                    continue  # строка заголовка CSV
        if len(closes) >= 2:
            return closes[0], closes[-1]
    except Exception as e:
        print("ERR week:", e)
    return None


def usdrub():
    try:
        j = requests.get("https://www.cbr-xml-daily.ru/daily_json.js", timeout=20).json()
        return float(j["Valute"]["USD"]["Value"])
    except Exception as e:
        print("ERR cbr:", e)
        return None


def rostelecom_news():
    try:
        x = requests.get(
            "https://news.google.com/rss/search?q=%D0%A0%D0%BE%D1%81%D1%82%D0%B5%D0%BB%D0%B5%D0%BA%D0%BE%D0%BC"
            "&hl=ru&gl=RU&ceid=RU:ru", timeout=20).text
        items = re.findall(r"<item>.*?<title>(.*?)</title>.*?<pubDate>(.*?)</pubDate>",
                           x, re.S)
        now = datetime.now(MSK)
        out = []
        for title, pd in items[:25]:
            try:
                dt = datetime.strptime(pd, "%a, %d %b %Y %H:%M:%S %Z")
            except ValueError:
                continue
            dt = dt.replace(tzinfo=timezone.utc).astimezone(MSK)
            if now - dt < timedelta(hours=24):
                out.append(title.replace("&amp;", "&"))
        return out[:3]
    except Exception as e:
        print("ERR news:", e)
        return []


def main():
    st = load_state()
    now = datetime.now(MSK)
    alerts = []
    lines = ["\U0001F4CA Мониторинг %s (МСК)" % now.strftime("%d.%m.%Y %H:%M"),
             "", "Цены:"]
    old = dict(st.get("prices", {}))
    base = st.setdefault("base", {})
    new = {}

    for name, query, market, boards in SECURITIES:
        price = get_price(query, market, boards, st)
        if price is None:
            lines.append("- %s: н/д" % name)
            continue
        new[query] = price
        if query not in base:
            base[query] = price
        b = base[query]
        line = "- %s: %.2f" % (name, price)
        prev = old.get(query)
        if prev:
            line += " (%+.1f%%)" % ((price - prev) / prev * 100)
        lines.append(line)
        if b and abs((price - b) / b * 100) >= 20:
            key = "base20_" + query
            if key not in st["notified"]:
                st["notified"][key] = True
                alerts.append("\u26A0\uFE0F %s: %+.1f%% от базы (%.2f -> %.2f)"
                              % (name, (price - b) / b * 100, b, price))
    st["prices"] = new

    w = moex_week()
    lines.append("")
    if w:
        week_ago, cur = w
        ch = (cur - week_ago) / week_ago * 100
        lines.append("Индекс MOEX: %.0f (%+.1f%% за неделю)" % (cur, ch))
        if abs(ch) >= 5:
            key = "moex5_%d-W%02d" % (now.year, now.isocalendar().week)
            if key not in st["notified"]:
                st["notified"][key] = True
                alerts.append("\u26A0\uFE0F MOEX %+.1f%% за неделю (%.0f -> %.0f)"
                              % (ch, week_ago, cur))
    else:
        lines.append("Индекс MOEX: н/д")

    rate = usdrub()
    lines.append("Доллар ЦБ: %.2f RUB" % rate if rate else "Доллар ЦБ: н/д")

    lines.append("")
    lines.append("\U0001F4C5 События:")
    upcoming = [(d, t) for d, t in EVENTS if 0 <= (d - now.date()).days <= 14]
    if upcoming:
        for d, t in upcoming:
            lines.append("- %s: %s" % (d.strftime("%d.%m"), t))
    else:
        lines.append("- ближайших событий нет")

    lines.append("")
    lines.append("\U0001F4F0 Ростелеком (новости за 24 ч):")
    news = rostelecom_news()
    if news:
        for t in news:
            lines.append("- " + t)
    else:
        lines.append("- свежих новостей нет")

    if alerts:
        lines.append("")
        lines.extend(alerts)

    send("\n".join(lines), markup=KEYBOARD)
    save_state(st)


if __name__ == "__main__":
    main()
