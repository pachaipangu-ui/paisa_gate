"""
NIFTY FUTURES SIGNAL BOT  -  SAMCO Trade API (StockNote) v3.4
==============================================================
Timeframe : 5 min or 15 min (start-up option AND live switch on the chart)
Indicators: Bollinger Bands(20,2) + 9 EMA + Reversal candle pattern
Bias      : VWAP + higher-timeframe EMA9/EMA21 (5m -> 15m, 15m -> 60m)
Open Int. : Futures OI buildup + Option-chain OI (PCR, max Put/Call OI)
Output    : BUY / SELL signal -> voice says "Buy" / "Sell"
            -> picks CE (Buy) / PE (Sell) option priced 70-100
            -> Entry, Target 1, Target 2, Stop Loss, Trailing SL
NEW v3.4  : * Window 1 : Nifty Futures chart  (BUY = green UP arrow, SELL = red DOWN arrow)
            * Window 2 : Selected option chart (with Entry / SL / T1 / T2 lines)
            * 5 / 15 min radio button on the chart -> switches live, no restart needed
            * Chart loads even outside market hours (last available data)
            * If the candle is not published yet at close, bot retries instead of skipping it
NOTE      : Only signals + alerts. It does NOT place orders.

Install   : pip install pandas numpy requests pyttsx3 matplotlib
Run       : python nifty_signal_bot_samco.py
            python nifty_signal_bot_samco.py --tf 15
"""

import argparse
import datetime as dt
import os
import re
import threading
import time

import numpy as np
import pandas as pd
import requests

# ============================ CREDENTIALS ============================
# The daily API key / secret are normally entered in the OWNER PANEL (auth_proxy) - it saves them in
# samco_keys.json next to this file. If that file is missing, the values below are used.
def _load_keys():
    import json
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "samco_keys.json"), encoding="utf-8") as f:
            d = json.load(f)
        if d.get("api_key") and d.get("api_secret"):
            return d["api_key"].strip(), d["api_secret"].strip()
    except (OSError, ValueError):
        pass
    return None


_K = _load_keys()
API_KEY    = _K[0] if _K else os.getenv("SAMCO_API_KEY", "3681f8bfcd8d3e5b2051c9f8e2db732e7a78257f6beccea838978e73c0096d68")
API_SECRET = _K[1] if _K else os.getenv("SAMCO_API_SECRET", "30382880a2ad7ca65401e11c9838226876f70a92f35ce0d7f7b0e0266ff8d3735b31c82de741e2266ee41834534dabd856632055385a847fda626248c9d7cb6349f7b75f268e194f9091b6b9b2fd3501")

# ============================ SETTINGS ============================
UNDERLYING       = "NIFTY"
MIN_SCORE        = 4        # (old scoring - no longer used; see the SIGNAL RULES block below)
COOLDOWN_CANDLES = 6        # gap (in candles) between two signals
LOOKBACK_DAYS    = 5        # how far back to ask for 1-min candles
API_MIN_GAP      = 0.25     # minimum seconds between ANY two Samco requests (protects against "Too Many Requests")
FUT_CACHE_SEC    = 300      # the futures contract list is cached this long (it only changes at expiry)
FUT_SYMBOL       = os.getenv("NIFTY_FUT_SYMBOL", "")   # force one contract, e.g. NIFTY26NOVFUT (or run: python nifty_dashboard.py --fut NIFTY26NOVFUT)
# Underlyings whose option is taken from NEXT week's expiry when today is their expiry day (Nifty weekly).
# Bank Nifty is monthly, so it is left out and keeps the normal nearest-expiry rule.
SKIP_EXPIRY_DAY  = {"NIFTY", "SENSEX"}      # Sensex (BSE) is weekly too - same rule as Nifty
FUT_ROLL_DAYS    = 0        # 0 = stay on the CURRENT-month future until its expiry day ends (1 rolled to next month a day early)

MAX_PREMIUM   = 100
MIN_PREMIUM   = 70
STRIKES_RANGE = 600

# ---- instruments shown as tabs in the dashboard (same signal formula for all) ----
# Bank Nifty has only a MONTHLY expiry now, so its premiums are higher.  Its premium range is set separately below
# (BANKNIFTY_MIN_PREMIUM / BANKNIFTY_MAX_PREMIUM) - Nifty keeps 70-100.
BANKNIFTY_MIN_PREMIUM = 200
BANKNIFTY_MAX_PREMIUM = 250
SENSEX_MIN_PREMIUM = 200            # Sensex option premium range (Rs 200-300)
SENSEX_MAX_PREMIUM = 300
# ---- HIGHLY VOLATILE candle filter ----
# If ONE candle (high - low) is this many points or more, NO signal is taken on it: no new signal, no reverse signal.
# Telegram then only says "HIGHLY VOLATILE" (no Call / Put recommendation).
NIFTY_BIG_CANDLE     = 50
BANKNIFTY_BIG_CANDLE = 100
SENSEX_BIG_CANDLE    = 100


def candle_range(o=None, h=None, l=None, c=None):
    """Size of ONE candle in points (high - low)."""
    try:
        return float(h) - float(l)
    except (TypeError, ValueError):
        return 0.0


INSTRUMENTS = {
    "NIFTY":     dict(title="NIFTY", label="Nifty", underlying="NIFTY", step=50, strikes_range=STRIKES_RANGE, pick_range=1500, itm_window=100,
                      min_premium=MIN_PREMIUM, max_premium=MAX_PREMIUM, fut_override="", start_delay=0, exchange="NFO", big_candle=NIFTY_BIG_CANDLE),
    "BANKNIFTY": dict(title="BANK NIFTY", label="Bank Nifty", underlying="BANKNIFTY", step=100, strikes_range=1500, pick_range=4500, itm_window=200,
                      min_premium=BANKNIFTY_MIN_PREMIUM, max_premium=BANKNIFTY_MAX_PREMIUM, fut_override=os.getenv("BANKNIFTY_FUT_SYMBOL", ""), start_delay=6, exchange="NFO", big_candle=BANKNIFTY_BIG_CANDLE),
    # Sensex trades on the BSE derivatives segment (BFO on Samco).  Everything else = same rules as Nifty / Bank Nifty.
    "SENSEX":    dict(title="SENSEX", label="Sensex", underlying="SENSEX", step=100, strikes_range=2000, pick_range=4500, itm_window=200,
                      min_premium=SENSEX_MIN_PREMIUM, max_premium=SENSEX_MAX_PREMIUM, fut_override=os.getenv("SENSEX_FUT_SYMBOL", ""), start_delay=12, exchange="BFO", big_candle=SENSEX_BIG_CANDLE),
}


def exchange_of(name):
    """Derivatives exchange for an underlying (NIFTY / BANKNIFTY / SENSEX) or for a contract symbol that starts with it."""
    n = str(name or "").upper()
    for v in sorted(INSTRUMENTS.values(), key=lambda v: -len(v["underlying"])):
        if n == v["underlying"] or n.startswith(v["underlying"]):
            return v.get("exchange", "NFO")
    return "NFO"

SL_PCT    = 25
T1_PCT    = 30              # fallback only - normal T1/T2 now come from the Bollinger bands (see band_targets)
T2_PCT    = 60
TRAIL_PCT = 20              # trailing SL after Target-1: this % below the highest premium
NEAR_T1_FRAC = 0.80         # price travelled 80% of the way to T1 -> SL moves to cost (break-even)
T1_BAND_FRAC = 0.80         # TARGET 1 = 80% of the way to the Bollinger-band target (T2 is NOT changed)
NEAR_COST_EXIT_PCT = 1.0    # after "near T1" (SL at cost): if the premium falls back to within 1% above cost -> EXIT + voice
T1_MIN_PCT, T1_MAX_PCT, T2_MAX_PCT = 12, 50, 100    # safety limits on band-derived option targets (% of premium)

# ---------------- SIGNAL RULES ----------------
BB_DIR_LOOKBACK = 3         # band direction = change over the last 3 candles ...
BB_FLAT_ATR     = 0.10      # ... smaller than 0.10 x ATR counts as FLAT
EMA_DIR_LOOKBACK = 2
EMA_FLAT_ATR     = 0.03
OI_MIN          = 1         # how many of (Futures OI, Option OI/PCR) must agree with the signal
VOL_LOOKBACK    = 20        # volume of the signal candle is compared with the average of the previous 20 candles
VOL_MULT        = 1.3       # "high volume" = signal candle volume >= 1.3 x that average (and candle in signal direction)
VOL_SURGE       = 2.0       # >= 2.0 x average is shown as a VOLUME SURGE
VOL_REQUIRED    = True      # True = no MAIN / REV signal without high volume
PCR_BUY_MIN     = 1.05      # PCR (put OI / call OI near ATM) must be >= this to support a BUY ...
PCR_SELL_MAX    = 0.95      # ... and <= this to support a SELL (symmetric around 1.0; the band in between = neutral, supports neither)
VOL_SAME_SLOT   = True      # volume is compared with the SAME time-of-day slot of the previous days (the 9:30-10:00 candles are ALWAYS heavier
VOL_SLOT_DAYS   = 4         #   than the last candles of the previous afternoon, so 'previous 20 candles' made the volume test too easy in the morning)
SR_ROOM_ATR     = 0.5       # BUY is blocked when the biggest-Call-OI strike (resistance) is closer than this x ATR above the price; SELL: Put-OI support below
REV_T1_FRAC     = 0.60      # TREND-REVERSAL signal only: Target 1 = this fraction of the distance  entry -> MID band (T2 unchanged)
REV_SL_BUFFER   = 0.10      # TREND-REVERSAL signal only: stop-loss sits this many x ATR beyond the pattern low (BUY) / high (SELL)
REV_SL_MIN_PCT  = 10        # ...but the option stop-loss is never tighter than this % of the premium (SL is only ever TIGHTER than SL_PCT)
BAND_MIN_ATR    = 0.5       # a band is used as a target only if it is at least 0.5 x ATR away

MARKET_START = dt.time(9, 20)
MARKET_END   = dt.time(15, 15)
SIGNAL_START_TIME = dt.time(9, 30)     # signals use only candles that START at/after 9:30 (5-min: first signal 9:35). Data + chart still run from MARKET_START
NO_NEW_ENTRY_TIME = dt.time(14, 45)    # no NEW position after 2:45 PM (an opposite signal may still close a running trade)
SQUAREOFF_TIME    = dt.time(15, 0)     # 3:00 PM: voice + banner "cover all positions", any open trade is closed at the last price
MARKET_CLOSE      = dt.time(15, 30)    # the 3 PM alert is only given until the market closes


def too_early(now=None, tf=5):
    """True until the FIRST candle that starts at SIGNAL_START_TIME (9:30) has fully closed.
    5-min: first signal at 9:35 (candle 9:30-9:35 closed).  15-min: first signal at 9:45 (candle 9:30-9:45 closed)."""
    now = now or dt.datetime.now()
    key = now.replace(minute=now.minute - now.minute % tf, second=0, microsecond=0)      # start of the running candle
    last_closed_start = key - dt.timedelta(minutes=tf)                                    # start of the candle that just closed
    return last_closed_start.time() < SIGNAL_START_TIME


def entries_allowed(now=None, tf=5):
    """Signals / new trades only from the close of the first 9:30 candle (9:35 for 5-min) until NO_NEW_ENTRY_TIME (2:45 PM)."""
    now = now or dt.datetime.now()
    return (not too_early(now, tf)) and now.time() < NO_NEW_ENTRY_TIME
POLL_SECONDS = 5

HTF_MIN     = {5: 15, 15: 60}
OI_LOOKBACK = {5: 3, 15: 2}

CHART_CANDLES = 80          # candles shown in each chart window
CHART_REFRESH_MS = 1500
# ===================================================================

_speak_lock = threading.Lock()


def speak(text):
    def _run():
        with _speak_lock:
            try:
                import pyttsx3
                e = pyttsx3.init()
                e.setProperty("rate", 150)
                e.say(text)
                e.runAndWait()
            except Exception:
                try:
                    import winsound
                    winsound.Beep(1200, 600)
                except Exception:
                    print("\a", end="")
    threading.Thread(target=_run, daemon=True).start()


def log(msg):
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


_GATE, _LAST = threading.Lock(), [0.0]


def num(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


TICK = 0.05                     # NSE option tick size


def tick_round(x, tick=TICK):
    """Round a price to the exchange tick (0.05) so levels are real, tradable prices."""
    return round(round(x / tick) * tick, 2)


# =====================================================================
#                           SAMCO API CLIENT
# =====================================================================
class Samco:
    BASE = "https://tradeapi.samco.in"

    def __init__(self, key, secret):
        self.key, self.secret, self.h = key, secret, {}
        self.login()

    def login(self):
        r = requests.post(self.BASE + "/session/token", timeout=30,
                          json={"apiKey": self.key, "apiSecret": self.secret},
                          headers={"Content-Type": "application/json", "Accept": "application/json"})
        d = r.json()
        if d.get("status") != "Success":
            raise RuntimeError(f"Samco login failed: {d.get('statusMessage')} {d.get('errorCode', '')}")
        self.h = {"Content-Type": "application/json", "Accept": "application/json",
                  "x-session-token": d["sessionToken"]}
        log(f"Samco login OK  | account {d.get('accountID')} | token valid till 08:00 IST next day")

    def _req(self, method, path, **kw):
        """Every call is spaced by API_MIN_GAP seconds (all threads share one gate) and a 'Too Many Requests'
        answer is retried with back-off instead of failing."""
        relogged = False
        for attempt in range(1, 6):
            with _GATE:
                wait = _LAST[0] + API_MIN_GAP - time.time()
                if wait > 0:
                    time.sleep(wait)
                _LAST[0] = time.time()
            r = requests.request(method, self.BASE + path, headers=self.h, timeout=30, **kw)
            if r.status_code == 401 and not relogged:
                relogged = True
                self.login()
                continue
            try:
                d = r.json()
            except ValueError:
                if r.status_code == 429 and attempt < 5:
                    time.sleep(1.5 * attempt)
                    continue
                raise RuntimeError(f"{path}: HTTP {r.status_code} non-JSON response")
            msg = str(d.get("statusMessage", ""))
            if (r.status_code == 429 or "Throttler" in msg or "Too Many Requests" in msg) and attempt < 5:
                time.sleep(1.5 * attempt)                 # throttled -> wait 1.5s, 3s, 4.5s, 6s and retry
                continue
            if d.get("status") == "Failure":
                raise RuntimeError(f"{path}: {msg}")
            return d

    def nifty_future(self, force=False, underlying=None):
        """Current-month futures contract of `underlying` (NIFTY by default, or BANKNIFTY)."""
        und = (underlying or UNDERLYING).upper()
        cache = self.__dict__.setdefault("_fut_cache", {})
        c = cache.get(und)
        if c and not force and time.time() - c[0] < FUT_CACHE_SEC:
            return c[1]
        d = self._req("GET", "/future/futureChain", params={"searchSymbolName": und, "exchange": exchange_of(und)})
        allrows = d.get("futureChainDetails", [])
        rows = [x for x in allrows if str(x.get("underLyingSymbol", und)).upper() == und]
        if not rows:                                            # field missing / named differently -> match on the symbol itself
            rows = [x for x in allrows if re.match(rf"^{und}\d{{2}}[A-Z]{{3}}FUT$", str(x.get("tradingSymbol", "")).upper())]
        today = dt.date.today()
        rows = sorted([x for x in rows if pd.to_datetime(x["expiryDate"]).date() >= today], key=lambda x: x["expiryDate"])
        if not rows:
            raise RuntimeError(f"No {und} future found")
        names = ", ".join(f"{x['tradingSymbol']} (exp {x['expiryDate']})" for x in rows)
        ovr = FUT_SYMBOL if und == "NIFTY" else next((v["fut_override"] for v in INSTRUMENTS.values() if v["underlying"] == und), "")
        if ovr:                                                 # manual override: --fut NIFTY26NOVFUT / --bfut BANKNIFTY26NOVFUT
            pick = [x for x in rows if str(x["tradingSymbol"]).upper() == ovr.upper()]
            if not pick:
                raise RuntimeError(f"Future {ovr} not found. Available: {names}")
            chosen = pick[0]
        else:
            later = [x for x in rows if (pd.to_datetime(x["expiryDate"]).date() - today).days >= FUT_ROLL_DAYS]
            chosen = (later or rows)[0]
        seen = self.__dict__.setdefault("_fut_seen", {})
        if seen.get(und) != chosen["tradingSymbol"]:
            seen[und] = chosen["tradingSymbol"]
            log(f"Futures available: {names}  ->  USING {chosen['tradingSymbol']}")
        cache[und] = (time.time(), chosen)
        return chosen

    def candles_1m(self, symbol, days):
        now = dt.datetime.now()
        d = self._req("GET", "/intraday/candleData", params={
            "exchange": exchange_of(symbol), "symbolName": symbol,
            "fromDate": (now - dt.timedelta(days=days)).strftime("%Y-%m-%d 09:15:00"),
            "toDate": now.strftime("%Y-%m-%d %H:%M:%S")})
        df = pd.DataFrame(d.get("intradayCandleData", []))
        if df.empty:
            raise RuntimeError(f"No candle data returned for {symbol}")
        df["dateTime"] = pd.to_datetime(df["dateTime"])
        df = df.set_index("dateTime").sort_index()
        df = df[~df.index.duplicated()]
        for c in ("open", "high", "low", "close", "volume"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        return df[["open", "high", "low", "close", "volume"]].dropna()

    def option_chain(self, underlying=None):
        und = (underlying or UNDERLYING).upper()
        d = self._req("GET", "/option/optionChain",
                      params={"exchange": exchange_of(und), "searchSymbolName": und})
        items = d.get("optionChainDetails", [])
        mine = [x for x in items if re.match(rf"^{und}\d{{2}}", str(x.get("tradingSymbol", "")).upper())]
        rows = []
        for x in (mine or items):
            rows.append(dict(symbol=x["tradingSymbol"], strike=num(x["strikePrice"]),
                             type=x["optionType"], ltp=num(x.get("lastTradedPrice")),
                             oi=num(x.get("openInterest")), delta=num(x.get("delta")),
                             expiry=pd.to_datetime(x["expiryDate"]).date()))
        df = pd.DataFrame(rows)
        if df.empty:
            raise RuntimeError("Empty option chain")
        today = dt.date.today()
        if und in SKIP_EXPIRY_DAY:
            # Weekly index (Nifty): if today IS the expiry day, skip it and use NEXT week's expiry.
            df = df[df["expiry"] > today]
            if df.empty:
                raise RuntimeError(f"No {und} expiry after {today} in the option chain")
        else:
            df = df[df["expiry"] >= today]
        return df[df["expiry"] == df["expiry"].min()]

    def quotes(self, symbols):
        groups = {}                                           # NFO symbols and BFO (Sensex) symbols are asked separately
        for sy in symbols:
            groups.setdefault(exchange_of(sy), []).append(sy)
        out = {}
        for ex, syms in groups.items():
            d = self._req("POST", "/quote/multiQuote", json={ex: syms})
            for q in d.get("multiQuotes", []):
                out[q["tradingSymbol"]] = dict(ltp=num(q.get("lastTradePrice")), oi=num(q.get("openInterest")),
                                               lot=q.get("lotSize"))
        return out


# =====================================================================
#                              INDICATORS
# =====================================================================
def to_timeframe(df1, tf, closed_only=True):
    """1-min candles -> tf-min candles. closed_only=False keeps the forming candle."""
    first_tod = df1.index.time.min()
    if first_tod >= dt.time(9, 16):               # candles labelled by END time
        df1 = df1.copy()
        df1.index = df1.index - pd.Timedelta(minutes=1)
    last_start = df1.index.max()
    out = df1.resample(f"{tf}min").agg({"open": "first", "high": "max", "low": "min",
                                        "close": "last", "volume": "sum"}).dropna(subset=["open"])
    if closed_only:
        out = out[out.index + pd.Timedelta(minutes=tf - 1) <= last_start]
    return out


def add_indicators(df, tf):
    df = df.copy()
    df["ema9"] = df["close"].ewm(span=9, adjust=False).mean()
    df["bb_mid"] = df["close"].rolling(20).mean()
    sd = df["close"].rolling(20).std()
    df["bb_up"], df["bb_lo"] = df["bb_mid"] + 2 * sd, df["bb_mid"] - 2 * sd

    tp = (df["high"] + df["low"] + df["close"]) / 3
    day = df.index.date
    df["vwap"] = (tp * df["volume"]).groupby(day).cumsum() / df["volume"].groupby(day).cumsum()

    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    df["atr"] = tr.rolling(14).mean()

    # higher-timeframe bins aligned to the NSE session start (09:15), not midnight
    htf = df["close"].resample(f"{HTF_MIN[tf]}min", offset="15min").last().dropna()
    e9, e21 = htf.ewm(span=9, adjust=False).mean(), htf.ewm(span=21, adjust=False).mean()
    bias = (e9 > e21).astype(int) - (e9 < e21).astype(int)
    df["bias_htf"] = bias.reindex(df.index, method="ffill").fillna(0)
    return df


def trend_reversal(df):
    """Trend-reversal pattern (confirmed on candle close).
    BUY : a candle (A or B) pierces the LOWER band with its low, B is a positive (green) candle,
          and the next candle C closes ABOVE B's high.
    SELL: a candle (A or B) pierces the UPPER band with its high, B is a negative (red) candle,
          and the next candle C closes BELOW B's low."""
    if len(df) < 4:
        return None
    a, b, c = df.iloc[-3], df.iloc[-2], df.iloc[-1]
    if pd.isna(a["bb_lo"]) or pd.isna(b["bb_lo"]):
        return None
    if (a["low"] < a["bb_lo"] or b["low"] < b["bb_lo"]) and b["close"] > b["open"] and c["close"] > b["high"]:
        return "BUY"
    if (a["high"] > a["bb_up"] or b["high"] > b["bb_up"]) and b["close"] < b["open"] and c["close"] < b["low"]:
        return "SELL"
    return None


reversal_pattern = trend_reversal          # old name kept for compatibility


# ---- single-candle patterns: Hammer / Shooting Star / Hanging Man (separate indicator, used by the dashboard) ----
PAT_WICK_RATIO   = 2.0      # long wick must be at least this many x the candle BODY
PAT_OPP_WICK_MAX = 0.20     # the opposite (short) wick may be at most this fraction of the candle's high-low range
PAT_TREND_N      = 5        # candles before the pattern candle used to judge the prior trend
PAT_TREND_ATR    = 0.5      # prior trend must have moved at least this many x ATR
PAT_MIN_RANGE_ATR = 0.4     # ignore tiny candles: range must be at least this many x ATR
PAT_CONFIRM      = True     # True = wait for the NEXT candle to confirm (Hammer: closes above its high;
                            #        Shooting Star / Hanging Man: closes below its low)


def candle_pattern(df):
    """Hammer (BUY), Shooting Star (SELL) and Hanging Man (SELL) on the last CLOSED candle of `df`
    (df must already have the ATR column from add_indicators).  Returns (name, side) or None.
      Hammer       : after a DOWN move, long lower wick (>= 2 x body), tiny upper wick      -> BUY
      Shooting Star: after an UP move,   long upper wick (>= 2 x body), tiny lower wick      -> SELL
      Hanging Man  : after an UP move,   long lower wick (>= 2 x body), tiny upper wick      -> SELL"""
    extra = 1 if PAT_CONFIRM else 0
    if len(df) < PAT_TREND_N + 3 + extra:
        return None
    k = df.iloc[-2] if PAT_CONFIRM else df.iloc[-1]          # k = the pattern candle
    conf = df.iloc[-1] if PAT_CONFIRM else None
    pos = len(df) - 2 - extra                                # position of the candle just before the pattern candle
    atr = df["atr"].iloc[-1]
    if pd.isna(atr) or atr <= 0:
        return None
    o, h, l, c = float(k["open"]), float(k["high"]), float(k["low"]), float(k["close"])
    rng = h - l
    if rng < PAT_MIN_RANGE_ATR * atr:
        return None
    body = max(abs(c - o), rng * 0.02)
    upper, lower = h - max(o, c), min(o, c) - l
    move = float(df["close"].iloc[pos]) - float(df["close"].iloc[pos - PAT_TREND_N])   # trend BEFORE the pattern candle
    was_down, was_up = move <= -PAT_TREND_ATR * atr, move >= PAT_TREND_ATR * atr
    long_low = lower >= PAT_WICK_RATIO * body and upper <= PAT_OPP_WICK_MAX * rng
    long_up = upper >= PAT_WICK_RATIO * body and lower <= PAT_OPP_WICK_MAX * rng
    if long_low and was_down:
        name, side = "HAMMER", "BUY"
    elif long_up and was_up:
        name, side = "SHOOTING STAR", "SELL"
    elif long_low and was_up:
        name, side = "HANGING MAN", "SELL"
    else:
        return None
    if conf is not None:                                     # optional confirmation candle
        if side == "BUY" and not conf["close"] > h:
            return None
        if side == "SELL" and not conf["close"] < l:
            return None
    return name, side


def _dir(series, n, atr, flat_k):
    """+1 rising, -1 falling, 0 flat (change over n candles compared with flat_k x ATR)."""
    if len(series) <= n or pd.isna(series.iloc[-1]) or pd.isna(series.iloc[-1 - n]):
        return 0
    d, thr = series.iloc[-1] - series.iloc[-1 - n], flat_k * (atr if atr == atr else 0.0)
    return 1 if d > thr else -1 if d < -thr else 0


def pcr_agrees(side, pcr):
    """Option-chain OI view: BUY needs PCR >= PCR_BUY_MIN, SELL needs 0 < PCR <= PCR_SELL_MAX (0 = no OI data -> neither)."""
    return (pcr >= PCR_BUY_MIN) if side == "BUY" else (0 < pcr <= PCR_SELL_MAX)


def volume_ratio(df):
    """Volume of the last candle / its average.  Average = same time-of-day candle of the previous VOL_SLOT_DAYS days
    (needs >= 2 of them), otherwise the previous VOL_LOOKBACK candles.  None = no volume data."""
    if df["volume"].isna().all():
        return None
    last = df.iloc[-1]
    vavg = float("nan")
    if VOL_SAME_SLOT:
        slot = df[(df.index.time == df.index[-1].time()) & (df.index.date < df.index[-1].date())]["volume"].tail(VOL_SLOT_DAYS)
        slot = slot[slot > 0]
        if len(slot) >= 2:
            vavg = float(slot.mean())
    if not (vavg == vavg and vavg > 0):
        vavg = df["volume"].iloc[-1 - VOL_LOOKBACK:-1].mean() if len(df) > VOL_LOOKBACK else float("nan")
    return float(last["volume"] / vavg) if (vavg == vavg and vavg > 0) else None


def sr_room_ok(side, close, atr, sr):
    """False when price is pinned right under the Call-OI wall (BUY) / right above the Put-OI floor (SELL).  sr = (support, resistance)."""
    if not sr or not SR_ROOM_ATR or not atr:
        return True
    sup, res = sr
    if side == "BUY" and res and res > close:
        return (res - close) >= SR_ROOM_ATR * atr
    if side == "SELL" and sup and sup < close:
        return (close - sup) >= SR_ROOM_ATR * atr
    return True


def setup_rules(df, pcr, tf, sr=None):
    """Evaluate the strategy on the LAST candle of df.
      Bollinger : mid band rising + close above mid (BUY) | lower band rising, touch & close back above (BUY)
                  | upper band rising + close above it (BUY)  - and the mirror image for SELL
      9 EMA     : rising EMA + close above (BUY) | falling EMA + close below (SELL)
      Volume    : signal candle volume >= VOL_MULT x average of the previous 20 candles, candle in signal direction
      Bias      : VWAP + higher-timeframe trend must agree
      Reversal  : see trend_reversal()          OI : futures OI build-up + PCR"""
    c = df.iloc[-1]
    atr = float(c["atr"]) if not pd.isna(c["atr"]) else float((df["high"] - df["low"]).tail(14).mean())
    d_mid = _dir(df["bb_mid"], BB_DIR_LOOKBACK, atr, BB_FLAT_ATR)
    d_up = _dir(df["bb_up"], BB_DIR_LOOKBACK, atr, BB_FLAT_ATR)
    d_lo = _dir(df["bb_lo"], BB_DIR_LOOKBACK, atr, BB_FLAT_ATR)
    d_ema = _dir(df["ema9"], EMA_DIR_LOOKBACK, atr, EMA_FLAT_ATR)
    close = c["close"]
    bb = {"BUY": [], "SELL": []}
    if d_mid > 0 and close > c["bb_mid"]: bb["BUY"].append("Mid band rising, close above")
    if d_lo > 0 and c["low"] <= c["bb_lo"] and close > c["bb_lo"]: bb["BUY"].append("Lower band rising, touch & close above")
    if d_up > 0 and close > c["bb_up"]: bb["BUY"].append("Upper band rising, close above")
    if d_mid < 0 and close < c["bb_mid"]: bb["SELL"].append("Mid band falling, close below")
    if d_up < 0 and c["high"] >= c["bb_up"] and close < c["bb_up"]: bb["SELL"].append("Upper band falling, touch & close below")
    if d_lo < 0 and close < c["bb_lo"]: bb["SELL"].append("Lower band falling, close below")
    ema = {"BUY": d_ema > 0 and close > c["ema9"], "SELL": d_ema < 0 and close < c["ema9"]}
    bias = "Bullish" if (close > c["vwap"] and c["bias_htf"] >= 0) else "Bearish" if (close < c["vwap"] and c["bias_htf"] <= 0) else "Neutral"
    rev = trend_reversal(df)
    oi_dir, oi_name = futures_oi_view(df, tf)
    vol_ratio = volume_ratio(df)                                                       # None = no volume data
    out = dict(bias=bias, oi_name=oi_name, atr=atr, dirs=dict(up=d_up, mid=d_mid, lo=d_lo, ema=d_ema), vol_ratio=vol_ratio,
               cdir=1 if close > c["open"] else -1 if close < c["open"] else 0)
    for side, want in (("BUY", "Bullish"), ("SELL", "Bearish")):
        fo = oi_dir == side
        po = pcr_agrees(side, pcr)
        room = sr_room_ok(side, float(close), atr, sr)
        vol_ok = True if vol_ratio is None else (vol_ratio >= VOL_MULT and out["cdir"] == (1 if side == "BUY" else -1))
        conds = {"Bollinger": bool(bb[side]), "9EMA": bool(ema[side]), "Bias": bias == want, "Volume": bool(vol_ok),
                 "Reversal": rev == side, "FutOI": bool(fo), "OptOI": bool(po)}
        oi_ok = (int(fo) + int(po)) >= OI_MIN
        v_ok = vol_ok or not VOL_REQUIRED
        out[side] = dict(conds=conds, bb_why=" + ".join(bb[side]),
                         room=room,
                         main=conds["Bollinger"] and conds["9EMA"] and conds["Bias"] and oi_ok and v_ok and room,
                         rev=conds["Reversal"] and oi_ok and v_ok and room)
    return out


def decide(df, tf, pcr, sr=None):
    """-> (side, setup, why, rules).  setup = 'MAIN' (Bollinger+EMA+Bias+OI) or 'REV' (trend-reversal+OI).
    A MAIN signal fires only when the setup is NEW on this candle (it was not already true one candle ago)."""
    r = setup_rules(df, pcr, tf, sr)
    prev = setup_rules(df.iloc[:-1], pcr, tf, sr) if len(df) > 26 else None
    for side in ("BUY", "SELL"):
        sd = r[side]
        if sd["main"] and not (prev and prev[side]["main"]):
            vt = f" + Volume {r['vol_ratio']:.1f}x avg" if r["vol_ratio"] else ""
            return side, "MAIN", f"{sd['bb_why']} + 9EMA {'rising' if side == 'BUY' else 'falling'} + Bias {r['bias']}{vt}", r
        if sd["rev"]:
            vt = f" + Volume {r['vol_ratio']:.1f}x avg" if r["vol_ratio"] else ""
            return side, "REV", f"Trend reversal pattern (band pierce + confirm candle) + OI{vt}", r
    return None, None, "", r


def band_targets(df, side, rules=None, setup=None):
    """Futures Target-1 / Target-2 from the Bollinger bands (nearest bands in the trade direction).
    Ladder: lower-3SD, lower, mid, upper, upper-3SD. The outer 3SD band is used only when that band is trending
    in the trade direction."""
    c = df.iloc[-1]
    atr = float(c["atr"]) if not pd.isna(c["atr"]) else float((df["high"] - df["low"]).tail(14).mean())
    mid, up, lo = float(c["bb_mid"]), float(c["bb_up"]), float(c["bb_lo"])
    h = up - mid
    d = (rules or {}).get("dirs", {})
    ladder = [("Lower 3SD band", mid - 1.5 * h), ("Lower band", lo), ("Mid band", mid), ("Upper band", up), ("Upper 3SD band", mid + 1.5 * h)]
    spot, gap = float(c["close"]), BAND_MIN_ATR * atr
    if side == "BUY":
        lv = [(n, v) for n, v in ladder if v >= spot + gap and not (n == "Upper 3SD band" and d.get("up", 1) <= 0)]
        lv.sort(key=lambda x: x[1])
    else:
        lv = [(n, v) for n, v in ladder if v <= spot - gap and not (n == "Lower 3SD band" and d.get("lo", -1) >= 0)]
        lv.sort(key=lambda x: -x[1])
    sign = 1 if side == "BUY" else -1
    while len(lv) < 2:                                        # not enough bands ahead -> ATR based
        lv.append((f"{len(lv) + 1}.0 x ATR", spot + sign * atr * (len(lv) + 1)))
    t1, t2 = lv[0][1], lv[1][1]
    if (t2 - t1) * sign < 0.5 * atr:                          # keep T2 clearly beyond T1
        t2, lv[1] = t1 + sign * atr, (f"T1 + 1.0 x ATR", t1 + sign * atr)
    out = dict(fut_t1=round(t1, 2), fut_t2=round(t2, 2), basis=f"T1 {lv[0][0]} • T2 {lv[1][0]}")
    if setup == "REV" and len(df) >= 3:
        # TREND-REVERSAL: T1 = 60% of the way from entry to the MID band (lower-band reversal BUY -> up to mid,
        # upper-band reversal SELL -> down to mid).  T2 stays the normal band target.  If price is already at / beyond
        # the mid band there is no room -> the normal ladder above is kept.
        room = (mid - spot) * sign
        if room > 0.3 * atr:
            t1r = spot + sign * REV_T1_FRAC * room
            t2r = lv[1][1] if (lv[1][1] - t1r) * sign >= 0.5 * atr else t1r + sign * atr
            out.update(fut_t1=round(t1r, 2), fut_t2=round(t2r, 2), t1_frac=1.0,
                       basis=f"REV T1 {int(REV_T1_FRAC * 100)}% to Mid band • T2 {lv[1][0] if t2r == lv[1][1] else 'T1 + 1.0 x ATR'}")
        a_, b_ = df.iloc[-3], df.iloc[-2]
        if side == "BUY":
            out["fut_sl"] = round(min(float(a_["low"]), float(b_["low"])) - REV_SL_BUFFER * atr, 2)
        else:
            out["fut_sl"] = round(max(float(a_["high"]), float(b_["high"])) + REV_SL_BUFFER * atr, 2)
    return out


def futures_oi_view(df, tf):
    n = OI_LOOKBACK[tf]
    if len(df) <= n or pd.isna(df["oi"].iloc[-1]) or pd.isna(df["oi"].iloc[-1 - n]):
        return None, "OI n/a (warming up)"
    c, ref = df.iloc[-1], df.iloc[-1 - n]
    up, oi_up = c["close"] > ref["close"], c["oi"] > ref["oi"]
    if up and oi_up: return "BUY", "Long Buildup"
    if not up and oi_up: return "SELL", "Short Buildup"
    if up and not oi_up: return "BUY", "Short Covering"
    return "SELL", "Long Unwinding"


def pick_chain(chain, spot, step=50, rng=4500):
    """Strikes used to CHOOSE the option.  Much wider than the PCR window: a Rs200-250 Bank Nifty option
    (monthly expiry) can be 2000+ points away from the spot - the narrow PCR window used to cut it off."""
    atm = round(spot / step) * step
    return chain[(chain["strike"] >= atm - rng) & (chain["strike"] <= atm + rng)]


def option_chain_view(chain, spot, step=50, rng=None):
    rng = rng or STRIKES_RANGE
    atm = round(spot / step) * step
    sub = chain[(chain["strike"] >= atm - rng) & (chain["strike"] <= atm + rng)]
    ce, pe = sub[sub["type"] == "CE"], sub[sub["type"] == "PE"]
    pcr = round(pe["oi"].sum() / ce["oi"].sum(), 2) if ce["oi"].sum() else 0
    support = pe.loc[pe["oi"].idxmax(), "strike"] if len(pe) else None
    resist = ce.loc[ce["oi"].idxmax(), "strike"] if len(ce) else None
    return pcr, support, resist, sub


# =====================================================================
#                             SIGNAL ENGINE
# =====================================================================
def analyze(api, df, tf):
    """df must already contain indicators + 'oi' column."""
    if len(df) < 25:
        log(f"Only {len(df)} candles of {tf}-min available - waiting for more data")
        return None
    c = df.iloc[-1]
    spot = c["close"]
    chain = api.option_chain()
    pcr, support, resistance, sub = option_chain_view(chain, spot)
    side, setup, why, rules = decide(df, tf, pcr, (support, resistance))
    if not side:
        return None
    conds = rules[side]["conds"]
    tg = band_targets(df, side, rules, setup=setup)
    return dict(side=side, setup=setup, why=why, score=sum(bool(v) for v in conds.values()), conds=conds, spot=spot,
                atr=c["atr"], oi_name=rules["oi_name"], pcr=pcr, support=support, resistance=resistance, chain=pick_chain(chain, spot),
                candle_time=df.index[-1], **tg)


def pick_option(sig, api=None, cfg=None):
    """Choose the CE (BUY) / PE (SELL) whose LIVE premium is inside [min_premium, max_premium].
    The option-chain LTP is often stale or 0 for far strikes, so it is NOT used to reject a strike:
    every OTM strike (plus the ITM window) with a plausible or missing chain price is re-quoted LIVE and the
    range check is done on the LIVE price only.  Highest open interest among the in-range strikes wins."""
    cfg = cfg or {}
    mn, mx, itm = cfg.get("min_premium", MIN_PREMIUM), cfg.get("max_premium", MAX_PREMIUM), cfg.get("itm_window", 100)
    typ = "CE" if sig["side"] == "BUY" else "PE"
    lo, hi = (mn * 0.4, mx * 2.5) if api else (mn, mx)          # wide pre-filter on the (possibly stale) chain price
    cands, n_all, n_zero = [], 0, 0
    for _, r in sig["chain"][sig["chain"]["type"] == typ].iterrows():
        otm = r["strike"] >= sig["spot"] if typ == "CE" else r["strike"] <= sig["spot"]
        if not otm and abs(r["strike"] - sig["spot"]) > itm:
            continue
        n_all += 1
        p = num(r["ltp"])
        if api and p <= 0:                                        # chain has no price for this strike -> let the live quote decide
            n_zero += 1
        elif not (lo <= p <= hi):
            continue
        cands.append(dict(symbol=r["symbol"], ltp=float(p), strike=float(r["strike"]),
                          delta=float(num(r["delta"])), type=typ, expiry=r["expiry"], oi=num(r.get("oi"))))
    cands.sort(key=lambda c: abs(c["strike"] - sig["spot"]))
    cands = cands[:75]
    live_px = []
    if api and cands:
        live = []
        for i in range(0, len(cands), 25):                        # quote in chunks of 25 symbols
            chunk = cands[i:i + 25]
            try:
                q = api.quotes([c["symbol"] for c in chunk])
            except Exception as e:
                log(f"Live re-quote failed ({e}) - using option-chain prices for {len(chunk)} strikes")
                live += [c for c in chunk if c["ltp"] > 0]
                continue
            for c in chunk:
                p = q.get(c["symbol"], {}).get("ltp")
                if p and p > 0:                                   # live price replaces the chain price
                    c["chain_ltp"], c["ltp"] = c["ltp"], float(p)
                    live.append(c)
        cands = live
        live_px = sorted(c["ltp"] for c in cands)
    cands = [c for c in cands if mn <= c["ltp"] <= mx]
    # ACTIVE option = highest open interest among the strikes whose live premium is in range (tie -> higher premium)
    best = max(cands, key=lambda c: (c["oi"], c["ltp"])) if cands else None
    if best and abs(best.get("chain_ltp", best["ltp"]) - best["ltp"]) > 0.5:
        log(f"{best['symbol']}: option-chain price {best['chain_ltp']:.2f} was stale -> using live {best['ltp']:.2f}")
    if not best:                                                  # say WHY nothing was found
        rng_txt = f"{int(sig['chain']['strike'].min())}-{int(sig['chain']['strike'].max())}" if len(sig["chain"]) else "empty"
        log(f"No {typ} in Rs{mn}-{mx}: {n_all} strikes checked ({n_zero} had no chain price), strikes {rng_txt}, "
            + (f"live premiums found Rs{live_px[0]:.1f}-{live_px[-1]:.1f}" if live_px else "no live premium came back")
            + f", spot {sig['spot']:.0f}")
    return best


# =====================================================================
#                            TRADE MANAGER
# =====================================================================
class Trade:
    def __init__(self, opt, spot=None, fut_t1=None, fut_t2=None, t1_frac=None, fut_sl=None):
        self.symbol, self.entry = opt["symbol"], tick_round(opt["ltp"])
        self.sl = tick_round(self.entry * (1 - SL_PCT / 100))
        self.fixed_t1 = t1_frac is not None                  # trend-reversal: T1 is fixed from the ENTRY (does not follow the band)
        g1, g2, self.basis = T1_PCT, T2_PCT, "fixed %"
        d = abs(num(opt.get("delta")))
        self.delta, self.spot0, self.fut_t1 = d, spot, fut_t1
        self.sign = 1 if (fut_t1 and spot and fut_t1 >= spot) else -1
        self.band_based = False
        if spot and fut_t1 and fut_t2 and d >= 0.05:          # option targets from the FUTURES band targets via delta
            g1 = abs(fut_t1 - spot) * d / self.entry * 100
            g2 = abs(fut_t2 - spot) * d / self.entry * 100
            g1 = min(max(g1, T1_MIN_PCT), T1_MAX_PCT)
            g2 = min(max(g2, g1 + 10), max(T2_MAX_PCT, g1 + 10))     # T2 is worked out from the FULL band target - unchanged
            g1 *= (T1_BAND_FRAC if t1_frac is None else t1_frac)     # Target 1 = 80% of the band target (trend-reversal: already 60% to mid)
            self.basis, self.band_based = ("Bollinger bands (T1 = 80%)" if t1_frac is None else "Trend reversal (T1 = 60% to Mid band)"), True
            if fut_sl:                                               # trend-reversal: SL at the pattern low/high, only if TIGHTER than SL_PCT
                sl_pct = abs(spot - fut_sl) * d / self.entry * 100
                sl_pct = min(SL_PCT, max(sl_pct, REV_SL_MIN_PCT))
                self.sl = tick_round(self.entry * (1 - sl_pct / 100))
        self.t1 = tick_round(self.entry * (1 + g1 / 100))
        self.t2 = tick_round(self.entry * (1 + g2 / 100))
        self.high = self.low = self.entry
        self.t1_hit = self.near_hit = self.t2_hit = False
        self.t1_price = None                                    # price recorded as TARGET 1 (the "near target" price if that fired first)
        self.active = True
        self.exit_price = self.exit_reason = None
        self.events = []                                        # drained by the dashboard journal

    def _ev(self, kind, price, msg, voice=None):
        self.events.append(dict(kind=kind, price=price, msg=msg))
        log(msg)
        if voice:
            speak(voice)

    def _close(self, ltp, reason, voice):
        self.active, self.exit_price, self.exit_reason = False, ltp, reason
        self._ev("EXIT", ltp, f"{'❌' if ('SL' in reason or 'STOP' in reason) else '🎯' if 'TARGET' in reason else '⏰'} {reason} {self.symbol}  LTP {ltp} (SL {self.sl})", voice)

    def force_close(self, ltp, reason="REVERSE SIGNAL", voice=None):
        """Close the trade by decision (reverse signal / 3 PM time exit). voice='' = say nothing."""
        if self.active:
            if voice is None:
                voice = "Reverse signal. Position closed" if "REVERSE" in reason else "Position closed"
            self._close(ltp or self.entry, reason, voice)

    def retarget_t1(self, fut_t1):
        """The Bollinger band moved -> move Target 1 with it (same 80% rule, same safety limits), up OR down.
        Only while Target 1 is not yet hit.  Target 2 stays as it was.  Returns True when T1 changed."""
        if self.fixed_t1:
            return False
        if not (self.active and self.band_based and not self.t1_hit and fut_t1 and self.spot0 and self.delta >= 0.05):
            return False
        g1 = (fut_t1 - self.spot0) * self.sign * self.delta / self.entry * 100        # option % gain if futures reach the new band
        g1 = min(max(g1, T1_MIN_PCT), T1_MAX_PCT) * T1_BAND_FRAC
        new = min(tick_round(self.entry * (1 + g1 / 100)), tick_round(self.t2 - 1))     # always below Target 2
        self.fut_t1 = fut_t1
        if abs(new - self.t1) < 0.05:
            return False
        old, self.t1 = self.t1, new
        self._ev("T1_MOVE", new, f"↕ Band moved -> Target 1 {old} -> {new} (80% of band {fut_t1})")
        return True

    def update(self, ltp):
        if not self.active or ltp is None or ltp <= 0:
            return
        self.high, self.low = max(self.high, ltp), min(self.low, ltp)
        # TARGET 1 counts as reached as soon as the HIGH touched it - checked BEFORE every exit rule, so a quick
        # fall back (trailing SL / cost exit) can never hide the fact that Target 1 was reached.
        if not self.t1_hit and self.high >= self.t1:
            self.t1_hit = True
            self.sl = max(self.sl, self.entry)
            self._ev("T1", ltp, f"🎯 TARGET 1 HIT {self.symbol} {ltp} (high {self.high}) -> trailing SL ON", "Target one hit")
        if ltp <= self.sl:
            reason = "TRAILING SL HIT" if self.t1_hit else ("SL AT COST HIT" if self.sl >= self.entry else "STOP LOSS HIT")
            self._close(ltp, reason, reason.title().replace("Sl", "Stop loss"))
            return
        if self.near_hit and not self.t1_hit and ltp <= self.entry * (1 + NEAR_COST_EXIT_PCT / 100):
            self._close(ltp, "NEAR COST EXIT", "Price back near cost. Exit position")     # came near T1, now falling back to cost
            return
        if not self.near_hit and not self.t1_hit and ltp >= self.entry + NEAR_T1_FRAC * (self.t1 - self.entry):
            self.near_hit = True
            self.t1_price = ltp                                  # NEAR TARGET price is recorded as TARGET 1 (journal)
            self.sl = max(self.sl, self.entry)
            self._ev("NEAR_T1", ltp, f"⚠ Almost Target 1 ({ltp} vs T1 {self.t1}) -> recorded as Target 1, SL moved to cost {self.sl}",
                     "Near target one. Cover target one. Place trailing stop loss")
        if self.t1_hit:
            trail = tick_round(self.high * (1 - TRAIL_PCT / 100))
            if trail > self.sl:
                self.sl = trail
                self._ev("TRAIL", ltp, f"🔼 Trailing SL -> {self.sl} (High {self.high})")
        if ltp >= self.t2:
            self.t2_hit = True
            self._ev("T2", ltp, f"🎯 TARGET 2 HIT {self.symbol} {ltp}")           # T2 is ALWAYS recorded (journal event)
            self._close(ltp, "TARGET 2 HIT", "Target two hit. Book profit")


def announce(api, sig, opt, tf):
    tr = Trade(opt)
    speak("Buy" if sig["side"] == "BUY" else "Sell")
    try:
        lot = api.quotes([opt["symbol"]]).get(opt["symbol"], {}).get("lot", "?")
    except Exception:
        lot = "?"
    print("\n" + "=" * 64)
    print(f" {'🟢 BUY' if sig['side'] == 'BUY' else '🔴 SELL'} SIGNAL | Samco | {tf}-min | "
          f"Nifty Fut {sig['spot']:.1f} | Candle {sig['candle_time']:%H:%M} | Score {sig['score']}/6")
    print(" Confirm : " + ", ".join(f"{k}{'✔' if v else '✘'}" for k, v in sig["conds"].items()))
    print(f" Fut OI  : {sig['oi_name']}   | PCR {sig['pcr']}")
    print(f" Support (max PE OI) {sig['support']}   Resistance (max CE OI) {sig['resistance']}")
    print("-" * 64)
    print(f" OPTION   : {opt['symbol']}  (Lot {lot}, Delta {opt['delta']})")
    print(f" ENTRY    : ₹{tr.entry}")
    print(f" TARGET 1 : ₹{tr.t1}     TARGET 2 : ₹{tr.t2}")
    print(f" STOP LOSS: ₹{tr.sl}     (Trailing starts after Target 1)")
    fsl = sig["spot"] - sig["atr"] if sig["side"] == "BUY" else sig["spot"] + sig["atr"]
    print(f" Futures reference SL ~ {fsl:.0f} (1 ATR)")
    print("=" * 64 + "\n")
    return tr


# =====================================================================
#                      SHARED STATE (engine <-> charts)
# =====================================================================
class State:
    def __init__(self, tf, fut_symbol):
        self.lock = threading.RLock()
        self.tf = tf                    # changed by the chart radio button
        self.fut_symbol = fut_symbol
        self.fut_df = None              # futures candles + indicators
        self.signals = []               # (candle_time, "BUY"/"SELL", price)
        self.opt_symbol = None
        self.opt_df = None
        self.trade = None               # kept after it ends so levels stay on chart
        self.live_ltp = None
        self.ver = 0                    # bump -> charts redraw
        self.fut_tf = None              # timeframe the futures data was built for
        self.opt_tf = None              # timeframe the option data was built for
        self.wake = threading.Event()   # set by the chart to wake the engine immediately

    def touch(self):
        self.ver += 1


# =====================================================================
#                           ENGINE (worker thread)
# =====================================================================
class Engine:
    def __init__(self, api, st, fut):
        self.api, self.st, self.fut = api, st, fut
        self.tf = st.tf
        self.oi_hist, self.last_key, self.last_sig_time = {}, None, None
        self.opt_t = 0.0
        self.df1 = None                 # cached 1-min futures candles (instant timeframe switch)

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:
                log(f"Error: {e}")
            self.st.wake.wait(POLL_SECONDS)      # wakes at once when timeframe is clicked
            self.st.wake.clear()

    def _commit_fut(self, df, tf):
        with self.st.lock:
            if self.st.tf != tf:                 # user switched meanwhile -> drop stale data
                return False
            self.st.fut_df, self.st.fut_tf = df, tf
            self.st.touch()
        return True

    # ---- timeframe switched from the chart window ----
    def _check_tf_switch(self):
        if self.st.tf == self.tf:
            return
        self.tf = self.st.tf
        self.oi_hist, self.last_key, self.last_sig_time = {}, None, None
        self.opt_t = 0.0
        with self.st.lock:
            self.st.fut_df, self.st.opt_df = None, None
            self.st.fut_tf, self.st.opt_tf = None, None
            self.st.signals.clear()
            self.st.touch()
        log(f"⏱  Timeframe switched to {self.tf}-min - reloading charts")
        if self.df1 is not None:                 # rebuild instantly from cached 1-min data
            df = to_timeframe(self.df1, self.tf)
            if not df.empty:
                df["oi"] = np.nan
                self._commit_fut(add_indicators(df, self.tf), self.tf)

    def step(self):
        st, api = self.st, self.api
        self._check_tf_switch()
        tf, now = self.tf, dt.datetime.now()
        market_open = now.weekday() <= 4 and MARKET_START <= now.time() <= MARKET_END

        # 1) manage open trade
        tr = st.trade
        if tr and tr.active:
            q = api.quotes([tr.symbol]).get(tr.symbol)
            if q:
                tr.update(q["ltp"])
                st.live_ltp = q["ltp"]
                st.touch()

        if now.weekday() <= 4 and now.time() >= SQUAREOFF_TIME:       # 3 PM: cover everything
            if tr and tr.active:
                tr.force_close(st.live_ltp or tr.entry, "TIME EXIT 3 PM", voice="")
            if now.time() < MARKET_CLOSE and getattr(self, "_sq_day", None) != now.date():
                self._sq_day = now.date()
                log("⏰ 3:00 PM - COVER ALL POSITIONS")
                speak("Three P M. Cover all open positions")

        # outside market hours: load charts once per timeframe, then idle
        idle = not market_open and self.last_key is not None

        # 2) new candle?
        key = now.replace(minute=now.minute - now.minute % tf, second=0, microsecond=0)
        processed = False
        if not idle and key != self.last_key and (self.last_key is None or now.second >= 8):
            df1 = api.candles_1m(self.fut["tradingSymbol"], LOOKBACK_DAYS)
            self.df1 = df1
            df = to_timeframe(df1, tf)
            if df.empty:
                return
            expected = key - dt.timedelta(minutes=tf)          # start time of the candle that just closed
            if (market_open and self.last_key is not None and df.index[-1] < expected
                    and (now - key).total_seconds() < 90):
                log(f"{tf}-min candle {expected:%H:%M} not published yet - retrying")
                return                                         # retry next poll (don't skip the candle)
            self.last_key, processed = key, True

            try:
                oi = num(api.nifty_future().get("openInterest"), np.nan)
            except Exception:
                oi = np.nan
            self.oi_hist[df.index[-1]] = oi
            df["oi"] = pd.Series(self.oi_hist).reindex(df.index)
            df = add_indicators(df, tf)
            if not self._commit_fut(df, tf):
                return

            if market_open and not (tr and tr.active):
                if entries_allowed(now, tf):
                    self._check_signal(df, tf)
                elif too_early(now, tf):
                    log(f"Signals start only after the first {SIGNAL_START_TIME:%I:%M} {tf}-min candle closes - signal check skipped")
                else:
                    log(f"No new positions after {NO_NEW_ENTRY_TIME:%I:%M %p} - signal check skipped")

        # 3) option chart refresh
        if st.opt_symbol:
            tr = st.trade
            due = (processed
                   or (st.opt_df is None and time.time() - self.opt_t > 10)
                   or (tr and tr.active and time.time() - self.opt_t > 30))
            if due:
                self._load_option(tf)

    def _check_signal(self, df, tf):
        st = self.st
        sig = analyze(self.api, df, tf)
        if not sig:
            log(f"{tf}-min candle {df.index[-1]:%H:%M} closed: no signal")
            return
        gap_ok = (self.last_sig_time is None or
                  sig["candle_time"] - self.last_sig_time >= dt.timedelta(minutes=tf * COOLDOWN_CANDLES))
        if not gap_ok:
            return
        with st.lock:                                           # arrow on the futures chart
            st.signals.append((sig["candle_time"], sig["side"], float(sig["spot"])))
            st.touch()
        opt = pick_option(sig, self.api)
        if not opt:
            log(f"{sig['side']} signal but no option between ₹{MIN_PREMIUM}-{MAX_PREMIUM}")
            return
        self.last_sig_time = sig["candle_time"]
        tr = announce(self.api, sig, opt, tf)
        with st.lock:
            st.trade, st.opt_symbol, st.opt_df, st.live_ltp = tr, opt["symbol"], None, opt["ltp"]
            st.opt_tf = None
            st.touch()
        self._load_option(tf)

    def _load_option(self, tf):
        self.opt_t = time.time()
        st = self.st
        try:
            d1 = self.api.candles_1m(st.opt_symbol, 2)
            d = to_timeframe(d1, tf, closed_only=False)
            d["ema9"] = d["close"].ewm(span=9, adjust=False).mean()
            with st.lock:
                if st.tf != tf:
                    return
                st.opt_df, st.opt_tf = d, tf
                st.touch()
        except Exception as e:
            log(f"Option chart load failed ({st.opt_symbol}): {e}")


# =====================================================================
#                               CHARTS
# =====================================================================
def _draw_candles(ax, d):
    x = np.arange(len(d))
    o, h, l, c = (d[k].values for k in ("open", "high", "low", "close"))
    cols = np.where(c >= o, "#26a69a", "#ef5350")
    ax.vlines(x, l, h, colors=cols, linewidth=1)
    min_h = max((h.max() - l.min()) * 0.002, 1e-6)
    ax.bar(x, np.maximum(np.abs(c - o), min_h), bottom=np.minimum(o, c), color=list(cols), width=0.7)
    step = max(1, len(d) // 8)
    ticks = list(range(0, len(d), step))
    labels = []
    for i in ticks:
        t = d.index[i]
        new_day = i == 0 or d.index[i - 1].date() != t.date()
        labels.append(t.strftime("%d-%b %H:%M") if new_day else t.strftime("%H:%M"))
    ax.set_xticks(ticks)
    ax.set_xticklabels(labels, fontsize=8)
    ax.set_xlim(-1, len(d) + 6)
    ax.grid(alpha=0.25)


def _setup_hover(ax, d):
    """Top-centre OHLC read-out; updated by the mouse handler in build_gui()."""
    ax._cdata = d
    ax._info = ax.text(0.5, 0.985, "", transform=ax.transAxes, ha="center", va="top", fontsize=10,
                       family="monospace", fontweight="bold",
                       bbox=dict(fc="white", ec="#999999", alpha=0.9, pad=3))
    ax._hl = ax.axvline(-10, color="#555555", lw=0.8, alpha=0.6)
    _show_candle(ax, len(d) - 1)


def _show_candle(ax, i):
    d = ax._cdata
    r = d.iloc[i]
    col = "#00897b" if r["close"] >= r["open"] else "#d32f2f"
    ax._info.set_color(col)
    ax._info.set_text(f"{d.index[i]:%d-%b %H:%M}   O {r['open']:.2f}   H {r['high']:.2f}   "
                      f"L {r['low']:.2f}   C {r['close']:.2f}")
    ax._hl.set_xdata([i, i])


def draw_futures(ax, df, signals, tf, symbol, data_tf):
    ax.clear()
    ax._cdata = None
    if df is None or df.empty or data_tf != tf:
        ax.text(0.5, 0.5, f"Loading {tf}-min chart ...", transform=ax.transAxes, ha="center", fontsize=14)
        ax.set_title(f"{symbol} | {tf}-min")
        return
    d = df.tail(CHART_CANDLES)
    x = np.arange(len(d))
    _draw_candles(ax, d)
    ax.plot(x, d["ema9"], color="#ff9800", lw=1.3, label="EMA9")
    ax.plot(x, d["bb_up"], color="#7e57c2", lw=0.9, label="BB")
    ax.plot(x, d["bb_lo"], color="#7e57c2", lw=0.9)
    ax.plot(x, d["bb_mid"], color="#7e57c2", lw=0.7, ls="--")
    ax.plot(x, d["vwap"], color="#1e88e5", lw=1.1, label="VWAP")

    hi = np.nanmax(np.r_[d["high"].values, d["bb_up"].values])
    lo = np.nanmin(np.r_[d["low"].values, d["bb_lo"].values])
    off = (hi - lo) * 0.05
    pos = {t: i for i, t in enumerate(d.index)}
    for t, side, _price in signals:
        i = pos.get(t)
        if i is None:
            continue
        r = d.iloc[i]
        if side == "BUY":       # green arrow pointing UP, under the candle
            ax.annotate("BUY", xy=(i, r["low"] - off * 0.3), xytext=(i, r["low"] - off * 2.4),
                        ha="center", va="top", color="green", fontweight="bold", fontsize=10,
                        arrowprops=dict(arrowstyle="-|>", color="green", lw=2.5, mutation_scale=22))
        else:                   # red arrow pointing DOWN, above the candle
            ax.annotate("SELL", xy=(i, r["high"] + off * 0.3), xytext=(i, r["high"] + off * 2.4),
                        ha="center", va="bottom", color="red", fontweight="bold", fontsize=10,
                        arrowprops=dict(arrowstyle="-|>", color="red", lw=2.5, mutation_scale=22))
    ax.set_ylim(lo - off * 4, hi + off * 4)
    last = d.iloc[-1]
    ax.set_title(f"{symbol} | {tf}-min | Close {last['close']:.1f} | last candle {d.index[-1]:%d-%b %H:%M}",
                 fontsize=11)
    ax.legend(loc="upper left", fontsize=8)
    _setup_hover(ax, d)


def draw_option(ax, df, symbol, tr, tf, ltp, data_tf):
    ax.clear()
    ax._cdata = None
    if symbol and data_tf != tf:
        ax.text(0.5, 0.5, f"Loading {tf}-min option chart ...", transform=ax.transAxes, ha="center", fontsize=12)
        ax.set_title(symbol)
        return
    if not symbol or df is None or df.empty:
        ax.text(0.5, 0.5, "Option chart will load when a BUY / SELL signal comes",
                transform=ax.transAxes, ha="center", fontsize=12)
        ax.set_title("Selected option (premium 70-100)")
        return
    d = df.tail(CHART_CANDLES)
    x = np.arange(len(d))
    _draw_candles(ax, d)
    ax.plot(x, d["ema9"], color="#ff9800", lw=1.2, label="EMA9")
    lo, hi = d["low"].min(), d["high"].max()
    if tr:
        for val, col, name in ((tr.entry, "#1e88e5", "ENTRY"), (tr.sl, "red", "SL"),
                               (tr.t1, "green", "T1"), (tr.t2, "darkgreen", "T2")):
            ax.axhline(val, color=col, ls="--", lw=1.1)
            ax.text(len(d) + 5.5, val, f"{name} {val:.1f}", color=col, va="center", ha="right", fontsize=8,
                    fontweight="bold", bbox=dict(fc="white", ec="none", alpha=0.7, pad=1))
            lo, hi = min(lo, val), max(hi, val)
    pad = (hi - lo) * 0.08
    ax.set_ylim(lo - pad, hi + pad)
    state = ""
    if tr:
        state = "  [ACTIVE]" if tr.active else "  [CLOSED]"
    live = f" | LTP {ltp:.2f}" if ltp else ""
    ax.set_title(f"{symbol} | {tf}-min{live}{state}", fontsize=11)
    ax.legend(loc="upper left", fontsize=8)
    _setup_hover(ax, d)


def build_gui(st):
    import matplotlib.pyplot as plt
    from matplotlib.animation import FuncAnimation
    from matplotlib.widgets import RadioButtons

    figF, axF = plt.subplots(figsize=(13, 7))
    figF.subplots_adjust(left=0.12, right=0.97, top=0.93, bottom=0.08)
    figO, axO = plt.subplots(figsize=(11, 6.5))
    figO.subplots_adjust(left=0.07, right=0.97, top=0.93, bottom=0.08)
    for fig, name in ((figF, "Nifty Futures - signals"), (figO, "Selected Option chart")):
        try:
            fig.canvas.manager.set_window_title(name)
        except Exception:
            pass

    rax = figF.add_axes([0.005, 0.80, 0.09, 0.12])
    rax.set_title("Timeframe", fontsize=9)
    radio = RadioButtons(rax, ("5 min", "15 min"), active=0 if st.tf == 5 else 1)

    def on_tf(label):
        new_tf = int(label.split()[0])
        if new_tf != st.tf:
            st.tf = new_tf                       # engine rebuilds everything for the new timeframe
            st.touch()                           # chart shows "Loading ..." immediately
            st.wake.set()                        # wake the engine now (no waiting for the poll)
    radio.on_clicked(on_tf)

    def on_move(ev):                             # mouse near a candle -> O/H/L/C on top
        ax = ev.inaxes
        d = getattr(ax, "_cdata", None)
        if ax not in (axF, axO) or d is None or ev.xdata is None:
            return
        i = int(round(ev.xdata))
        if 0 <= i < len(d):
            _show_candle(ax, i)
            ax.figure.canvas.draw_idle()
    figF.canvas.mpl_connect("motion_notify_event", on_move)
    figO.canvas.mpl_connect("motion_notify_event", on_move)

    seen = {"ver": -1}

    def refresh(_frame):
        if seen["ver"] == st.ver:
            return []
        with st.lock:
            seen["ver"] = st.ver
            fdf, sigs, tf, ftf = st.fut_df, list(st.signals), st.tf, st.fut_tf
            odf, osym, tr, ltp, otf = st.opt_df, st.opt_symbol, st.trade, st.live_ltp, st.opt_tf
        draw_futures(axF, fdf, sigs, tf, st.fut_symbol, ftf)
        draw_option(axO, odf, osym, tr, tf, ltp, otf)
        figO.canvas.draw_idle()
        return []

    figF._anim = FuncAnimation(figF, refresh, interval=CHART_REFRESH_MS, cache_frame_data=False)
    figF._radio = radio                          # keep references alive
    plt.show()


# =====================================================================
#                                MAIN
# =====================================================================
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", type=int, choices=[5, 15])
    ap.add_argument("--no-chart", action="store_true", help="console only, no chart windows")
    args = ap.parse_args()
    tf = args.tf or int(input("Timeframe (5 / 15) : ").strip())
    assert tf in (5, 15), "Timeframe must be 5 or 15"

    api = Samco(API_KEY, API_SECRET)
    fut = api.nifty_future()
    log(f"Futures: {fut['tradingSymbol']} (expiry {fut['expiryDate']}) | {tf}-min chart")

    st = State(tf, fut["tradingSymbol"])
    eng = Engine(api, st, fut)
    if args.no_chart:
        eng.run()
    else:
        threading.Thread(target=eng.run, daemon=True).start()
        build_gui(st)                            # matplotlib must run in the main thread


if __name__ == "__main__":
    main()
