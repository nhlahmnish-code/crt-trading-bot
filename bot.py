import yfinance as yf
import pandas as pd
import telegram
import asyncio
import schedule
import time
import pytz
from datetime import datetime

# --- CONFIGURATION ---
TELEGRAM_TOKEN = '9230450316:AAHC7Fp69S_jlZwZYUCAM4CAPcta7PCqIQw' 
CHAT_ID = '7053671715'                   

WATCHLIST = {
    'NAS100': {'ticker': '^NDX', 'type': 'tradfi'},
    'US30': {'ticker': '^DJI', 'type': 'tradfi'},
    'XAUUSD': {'ticker': 'GC=F', 'type': 'tradfi'},
    'USDJPY': {'ticker': 'JPY=X', 'type': 'tradfi'},
    'GBPUSD': {'ticker': 'GBPUSD=X', 'type': 'tradfi'},
    'BTCUSD': {'ticker': 'BTC-USD', 'type': 'crypto'}
}

bot = telegram.Bot(token=TELEGRAM_TOKEN)
sa_tz = pytz.timezone('Africa/Johannesburg')

def get_sa_time():
    return datetime.now(sa_tz)

def is_market_open(asset_type):
    current_day = get_sa_time().weekday() 
    current_hour = get_sa_time().hour
    if asset_type == 'crypto': return True
    if current_day == 5: return False
    elif current_day == 6:
        if current_hour < 23: return False
    elif current_day == 4:
        if current_hour >= 22: return False
    return True

def get_market_data(ticker, interval, period):
    try:
        data = yf.download(tickers=ticker, period=period, interval=interval, progress=False)
        if isinstance(data.columns, pd.MultiIndex):
            data.columns = data.columns.get_level_values(0)
            
        # --- TIMEZONE FIX FOR RESAMPLING ---
        # Convert index to SAST so the 2H candles align with our local time
        if not data.empty:
            if data.index.tz is None:
                data.index = data.index.tz_localize('UTC')
            data.index = data.index.tz_convert(sa_tz)
            
        return data
    except Exception as e:
        print(f"Error fetching {interval} data for {ticker}: {e}")
        return None

# --- 2-TIMEFRAME ANALYSIS (2H Bias + 15m Setup) ---
def analyze_mtf(display_name, ticker):
    # 1. FETCH DATA (Use 1h for Yahoo, we resample to 2h)
    df_1h = get_market_data(ticker, '1h', '1mo')
    time.sleep(1) 
    df_15m = get_market_data(ticker, '15m', '5d')

    if df_1h is None or df_15m is None:
        return
    if len(df_1h) < 6 or len(df_15m) < 3: 
        return

    # --- RESAMPLE 1H TO 2H ---
    ohlc_dict = {
        'Open': 'first',
        'High': 'max',
        'Low': 'min',
        'Close': 'last',
        'Volume': 'sum'
    }
    df_2h = df_1h.resample('2h').agg(ohlc_dict).dropna()

    if len(df_2h) < 3:
        return

    # --- STEP 1: 2H BIAS ---
    c1_2h = df_2h.iloc[-2]
    c2_2h = df_2h.iloc[-1]
    eq_2h = (c1_2h['High'] + c1_2h['Low']) / 2
    
    bias = None
    if c2_2h['Close'] < eq_2h:
        bias = "BEARISH"
    elif c2_2h['Close'] > eq_2h:
        bias = "BULLISH"

    # --- STEP 2: 15m SETUP (CRT SWEEP) ---
    c1_15m = df_15m.iloc[-2]
    c2_15m = df_15m.iloc[-1]
    
    crh_15m = c1_15m['High']
    crl_15m = c1_15m['Low']
    eq_15m = (crh_15m + crl_15m) / 2

    setup = None
    sl = None
    tp1 = None
    tp2 = None

    if bias == "BEARISH":
        # SELL SETUP: Sweep high, close back below, close in Premium
        if c2_15m['High'] > crh_15m and c2_15m['Close'] < crh_15m and c2_15m['Close'] > eq_15m:
            setup = "SELL"
            sl = c2_15m['High'] * 1.001 # 0.1% buffer
            tp1 = eq_15m
            tp2 = crl_15m

    elif bias == "BULLISH":
        # BUY SETUP: Sweep low, close back above, close in Discount
        if c2_15m['Low'] < crl_15m and c2_15m['Close'] > crl_15m and c2_15m['Close'] < eq_15m:
            setup = "BUY"
            sl = c2_15m['Low'] * 0.999 # 0.1% buffer
            tp1 = eq_15m
            tp2 = crh_15m

    # --- STEP 3: SEND ALERT ---
    if setup:
        current_price = c2_15m['Close']
        
        message = (
            f"🚨 **CRT SWEEP ALERT** 🚨\n\n"
            f"**{display_name}** | **{setup}**\n"
            f"HTF Bias (2H): {bias}\n"
            f"Entry Price: {current_price:.2f}\n\n"
            f"🛑 **Stop Loss:** {sl:.2f}\n"
            f"🎯 **TP1 (EQ):** {tp1:.2f}\n"
            f"🎯 **TP2 (Range):** {tp2:.2f}\n\n"
            f"⏰ Time: {get_sa_time().strftime('%Y-%m-%d %H:%M:%S SAST')}"
        )
        
        async def send_msg():
            await bot.send_message(chat_id=CHAT_ID, text=message, parse_mode='Markdown')
            
        asyncio.run(send_msg())
        print(f"[{get_sa_time().strftime('%H:%M')}] 🚀 SIGNAL SENT: {display_name} {setup}")
    else:
        print(f"[{get_sa_time().strftime('%H:%M')}] No setup for {display_name}.")

def scan_market():
    print(f"\n[{get_sa_time().strftime('%Y-%m-%d %H:%M:%S')} SAST] Starting MTF Scan...")
    
    for display_name, data in WATCHLIST.items():
        if not is_market_open(data['type']):
            print(f"⏭️ Skipping {display_name} (Market Closed)")
            continue
            
        analyze_mtf(display_name, data['ticker'])

# --- SCHEDULING (Every 15 minutes SAST) ---
schedule.every().hour.at(":01", sa_tz).do(scan_market)
schedule.every().hour.at(":16", sa_tz).do(scan_market)
schedule.every().hour.at(":31", sa_tz).do(scan_market)
schedule.every().hour.at(":46", sa_tz).do(scan_market)

if __name__ == "__main__":
    print(f"2TF CRT Bot Started. Current SAST: {get_sa_time().strftime('%Y-%m-%d %H:%M:%S')}")
    print("Scanning 2H Bias -> 15m Setup every 15 minutes.")
    
    scan_market() # Run once on startup to catch immediate setups
    
    while True:
        schedule.run_pending()
        time.sleep(1)
