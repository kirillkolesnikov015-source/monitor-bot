import os
import json
from datetime import datetime

try:
    import yfinance as yf
except ImportError:
    yf = None

import requests

TOKEN = "9278757353:AAG4_5F9fg8UNZzrhRvezcrDNp32Vn8C5eQ"
CHAT_ID = "1377606548"
PRICE_FILE = "prices.json"

def send_telegram(message: str):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    data = {"chat_id": CHAT_ID, "text": message}
    try:
        response = requests.post(url, json=data, timeout=10)
        response.raise_for_status()
        print("OK:", message)
    except Exception as e:
        print("ERR:", e)

def load_prices():
    if os.path.exists(PRICE_FILE):
        with open(PRICE_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    sample = {"OFZ26232":100.0,"OFZ26248":101.0,"LQDT":150.0,"SBER":250.0,"TATNP":30.0,"001P-17R":101.0,"MOEX":2600.0}
    save_prices(sample)
    return sample

def save_prices(prices):
    with open(PRICE_FILE, 'w', encoding='utf-8') as f:
        json.dump(prices, f, ensure_ascii=False, indent=2)

def get_price(symbol: str) -> float:
    if yf and symbol.endswith('.MM'):
        ticker = yf.Ticker(symbol)
        hist = ticker.history(period="1d")
        if not hist.empty:
            return hist['Close'].iloc[0]
    if symbol == "MOEX":
        return 2600.0
    prices = load_prices()
    return prices.get(symbol, 0.0)

def check_price_changes():
    prices = load_prices()
    for sym in list(prices.keys()):
        if sym == "MOEX":
            continue
        current = get_price(sym)
        if current <= 0:
            continue
        prev = prices.get(sym, current)
        change = (current - prev) / prev * 100
        if abs(change) > 20:
            send_telegram(f"X {sym} {change:.1f}% ({current:.2f} vs {prev:.2f})")
        prices[sym] = current
    save_prices(prices)

def check_moex_weekly():
    prices = load_prices()
    moex_now = prices.get("MOEX", 2600.0)
    prev_week = prices.get("MOEX_week_ago", moex_now - 100)
    change = (moex_now - prev_week) / prev_week * 100
    if abs(change) > 5:
        send_telegram(f"MOEX {change:.1f}% ({moex_now:.1f} vs {prev_week:.1f})")
    prices["MOEX_week_ago"] = moex_now
    save_prices(prices)

def check_events():
    today = datetime.now().strftime("%d.%m.%Y")
    if today == "18.12.2026":
        send_telegram("CB meeting today")
    if today >= "30.12.2026":
        send_telegram("SBER dividends expected")
    if today >= "06.01.2027":
        send_telegram("TATNP dividends expected")

def main():
    check_price_changes()
    check_moex_weekly()
    check_events()

if __name__ == "__main__":
    main()
