import os
import json
import asyncio
import time
from pathlib import Path
from datetime import datetime

import yfinance as yf
import pandas as pd
import telegram
import pytz

# --- CONFIGURATION ---
TELEGRAM_TOKEN = os.getenv('TELEGRAM_TOKEN', '')
CHAT_ID = os.getenv('CHAT_ID', '')

WATCHLIST = {
    'NAS100': {'ticker': '^NDX',    'type': 'tradfi'},
    'US30':   {'ticker': '^DJI',    'type': 'tradfi'},
    'XAUUSD': {'ticker': 'GC=F',    'type': 'tradfi'},
    'USDJPY': {'ticker': 'JPY=X',   'type': 'tradfi'},
    'GBPUSD': {'ticker': 'GBPUSD=X','type': 'tradfi'},
    'BTCUSD': {'ticker': 'BTC-USD', 'type': 'crypto'},
}

# Require the last TWO completed 2H candles to both close on the bias side
# of EMA20 — reduces whipsaw bias flips. Set False to use only the last bar.
BIAS_REQUIRES_CONFIRMATION = True

# Minimum R:R required on the final target (TP2).
MIN_RR = 1.5

# Dedup state file (persist across runs; add to GH Actions cache if desired).
STATE_FILE = Path("last_signals.json")

sa_tz = pytz.timezone('Africa/Johannesburg')
bot = telegram.Bot(token=TELEGRAM_TOKEN) if TELEGRAM_TOKEN else None


def get_sa_time():
    return datetime.now(sa_tz)


def validate_config():
    if not TELEGRAM_TOKEN or TELEGRAM_TOKEN == 'YOUR_TELEGRAM_BOT_TOKEN_HERE':
        raise RuntimeError("TELEGRAM_TOKEN env var is missing or placeholder")
    if not CHAT_ID or CHAT_ID == 'YOUR_CHAT_ID_HERE':
        raise RuntimeError("CHAT_ID env var is missing or placeholder")


def is_market_open(asset_type):
    current_day = get_sa_time().weekday()
    current_hour = get_sa_time().hour
    if asset_type == 'crypto':
        return True
    if current_day == 5:           # Saturday
        return False
    if current_day == 6:           # Sunday
        return current_hour >= 23
    if current_day == 4:           # Friday
        return current_hour < 22
    return True


def get_market_data(ticker, interval, period):
    try:
        data = yf.download(tickers=ticker, period=period,
                           interval=interval, progress=False)
        if isinstance(data.columns, pd.MultiIndex):
            data.columns = data.columns.get_level_values(0)
        if data is None or data.empty:
            return None
        if data.index.tz is None:
            data.index = data.index.tz_localize('UTC')
        data.index = data.index.tz_convert(sa_tz)
        return data
    except Exception as e:
        print(f"Error fetching {interval} data for {ticker}: {e}")
        return None


def drop_incomplete_bars(df, interval_minutes):
    """Drop the last bar if its interval has not fully elapsed yet.
    yfinance labels intraday bars by start time, so a 15m bar stamped
    10:15 covers 10:15-10:30 and is only complete once now >= 10:30."""
    if df is None or df.empty:
        return df
    now = get_sa_time()
    last_ts = df.index[-1]
    if last_ts + pd.Timedelta(minutes=interval_minutes) > now:
        return df.iloc[:-1]
    return df


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            return {}
    return {}


def save_state(state):
    try:
        STATE_FILE.write_text(json.dumps(state, indent=2))
    except Exception as e:
        print(f"Warning: could not write state file: {e}")


def analyze_mtf(display_name, ticker, state):
    # --- 1. FETCH ---
    df_1h_raw = get_market_data(ticker, '1h', '1mo')
    time.sleep(1)
    df_15m_raw = get_market_data(ticker, '15m', '5d')

    if df_1h_raw is None or df_15m_raw is None:
        print(f"[{display_name}] Skipped: no data returned")
        return

    # --- RESAMPLE 1H -> 2H, drop forming bucket ---
    ohlc = {'Open': 'first', 'High': 'max', 'Low': 'min',
            'Close': 'last', 'Volume': 'sum'}
    df_2h = df_1h_raw.resample('2h').agg(ohlc).dropna()
    df_2h = drop_incomplete_bars(df_2h, 120)

    # Drop forming 15m bar (if any)
    df_15m = drop_incomplete_bars(df_15m_raw, 15)

    if df_2h is None or len(df_2h) < 3:
        n = 0 if df_2h is None else len(df_2h)
        print(f"[{display_name}] Skipped: insufficient 2H bars ({n})")
        return
    if df_15m is None or len(df_15m) < 3:
        n = 0 if df_15m is None else len(df_15m)
        print(f"[{display_name}] Skipped: insufficient 15m bars ({n})")
        return

    # --- STEP 1: 2H BIAS (using last completed candle) ---
    df_2h['EMA_20'] = df_2h['Close'].ewm(span=20, adjust=False).mean()

    last_bar = df_2h.iloc[-1]   # last COMPLETED 2H candle
    prev_bar = df_2h.iloc[-2]   # one before — also the range candle's predecessor

    last_close, last_ema = last_bar['Close'], last_bar['EMA_20']
    prev_close, prev_ema = prev_bar['Close'], prev_bar['EMA_20']

    bias = None
    if last_close < last_ema:
        if not BIAS_REQUIRES_CONFIRMATION or prev_close < prev_ema:
            bias = "BEARISH"
    elif last_close > last_ema:
        if not BIAS_REQUIRES_CONFIRMATION or prev_close > prev_ema:
            bias = "BULLISH"

    if bias is None:
        print(f"[{display_name}] No clear 2H bias (choppy / no confirmation)")
        return

    # --- STEP 2: 15m SWEEP OF THE LAST COMPLETED 2H RANGE ---
    crh_2h = last_bar['High']
    crl_2h = last_bar['Low']
    eq_2h = (crh_2h + crl_2h) / 2

    c2_15m = df_15m.iloc[-1]    # last COMPLETED 15m bar

    setup = entry = sl = tp1 = tp2 = None

    if bias == "BEARISH":
        if c2_15m['High'] > crh_2h and c2_15m['Close'] < crh_2h:
            entry = c2_15m['Close']
            sl    = c2_15m['High'] * 1.001
            tp1   = eq_2h
            tp2   = crl_2h
            # geometry: SL above entry, targets below entry
            if sl <= entry or tp1 >= entry or tp2 >= entry:
                print(f"[{display_name}] Invalid SELL geometry — skipping")
                return
            risk   = sl - entry
            reward = entry - tp2
            if risk > 0 and (reward / risk) >= MIN_RR:
                setup = "SELL"

    elif bias == "BULLISH":
        if c2_15m['Low'] < crl_2h and c2_15m['Close'] > crl_2h:
            entry = c2_15m['Close']
            sl    = c2_15m['Low'] * 0.999
            tp1   = eq_2h
            tp2   = crh_2h
            if sl >= entry or tp1 <= entry or tp2 <= entry:
                print(f"[{display_name}] Invalid BUY geometry — skipping")
                return
            risk   = entry - sl
            reward = tp2 - entry
            if risk > 0 and (reward / risk) >= MIN_RR:
                setup = "BUY"

    if not setup:
        print(f"[{display_name}] No valid setup (bias={bias})")
        return

    # --- NaN guard ---
    if any(pd.isna(v) for v in (entry, sl, tp1, tp2)):
        print(f"[{display_name}] NaN in prices — skipping")
        return

    # --- STEP 3: DEDUP + SEND ---
    sig_key = c2_15m.name.isoformat()   # 15m bar timestamp uniquely identifies the signal
    if state.get(display_name) == sig_key:
        print(f"[{display_name}] Duplicate signal for bar {sig_key} — skipping")
        return

    decimals = 3 if "JPY" in display_name else 2
    message = (
        f"🚨 **TRUE CRT SWEEP** 🚨\n\n"
        f"**{display_name}** | **{setup}**\n"
        f"HTF Bias (2H): {bias}\n"
        f"Entry Price: {entry:.{decimals}f}\n\n"
        f"🛑 **Stop Loss:** {sl:.{decimals}f}\n"
        f"🎯 **TP1 (EQ):** {tp1:.{decimals}f}\n"
        f"🎯 **TP2 (Range):** {tp2:.{decimals}f}\n\n"
        f"⏰ Time: {get_sa_time().strftime('%Y-%m-%d %H:%M:%S SAST')}"
    )

    async def send_msg():
        await bot.send_message(chat_id=CHAT_ID, text=message,
                               parse_mode='Markdown')

    try:
        asyncio.run(send_msg())
    except Exception as e:
        print(f"[{display_name}] Telegram send failed: {e}")
        return

    state[display_name] = sig_key
    save_state(state)
    print(f"[{get_sa_time().strftime('%H:%M')}] 🚀 SIGNAL SENT: "
          f"{display_name} {setup}")


def scan_market():
    print(f"\n[{get_sa_time().strftime('%Y-%m-%d %H:%M:%S')} SAST] "
          f"Starting MTF Scan...")
    state = load_state()
    for display_name, data in WATCHLIST.items():
        if not is_market_open(data['type']):
            print(f"⏭️  Skipping {display_name} (market closed)")
            continue
        try:
            analyze_mtf(display_name, data['ticker'], state)
        except Exception as e:
            print(f"[{display_name}] Unexpected error: {e}")


if __name__ == "__main__":
    print(f"CRT Bot Triggered at: "
          f"{get_sa_time().strftime('%Y-%m-%d %H:%M:%S')}")
    validate_config()
    scan_market()
