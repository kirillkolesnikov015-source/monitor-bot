# -*- coding: utf-8 -*-
"""
Опрос Telegram для @birjaobtbtobot.

Запускается workflow poll.yml короткими заходами (по cron) и во время работы
слушает очередь сообщений getUpdates, отвечая на:
  - нажатия кнопок под сообщением (prices / events / usd / news / advise);
  - текст, который ты написал в чат;
  - команды /start, /help.

Отчёты не отправляет — это делает monitor_bot.py каждые 5 часов.
Локальный запуск: py -3 tg_poll.py poll  (нужны TELEGRAM_TOKEN, TELEGRAM_CHAT_ID)

Нажатие кнопки «Совет аналитика» требует секрета GEMINI_API_KEY.
"""
import os
import sys
import json
import time
from datetime import datetime, timezone, timedelta

import requests

import monitor_bot as mb  # те же данные и константы, что в отчётах

MSK = timezone(timedelta(hours=3))
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "25"))   # ожидание одного сообщения
POLL_MINUTES = float(os.environ.get("POLL_MINUTES", "4"))  # сколько минут слушать за один запуск
MAX_UPDATES_PER_JOB = 60                                    # safety-предел за один запуск

API = f"https://api.telegram.org/bot{TOKEN}"
OFFSET = None  # смещение очереди: подтверждённые сообщения не перечитываются


def log(msg):
    print(f"[{datetime.now(MSK).strftime('%H:%M:%S')}] {msg}", flush=True)


def api(method, **params):
    js = params.pop("json_body", None)
    try:
        if js is not None:
            r = requests.post(API + "/" + method, json=js, timeout=30)
        else:
            r = requests.post(API + "/" + method, data=params, timeout=30)
        return r.json()
    except Exception as e:
        log("API error " + str(e)[:80])
        return {"ok": False}


def send_message(text):
    api("sendMessage", chat_id=CHAT_ID, text=text, parse_mode="HTML")


def send_panel():
    """Панель быстрого доступа — те же кнопки, что и под отчётом."""
    api("sendMessage", chat_id=CHAT_ID,
        text="⚡ <b>Панель быстрого доступа</b>\n\nНажми кнопку — мгновенный ответ:",
        parse_mode="HTML", reply_markup=mb.MENU_KEYBOARD)


def setup_quick_panel():
    """Команды бота + постоянная иконка «Команды» в чате (запуск = повтор)."""
    api("setMyCommands", json_body={"commands": [
        {"command": "prices", "description": "📈 Мои бумаги"},
        {"command": "events", "description": "📅 События"},
        {"command": "usd", "description": "💵 Доллар и MOEX"},
        {"command": "news", "description": "📰 Новости"},
        {"command": "advise", "description": "🧠 Совет аналитика"},
        {"command": "menu", "description": "Панель быстрого доступа"},
    ]})
    api("setChatMenuButton", json_body={"menu_button": {"type": "commands"}})


# --- Контент для кнопок -----------------------------------------------------

def is_weekend():
    now = datetime.now(MSK)
    return now.weekday() >= 5


def weekend_note():
    return "Рынок закрыт (выходной). Данные актуальны на предыдущую торговую сессию."


def prices_text():
    if is_weekend():
        return f"📈 <b>Мои бумаги</b>\n\n{weekend_note()}\n{mb.DISCLAIMER}"
    state = mb.load_state()
    rows = []
    for name, code, _, _ in mb.SECURITIES:
        price = mb.get_price(code)
        if price is None:
            rows.append(f"• {name}: <b>н/д</b>")
        else:
            prev = state["sent"].get(code)
            d = f" ({(price - prev) / prev * 100:+.2f}%)" if prev else ""
            rows.append(f"• {name}: <b>{price:.2f}₽</b>{d}")
    return "📈 <b>Мои бумаги</b>\n\n" + "\n".join(rows) + mb.DISCLAIMER


def events_text():
    now = datetime.now(MSK)
    lines = []
    for ev in mb.EVENTS:
        d = ev.get("date")
        if not d:
            continue
        day = datetime.strptime(d, "%Y-%m-%d").date()
        left = (day - now.date()).days
        if left < 0:
            continue
        lines.append(f"• {ev['title']} — через {left} дн. ({day.strftime('%d.%m')})")
    if not lines:
        lines.append("• Сейчас событий не запланировано.")
    return "📅 <b>События</b>\n\n" + "\n".join(lines) + mb.DISCLAIMER


def usd_text():
    moex = mb.moex_week()
    usd = mb.usdrub()
    return f"💵 <b>Доллар и MOEX</b>\n\n• Доллар: {usd}\n• Индекс IMOEX: {moex}\n{mb.DISCLAIMER}"


def news_text():
    parts = []
    market = [i for feed in mb.FEEDS["market"] for i in mb.fetch_rss(feed)][:3]
    if market:
        parts.append("<b>📰 Рынок:</b>\n" + "\n".join(market))
    rbc = mb.fetch_google_news("site:rbc.ru экономика")[:3]
    if rbc:
        parts.append("<b>РБК (замена RBC):</b>\n" + "\n".join(rbc))
    rost = mb.fetch_google_news(mb.ROSTELECOM_QUERY)[:3]
    if rost:
        parts.append("<b>🔧 Ростелеком:</b>\n" + "\n".join(rost))
    return "📰 <b>Новости</b>\n\n" + (("\n\n".join(parts)) or "• Ничего не удалось получить") + mb.DISCLAIMER


def build_advise():
    """Полный контекст -> Gemini. Если ключа нет — честно сообщаем."""
    if not os.environ.get("GEMINI_API_KEY"):
        return ("🧠 Совет аналитика пока недоступен: не задан ключ Gemini "
                "(Settings → Secrets → GEMINI_API_KEY). Остальные кнопки работают.\n"
                + mb.DISCLAIMER)
    now = datetime.now(MSK)
    ctx = [f"Контекст на {now.strftime('%d.%m %H:%M')} МСК:\n"]
    ctx.append("Портфель (последние цены):")
    for name, code, _, _ in mb.SECURITIES:
        p = mb.get_price(code)
        ctx.append(f"- {name} ({code}): " + ("нет данных" if p is None else f"{p:.2f} руб."))
    ctx.append(f"\nДоллар: {mb.usdrub()}\nИндекс IMOEX: {mb.moex_week()}")
    market = [i for feed in mb.FEEDS["market"] for i in mb.fetch_rss(feed)][:5]
    rost = mb.fetch_google_news(mb.ROSTELECOM_QUERY)[:3]
    if market:
        ctx.append("\nНовости рынка:\n" + "\n".join(market))
    if rost:
        ctx.append("\nРостелеком:\n" + "\n".join(rost))
    ctx.append("\nВопрос: что важно знать об этом портфеле и рынке прямо сейчас? "
              "Дай честную оценку без сигналов «купить/продать».")

    system_prompt = (
        "Ты — junior-финансовый аналитик для начинающего инвестора. Отвечай по-русски, "
        "коротко и понятно. Опирайся только на переданные данные, не выдумывай цифры. "
        "Не давай сигналов «купить/продать», не гарантируй доходность, предупреждай о рисках. "
        "В конце добавляй напоминание про взрослых и ответственность."
    )
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{mb.GEMINI_MODEL}:generateContent",
            params={"key": os.environ["GEMINI_API_KEY"]},
            json={
                "system_instruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": "\n".join(ctx)}]}],
            },
            timeout=60,
        )
        d = r.json()
        if not d.get("candidates"):
            log("Gemini error: " + str(d)[:150])
            return ("🧠 Аналитик не ответил (API Gemini вернул ошибку). Попробуй позже.\n"
                    + mb.DISCLAIMER)
        parts = d["candidates"][0].get("content", {}).get("parts", [])
        answer = "".join(p.get("text", "") for p in parts)
    except Exception as e:
        log("Gemini error " + str(e)[:120])
        return ("🧠 Аналитик не ответил (сеть/ошибка API). Попробуй позже.\n"
                + mb.DISCLAIMER)

    head = "🧠 <b>Совет аналитика</b>\n\n<i>(ИИ на основе текущих данных, не совет к действию)</i>\n\n"
    return head + escape_answer(answer) + "\n" + mb.DISCLAIMER


def escape_answer(text):
    """Экранируем только управляющие символы HTML — переносы строк сохраняем."""
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# --- Обработка одного обновления --------------------------------------------

def handle_update(u):
    global OFFSET
    uid = u.get("update_id")
    if isinstance(uid, int) and (OFFSET is None or uid > OFFSET):
        OFFSET = uid + 1

    cb = u.get("callback_query")
    if cb:
        api("answerCallbackQuery", callback_query_id=cb["id"])
        data = cb.get("data", "")
        handlers = {"prices": prices_text, "events": events_text,
                    "usd": usd_text, "news": news_text, "advise": build_advise}
        fn = handlers.get(data)
        if fn:
            send_message(fn())
        else:
            send_message("Не знаю такой кнопки 🙂")

    msg = u.get("message")
    if msg and str(msg.get("chat", {}).get("id")) == CHAT_ID:
        text = (msg.get("text") or "").strip()
        handlers = {"prices": prices_text, "events": events_text,
                    "usd": usd_text, "news": news_text, "advise": build_advise}
        if text.startswith("/start"):
            send_message(
                "Привет! Я слежу за твоими бумагами и присылаю отчёты каждые 5 часов.\n\n"
                "Быстрый доступ: кнопки под отчётом, команда /menu, или иконка «Команды» "
                "в чате (prices / events / usd / news / advise).\n"
                + mb.DISCLAIMER)
        elif text.startswith("/help"):
            send_message(
                "Быстрый доступ: кнопка «Меню» под сообщением, команды /menu, /prices, "
                "/events, /usd, /news, /advise — или иконка «Команды» в чате.\n"
                "Отчёты приходят автоматически каждые 5 часов (GitHub Actions).\n"
                + mb.DISCLAIMER)
        elif text.startswith("/"):
            cmd = text[1:].split()[0].lower().split("@")[0] if len(text) > 1 else ""
            fn = handlers.get(cmd)
            if fn:
                send_message(fn())
            elif cmd == "menu":
                send_panel()
            else:
                send_message("Команды: /menu, /prices, /events, /usd, /news, /advise")
        elif text.lower().strip() in ("меню", "panel"):
            send_panel()
        else:
            send_message("Я тебя услышал. Быстрая информация — по кнопкам под отчётом, "
                         "/menu или иконке «Команды» в чате.\n" + mb.DISCLAIMER)


# --- Основной цикл ------------------------------------------------------------

def poll_once():
    """Один длинный опрос getUpdates; возвращает число обработанных сообщений."""
    global OFFSET
    params = {}
    if OFFSET is not None:
        params["offset"] = OFFSET
    try:
        r = requests.get(API + "/getUpdates", data=params, timeout=POLL_SECONDS)
    except Exception as e:
        log("poll error " + str(e)[:100])
        return 0
    if not r.ok:
        log(f"getUpdates failed {r.status_code}")
        return 0
    updates = r.json().get("result", []) or []
    for u in updates:
        handle_update(u)
    return len(updates)


def main():
    if not TOKEN or not CHAT_ID:
        log("ERR: нет TELEGRAM_TOKEN / TELEGRAM_CHAT_ID")
        return 1
    setup_quick_panel()
    deadline = time.monotonic() + POLL_MINUTES * 60
    processed = 0
    while time.monotonic() < deadline and processed < MAX_UPDATES_PER_JOB:
        processed += poll_once()
    log(f"done (processed={processed})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())