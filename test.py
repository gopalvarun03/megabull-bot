import csv
import io
import math
import os
import re
import time
from collections import deque
from datetime import datetime, date
import requests

API_KEY = os.getenv("MEGABULL_API_KEY", "bcc6e2de-1f13-41af-b102-712b0669a02b")
BASE_URL = "https://api.megabull.in"

# --- Strategy Configuration (Options 2 + 3) ---
MAX_BUDGET = 50000.0            # Max capital to deploy per trade (₹50,000)
TARGET_PCT = 0.15               # +15% profit target (1.5x reward vs 10% risk)
STOP_LOSS_PCT = 0.10            # -10% stop-loss below entry price
ORB_MINUTES = 15                # Opening Range Breakout window (minutes)
EMA_FAST_PERIOD = 9             # Fast EMA period (in 1-min candles)
EMA_SLOW_PERIOD = 21            # Slow EMA period (in 1-min candles)
TICK_SIZE = 0.05

POLL_INTERVAL = 2               # Poll LTP every 2 seconds
CANDLE_SECONDS = 60             # 1-minute candle aggregation
ORDER_TIMEOUT = 30

# --- Current 2026 Index Specs ---
INDEX_SPECS = {
    "NIFTY": {"lot_size": 65, "strike_step": 50, "spot_token_fallback": "256265", "spot_names": ["NIFTY 50", "NIFTY"]},
    "SENSEX": {"lot_size": 20, "strike_step": 100, "spot_token_fallback": "265", "spot_names": ["SENSEX", "BSE SENSEX"]},
}

session = requests.Session()
session.headers.update({
    "api-key": API_KEY,
    "Content-Type": "application/json",
})


def api_get(path, params=None):
    response = session.get(BASE_URL + path, params=params, timeout=15)
    try:
        response.raise_for_status()
    except requests.HTTPError as e:
        raise RuntimeError(f"GET {path} failed ({response.status_code}): {response.text}") from e
    return response.json()


def api_post(path, payload):
    response = session.post(BASE_URL + path, json=payload, timeout=15)
    try:
        response.raise_for_status()
    except requests.HTTPError as e:
        raise RuntimeError(f"POST {path} failed ({response.status_code}): {response.text}") from e
    return response.json()


def get_ltp(instrument_token):
    data = api_get(f"/api/marketwatch/ltp/{instrument_token}")
    if isinstance(data, (int, float, str)):
        return float(data)
    for key in ("ltp", "lastPrice", "last_price", "price"):
        if key in data and data[key] is not None:
            return float(data[key])
    raise RuntimeError(f"Could not parse LTP from response: {data}")


def load_instruments():
    print("Fetching latest instruments CSV from MegaBull...")
    resp = api_get("/api/marketwatch/instruments")
    download_url = resp.get("downloadUrl")
    if not download_url:
        raise RuntimeError(f"No downloadUrl returned: {resp}")
    csv_resp = requests.get(download_url, timeout=30)
    csv_resp.raise_for_status()
    return list(csv.DictReader(io.StringIO(csv_resp.text)))


def parse_option_symbol(symbol):
    sym = symbol.upper()
    if not (sym.endswith("CE") or sym.endswith("PE")):
        return None
    opt_type = sym[-2:]
    if sym.startswith("NIFTY") and not sym.startswith(("NIFTYNXT", "NIFTYBANK")):
        idx = "NIFTY"
        rest = sym[5:-2]
    elif sym.startswith("SENSEX"):
        idx = "SENSEX"
        rest = sym[6:-2]
    else:
        return None

    m_monthly = re.match(r"^(\d{2})([A-Z]{3})(\d+)$", rest)
    if m_monthly:
        yy, mon_str, strike_str = m_monthly.groups()
        try:
            exp_dt = datetime.strptime(f"28{mon_str}20{yy}", "%d%b%Y").date()
            return idx, exp_dt, int(strike_str), opt_type
        except ValueError:
            return None

    m_weekly = re.match(r"^(\d{2})([1-9OND])(\d{2})(\d+)$", rest)
    if m_weekly:
        yy, m_code, dd, strike_str = m_weekly.groups()
        month_map = {"O": 10, "N": 11, "D": 12}
        month = month_map.get(m_code) or int(m_code)
        try:
            exp_dt = date(2000 + int(yy), month, int(dd))
            return idx, exp_dt, int(strike_str), opt_type
        except ValueError:
            return None

    return None


def find_spot_token(rows, index_name):
    candidates = INDEX_SPECS[index_name]["spot_names"]
    for row in rows:
        sym = (row.get("tradingSymbol") or "").strip().upper()
        name = (row.get("instrumentName") or "").strip().upper()
        if sym in candidates or name in candidates:
            return (row.get("instrumentToken") or "").strip()
    return INDEX_SPECS[index_name]["spot_token_fallback"]


def get_nearest_expiry_info(rows):
    """Finds whichever of NIFTY 50 or SENSEX has the nearest upcoming expiry."""
    today = date.today()
    nearest = None
    for row in rows:
        sym = (row.get("tradingSymbol") or "").strip().upper()
        parsed = parse_option_symbol(sym)
        if not parsed:
            continue
        idx, exp_dt, _, _ = parsed
        if exp_dt >= today:
            if nearest is None or exp_dt < nearest[1]:
                nearest = (idx, exp_dt)
    if not nearest:
        raise RuntimeError("No upcoming NIFTY or SENSEX options found in CSV.")
    return nearest  # (index_name, expiry_date)


def select_atm_option(rows, index_name, expiry_date, option_type, spot_price):
    spec = INDEX_SPECS[index_name]
    atm_strike = round(spot_price / spec["strike_step"]) * spec["strike_step"]
    candidates = []

    for row in rows:
        sym = (row.get("tradingSymbol") or "").strip().upper()
        token = (row.get("instrumentToken") or "").strip()
        parsed = parse_option_symbol(sym)
        if not parsed or not token:
            continue
        idx, exp_dt, strike, opt_type = parsed
        if idx == index_name and exp_dt == expiry_date and opt_type == option_type:
            candidates.append({
                "index": idx,
                "symbol": sym,
                "token": token,
                "expiry": exp_dt,
                "strike": strike,
                "option_type": opt_type,
                "lot_size": spec["lot_size"],
                "spot_price": spot_price,
            })

    if not candidates:
        raise RuntimeError(f"No {option_type} contracts found for {index_name} expiry {expiry_date}.")

    chosen = min(candidates, key=lambda o: abs(o["strike"] - atm_strike))
    chosen["ltp"] = get_ltp(chosen["token"])
    return chosen


def calc_ema(values, period):
    if not values:
        return None
    k = 2.0 / (period + 1)
    ema = values[0]
    for price in values[1:]:
        ema = price * k + ema * (1.0 - k)
    return ema


def wait_for_orb_and_trend_signal(spot_token, index_name):
    """
    Implements:
      - Option 2: Opening Range Breakout (15-min High/Low)
      - Option 3: EMA (9/21) + Session VWAP (equal-weighted running average for index spot)
    Returns: ("CE" | "PE", spot_price, orb_high, orb_low, vwap, ema_fast, ema_slow)
    """
    print(f"\n[Stage 1] Building {ORB_MINUTES}-minute Opening Range for {index_name} (Token: {spot_token})...")
    orb_end = time.time() + (ORB_MINUTES * 60)
    orb_high = -math.inf
    orb_low = math.inf

    closes = deque(maxlen=200)
    vwap_sum = 0.0
    vwap_count = 0

    candle_start = time.time()
    last_price = None

    while time.time() < orb_end:
        price = get_ltp(spot_token)
        last_price = price
        orb_high = max(orb_high, price)
        orb_low = min(orb_low, price)
        vwap_sum += price
        vwap_count += 1

        if time.time() - candle_start >= CANDLE_SECONDS:
            closes.append(price)
            candle_start = time.time()

        mins_left = max(0.0, (orb_end - time.time()) / 60.0)
        print(
            f"\r  ORB collecting... Spot: ₹{price:.2f} | High: ₹{orb_high:.2f} | "
            f"Low: ₹{orb_low:.2f} | Time left: {mins_left:.1f}m   ",
            end="",
            flush=True,
        )
        time.sleep(POLL_INTERVAL)

    if last_price is not None:
        closes.append(last_price)

    print(f"\n\n[Stage 2] ORB Locked! High: ₹{orb_high:.2f} | Low: ₹{orb_low:.2f}")
    print(f"Waiting for ORB Breakout + EMA({EMA_FAST_PERIOD}/{EMA_SLOW_PERIOD}) + VWAP alignment...")

    while True:
        price = get_ltp(spot_token)
        vwap_sum += price
        vwap_count += 1
        vwap = vwap_sum / vwap_count

        if time.time() - candle_start >= CANDLE_SECONDS:
            closes.append(price)
            candle_start = time.time()

        # Include live price in EMA calculation for immediate responsiveness
        series = list(closes) + [price]
        ema_fast = calc_ema(series[-max(EMA_FAST_PERIOD * 3, 27):], EMA_FAST_PERIOD)
        ema_slow = calc_ema(series[-max(EMA_SLOW_PERIOD * 3, 63):], EMA_SLOW_PERIOD)

        status = (
            f"Spot: ₹{price:.2f} | VWAP: ₹{vwap:.2f} | "
            f"EMA{EMA_FAST_PERIOD}: {ema_fast:.2f} | EMA{EMA_SLOW_PERIOD}: {ema_slow:.2f} | "
            f"OR: [{orb_low:.2f} - {orb_high:.2f}]"
        )
        print(f"\r  {status}   ", end="", flush=True)

        # Bullish signal: ORB High breakout + Above VWAP + Fast EMA > Slow EMA
        if price > orb_high and price > vwap and ema_fast > ema_slow:
            print(f"\n\n[SIGNAL CONFIRMED: CALL (CE)] {status}")
            return "CE", price, orb_high, orb_low, vwap, ema_fast, ema_slow

        # Bearish signal: ORB Low breakdown + Below VWAP + Fast EMA < Slow EMA
        if price < orb_low and price < vwap and ema_fast < ema_slow:
            print(f"\n\n[SIGNAL CONFIRMED: PUT (PE)] {status}")
            return "PE", price, orb_high, orb_low, vwap, ema_fast, ema_slow

        time.sleep(POLL_INTERVAL)


def round_to_tick(price, direction="up", tick_size=TICK_SIZE):
    if direction == "up":
        return round(math.ceil(price / tick_size) * tick_size, 2)
    return round(math.floor(price / tick_size) * tick_size, 2)


def get_order(order_id):
    data = api_get("/api/order/my")
    for group in ("open", "executed"):
        for order in data.get(group, []):
            if order.get("id") == order_id:
                return order
    return None


def wait_for_completion(order_id):
    deadline = time.time() + ORDER_TIMEOUT
    while time.time() < deadline:
        order = get_order(order_id)
        if order:
            status = order.get("status")
            if status == "COMPLETE":
                return order
            if status in ("CANCELLED", "REJECTED"):
                raise RuntimeError(f"BUY order {order_id} ended with status: {status}")
        time.sleep(POLL_INTERVAL)
    raise TimeoutError(f"BUY order {order_id} was not confirmed COMPLETE within {ORDER_TIMEOUT}s.")


def execute_trade(option, quantity):
    token = option["token"]
    entry_ltp = option["ltp"]

    buy_order = api_post(
        "/api/order/buysell",
        {
            "instrumentToken": str(token),
            "qty": int(quantity),
            "type": "BUY",
            "duration": "MIS",
            "orderType": "MKT",
            "price": entry_ltp,
        },
    )
    buy_id = buy_order["id"]
    print(f"\nBUY order submitted: {buy_id}")

    filled_buy = buy_order if buy_order.get("status") == "COMPLETE" else wait_for_completion(buy_id)
    entry_price = float(filled_buy.get("price") or entry_ltp)
    filled_qty = int(filled_buy.get("qty") or quantity)

    target_price = round_to_tick(entry_price * (1.0 + TARGET_PCT), direction="up")
    sl_price = round_to_tick(entry_price * (1.0 - STOP_LOSS_PCT), direction="down")

    print(f"Filled at: ₹{entry_price:.2f} | Qty: {filled_qty}")
    print(f"Target SELL Limit (+{int(TARGET_PCT*100)}%): ₹{target_price:.2f}")
    print(f"Stop Loss (-{int(STOP_LOSS_PCT*100)}%):        ₹{sl_price:.2f}")

    sell_order = api_post(
        "/api/order/buysell",
        {
            "instrumentToken": str(token),
            "qty": filled_qty,
            "type": "SELL",
            "duration": "MIS",
            "orderType": "LIMIT",
            "price": target_price,
        },
    )
    print(f"Target SELL Limit submitted: {sell_order.get('id')}")

    print(f"\nMonitoring {option['symbol']} for Stop Loss (≤ ₹{sl_price:.2f}) or Target fill...")
    while True:
        current_ltp = get_ltp(token)
        if current_ltp <= sl_price:
            print(f"\n[STOP LOSS HIT] LTP ₹{current_ltp:.2f} ≤ ₹{sl_price:.2f}. Exiting at market!")
            api_post(
                "/api/order/buysell",
                {
                    "instrumentToken": str(token),
                    "qty": filled_qty,
                    "type": "SELL",
                    "duration": "MIS",
                    "orderType": "MKT",
                    "price": current_ltp,
                },
            )
            break

        target_status = get_order(sell_order.get("id"))
        if target_status and target_status.get("status") == "COMPLETE":
            print(f"\n[TARGET HIT] SELL limit completed at ₹{target_price:.2f}!")
            break

        time.sleep(POLL_INTERVAL)

# Replace the `if __name__ == "__main__":` block at the bottom of test.py with this:
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

def run_once():
    rows = load_instruments()
    index_name, expiry_date = get_nearest_expiry_info(rows)
    spot_token = find_spot_token(rows, index_name)
    print(f"[{datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S IST')}] Nearest: {index_name} ({expiry_date})")

    opt_type, spot_price, orb_high, orb_low, vwap, ema_fast, ema_slow = wait_for_orb_and_trend_signal(
        spot_token, index_name
    )

    opt = select_atm_option(rows, index_name, expiry_date, opt_type, spot_price)
    cost_per_lot = opt["ltp"] * opt["lot_size"]
    lots = max(1, int(MAX_BUDGET // cost_per_lot))
    quantity = lots * opt["lot_size"]

    print(f"Auto-executing {opt['symbol']} | Qty: {quantity} | LTP: ₹{opt['ltp']:.2f}")
    execute_trade(opt, quantity)

if __name__ == "__main__":
    last_run_date = None
    print("MegaBull scheduler started (waiting for 09:16 AM IST Mon–Fri)...")
    while True:
        now = datetime.now(IST)
        # Mon=0 .. Fri=4, at 09:16 IST, once per day
        if now.weekday() < 5 and (now.hour, now.minute) == (9, 16) and last_run_date != now.date():
            last_run_date = now.date()
            try:
                run_once()
            except Exception as e:
                print(f"[ERROR] {e}")
        time.sleep(20)
