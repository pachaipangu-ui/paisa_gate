"""
PAISAGATE  (Samco)  -  live screen in your browser
================================================================
Needs  : nifty_signal_bot_samco.py in the SAME folder (signal engine)
Install: pip install flask pandas numpy requests
Run    : python nifty_dashboard.py            (opens http://127.0.0.1:8000)
         python nifty_dashboard.py --tf 15
Shows  : Nifty futures candlestick chart + 9 EMA + Bollinger + VWAP,
         BUY/SELL arrows on chart, selected weekly option (strike, expiry,
         price), Entry / Target 1 / Target 2 / SL / Trailing SL, live P&L,
         OI + PCR + bias panel, event log, voice alerts ("Buy"/"Sell").
SIGNALS: MAIN  = Bollinger band direction + 9 EMA direction + market bias (+ OI)   -> BUY / SELL
         REV   = trend-reversal pattern at the Bollinger bands (+ OI)
         Targets come from the Bollinger bands; Target-1 = 80% of the band target and follows the band; SL moves to cost near Target-1 (exit if price falls back near cost), then trails.
         Option = weekly expiry, premium 70-100, highest open interest.
         Every signal / move / target / SL / reverse exit is written to the TRADE JOURNAL
         (screen report + nifty_trade_journal.csv + nifty_trade_events.csv, downloadable).
TREND  : TRENDLINE STRATEGY (separate from the multi-indicator signal)
         * Rising support line      = starts at the LOWEST low, connects the higher lows upward
         * Falling resistance line  = starts at the HIGHEST high, connects the lower highs downward
         * A new lower low / higher high automatically becomes the new starting point
         * Lines are re-drawn automatically on every new candle
         * No candle wick ever crosses a line (it only touches tops / bottoms)
         * A line TOUCH never gives a signal. A candle must first BREAK the line (the "breakout candle"):
             - broke resistance upward -> TL BUY  only when price later CROSSES ABOVE that candle's HIGH (immediately, live)
             - broke support downward  -> TL SELL only when price later goes BELOW that candle's LOW  (immediately, live)
           If price closes back inside the line (or TL_TRIGGER_CANDLES pass) before that, the setup is cancelled.
         * Own markers (TL BUY / TL SELL), own panel, own cooldown
"""
import argparse, calendar, csv, datetime as dt, io, json, os, sys, threading, time, webbrowser

import numpy as np
import pandas as pd
from flask import Flask, jsonify, request, Response

import nifty_signal_bot_samco as bot
import equity_tab                 # NEW: Equity breakout scanner tab (equity_tab.py in the SAME folder)
import backtest_tab               # NEW: Back Test replay button on the chart window (backtest_tab.py in the SAME folder)

ap = argparse.ArgumentParser()
ap.add_argument("--tf", type=int, default=5, choices=[5, 15])
ap.add_argument("--port", type=int, default=8000)
ap.add_argument("--pyvoice", action="store_true", help="also speak from Python (pyttsx3)")
ap.add_argument("--no-browser", action="store_true")
ap.add_argument("--autotrade", action="store_true", help="send the signals to Billa Money (billa_autotrader.py) - DRY RUN unless --live-orders")
ap.add_argument("--live-orders", action="store_true", help="with --autotrade: place REAL orders")
ap.add_argument("--bfut", default="", help="force the Bank Nifty futures contract, e.g. --bfut BANKNIFTY26NOVFUT")
ap.add_argument("--sfut", default="", help="force the Sensex futures contract, e.g. --sfut SENSEX26DECFUT")
ap.add_argument("--fut", default="", help="force a futures contract, e.g. --fut NIFTY26NOVFUT (default: current-month contract)")
args = ap.parse_args()
if args.fut:
    bot.FUT_SYMBOL = args.fut
if args.bfut:
    bot.INSTRUMENTS["BANKNIFTY"]["fut_override"] = args.bfut
if args.sfut:
    bot.INSTRUMENTS["SENSEX"]["fut_override"] = args.sfut
import logging
logging.getLogger("werkzeug").setLevel(logging.ERROR)   # hide the page-request lines

try:
    import billa_autotrader as billa
    if args.autotrade:
        billa.start(dry_run=not args.live_orders)
except Exception as _e:                                    # the signal engine must never depend on the auto-trader
    billa = None
    print("Billa auto-trader not started:", _e, flush=True)

# ======================= TRENDLINE SETTINGS =======================
TL_PIVOT    = 3      # a connecting point must have 3 candles after it (confirmed)
TL_LOOKBACK = 120    # candles scanned; the LOWEST low / HIGHEST high in this window is where lines start
TL_BUF_ATR  = 0.10   # breakout close must be this far (x ATR) beyond the line
TL_TRIGGER_CANDLES = 6   # after the breakout candle, wait at most this many candles for its high / low to be crossed
QUOTE_SECONDS = 2    # how often LIVE prices (futures + option premium) are refreshed - own thread
LIVE_CANDLE_SEC = 10 # how often the forming (running) candle is refreshed on the chart; 0 = off
STALE_SECONDS = 15   # price older than this is flagged STALE on the screen
TL_USE_RSI  = True   # True = TRENDLINE + RSI mix: a trendline breakout becomes BUY / SELL only when RSI agrees (False = old trendline-only)
RSI_PERIOD  = 14     # RSI length (Wilder)
RSI_MID     = 50     # BUY needs RSI >= this, SELL needs RSI <= this
TL_MIN_VOL = 1.0     # the BREAKOUT candle's volume must be >= this x its average (0 = off) - a break on weak volume is usually a fake-out
PAT_NEED_VOLUME = True   # Hammer / Shooting Star / Hanging Man: confirm candle needs the same high-volume test as MAIN / REV
PAT_NEED_OI     = True   # ... and Futures OI or PCR must agree (OI_MIN), and there must be room before the OI wall
RSI_NEED_DIRECTION = True   # BUY also needs RSI rising, SELL needs RSI falling (compared with the previous candle)
TL_USE_BIAS = True   # True = take TL BUY only when bias is not Bearish, TL SELL only when not Bullish
# ==================================================================

LOCK = threading.RLock()       # guards every STATE dict + the journal
G = dict(log=[], voice=[])     # event log + voice queue are shared by all tabs (so a Bank Nifty alert is heard on the Nifty tab too)
_TAG = threading.local()       # which instrument the current thread works for (log / voice prefix)


VOICE = {"MAIN": "", "TL": "Trendline RSI " if TL_USE_RSI else "Trendline ", "PAT": "Candle pattern "}


def new_state(tf):
    return dict(tf=tf, error=None, fut_symbol="", fut_ltp=None, session="", updated="", chart=[], chart_v=0, live=None, ltp_ts=0,
                meter=None, signals=[], signal=None, tl=None, tl_last=None, market={}, trade=None,
                opt_chart=[], opt_symbol="", opt_v=0, opt_err="")


class Inst:
    """Everything that belongs to ONE index (Nifty / Bank Nifty / Sensex): state, active trade, meter cache, locks."""
    def __init__(self, key, cfg):
        self.key, self.cfg = key, cfg
        self.S = new_state(args.tf)
        self.SH = dict(api=None, sym=None, trade=None, meta={}, rec=None, fut_oi=None)   # active trade (guard: TLOCK)
        self.CACHE = dict(meter=None)
        self.TLOCK = threading.RLock()


INST = {k: Inst(k, v) for k, v in bot.INSTRUMENTS.items()}
_API, _API_LK = [None], threading.Lock()


def get_api():
    """ONE Samco login shared by all tabs."""
    with _API_LK:
        if _API[0] is None:
            _API[0] = bot.Samco(bot.API_KEY, bot.API_SECRET)
        return _API[0]


_py_speak = bot.speak


def push_log(msg):
    if getattr(_TAG, "mute", False):
        return
    tag = getattr(_TAG, "v", "")
    with LOCK:
        G["log"].append(f"[{dt.datetime.now():%H:%M:%S}] {'[' + tag + '] ' if tag else ''}{msg}")
        G["log"] = G["log"][-120:]


def say(text):
    if getattr(_TAG, "mute", False):
        return
    tag = getattr(_TAG, "v", "")
    full = f"{INST[tag].cfg['label']} {text}" if tag in INST else text
    with LOCK:
        G["voice"].append(dict(id=len(G["voice"]) + 1, text=full, idx=tag))
    if args.pyvoice:
        _py_speak(full)


def _log(msg):
    if getattr(_TAG, "mute", False):
        return
    tag = getattr(_TAG, "v", "")
    print(f"[{dt.datetime.now():%H:%M:%S}] {'[' + tag + '] ' if tag else ''}{msg}", flush=True)
    push_log(msg)


bot.log, bot.speak = _log, say          # Trade class events now feed the dashboard


def f(v, nd=2):
    return None if v is None or pd.isna(v) else round(float(v), nd)


def build_chart(df):
    out = []
    for ts, r in df.tail(150).iterrows():
        out.append(dict(t=calendar.timegm(ts.timetuple()), o=f(r.open), h=f(r.high), l=f(r.low), c=f(r.close),
                        ema=f(r.ema9), bu=f(r.bb_up), bm=f(r.bb_mid), bl=f(r.bb_lo), vw=f(r.vwap)))
    return out


# ============================ TRADE JOURNAL ============================
HERE = os.path.dirname(os.path.abspath(__file__))
JFILE, EFILE = os.path.join(HERE, "nifty_trade_journal.csv"), os.path.join(HERE, "nifty_trade_events.csv")
JCOLS = ["id", "index", "date", "signal_time", "entered_at", "side", "setup", "strat", "why", "symbol", "type", "strike", "expiry", "lot",
         "fut_entry", "entry", "sl", "t1", "t2", "fut_t1", "fut_t2", "basis", "high", "high_time", "low", "fut_high", "fut_low", "fut_ltp",
         "ltp", "pnl_pct", "gross_rs", "brokerage", "pnl_rs", "max_gain_pct", "max_dd_pct", "invest_rs", "high_value_rs", "high_pl_rs", "high_pl_pct", "low_time", "near_time", "t1_time", "t1_price", "t2_time", "t2_price", "status", "exit_time", "exit_price",
         "exit_reason", "duration_min"]
ECOLS = ["trade_id", "date", "time", "event", "option_price", "fut_price", "detail"]
JNUM = {"id", "strike", "lot", "fut_entry", "entry", "sl", "t1", "t2", "fut_t1", "fut_t2", "high", "low", "fut_high", "fut_low", "fut_ltp",
        "ltp", "pnl_pct", "gross_rs", "brokerage", "pnl_rs", "max_gain_pct", "max_dd_pct", "exit_price", "duration_min", "t1_price", "t2_price", "invest_rs", "high_value_rs", "high_pl_rs", "high_pl_pct"}
JOURNAL, EVENTS = [], []


def _typed(row, num_cols):
    out = {}
    for k, v in row.items():
        if k in num_cols and v not in ("", None):
            try:
                v = float(v)
                v = int(v) if k in ("id", "lot") and v == int(v) else v
            except ValueError:
                pass
        out[k] = v
    return out


def j_load():
    """Reload the saved journal so the report survives a restart."""
    try:
        if os.path.exists(JFILE):
            with open(JFILE, newline="", encoding="utf-8-sig") as fh:
                for r in csv.DictReader(fh):
                    r = _typed(r, JNUM)
                    r["index"] = r.get("index") or "NIFTY"          # old rows (before the Bank Nifty tab) are Nifty
                    if r.get("status") == "RUNNING":
                        r["status"], r["exit_reason"] = "ABANDONED (app closed)", "APP CLOSED"
                    JOURNAL.append(r)
        if os.path.exists(EFILE):
            with open(EFILE, newline="", encoding="utf-8-sig") as fh:
                for r in csv.DictReader(fh):
                    EVENTS.append(_typed(r, {"trade_id", "option_price", "fut_price"}))
        mig = _brk_migrate()
        if mig:
            import shutil
            if os.path.exists(JFILE) and not os.path.exists(JFILE + ".prebrokerage.bak"):
                shutil.copy2(JFILE, JFILE + ".prebrokerage.bak")
            j_save()
            print(f"Journal: brokerage added to {mig} old trade(s) (backup: *.prebrokerage.bak)", flush=True)
        fixed = {r["id"] for r in JOURNAL if (_fix_near(r, EVENTS) | _fix_old(r))}
        if fixed:                                          # old trades re-calculated -> keep a backup of the old files, then save
            import shutil
            for f in (JFILE, EFILE):
                if os.path.exists(f) and not os.path.exists(f + ".bak"):
                    shutil.copy2(f, f + ".bak")
            by = {r["id"]: r for r in JOURNAL}
            for ev in EVENTS:
                r = by.get(ev.get("trade_id"))
                if r and r["id"] in fixed and ev.get("event") == "EXIT":
                    ev["detail"] = (f"{r['exit_reason']} at Rs{r['exit_price']} | P&L {r['pnl_pct']}% (Net Rs{r['pnl_rs']}/lot after brokerage Rs{r.get('brokerage', '')}) | "
                                    f"High Rs{r['high']} (+{r['max_gain_pct']}%) | Peak P&L {r['high_pl_pct']}% | Low Rs{r['low']} ({r['max_dd_pct']}%)")
                    ev["option_price"] = r["exit_price"]
            j_save()
            print(f"Journal: {len(fixed)} old trade(s) re-calculated with the Target profit rule (backup: *.csv.bak)", flush=True)
    except Exception as e:
        print("Journal load failed:", e, flush=True)


def j_save():
    try:
        for path, cols, rows in ((JFILE, JCOLS, JOURNAL), (EFILE, ECOLS, EVENTS)):
            with open(path, "w", newline="", encoding="utf-8-sig") as fh:
                w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
                w.writeheader()
                w.writerows(rows)
    except Exception as e:                       # e.g. the CSV is open in Excel
        print("Journal save failed:", e, flush=True)


def j_event(rec, kind, detail, opt_px, fut_px):
    EVENTS.append(dict(trade_id=rec["id"], date=f"{dt.date.today()}", time=f"{dt.datetime.now():%H:%M:%S}", event=kind,
                       option_price=opt_px, fut_price=fut_px, detail=detail))


def _lot(rec):
    try:
        return float(rec["lot"])
    except (TypeError, ValueError):
        return None


BROKERAGE_PER_QTY = {"BANKNIFTY": 2, "SENSEX": 2, "NIFTY": 1}      # Rs per unit of quantity (quantity = lot size): Nifty Rs1, Bank Nifty Rs2, Sensex Rs2 (set your own rate)


def _brk_rate(rec):
    """Brokerage rate per quantity from the option symbol (BANKNIFTY... checked before NIFTY...) or the index tab."""
    name = str(rec.get("symbol") or rec.get("index") or "").upper()
    for k, v in BROKERAGE_PER_QTY.items():
        if name.startswith(k):
            return v
    return 0


def _set_pnl(rec, px):
    """gross P&L = (exit/live price - entry) x lot ; brokerage = lot x rate ; pnl_rs (what the report totals) = gross - brokerage."""
    lot, e = _lot(rec), rec.get("entry")
    if not (lot and _isnum(e)):
        rec["gross_rs"] = rec["brokerage"] = rec["pnl_rs"] = ""
        return
    g, b = round((px - e) * lot), round(lot * _brk_rate(rec), 2)
    rec["gross_rs"], rec["brokerage"], rec["pnl_rs"] = g, b, round(g - b, 2)


def _brk_migrate():
    """Old rows (saved before the brokerage column): keep the old P&L as gross, add brokerage, make pnl_rs the NET."""
    n = 0
    for r in JOURNAL:
        if r.get("brokerage") not in (None, ""):
            continue
        lot, g = _lot(r), r.get("pnl_rs")
        if lot and _isnum(g):
            b = round(lot * _brk_rate(r), 2)
            r["gross_rs"], r["brokerage"], r["pnl_rs"] = g, b, round(g - b, 2)
            n += 1
    return n


def _booked(tr, live):
    """Price used for the P&L: Target 2 price if T2 was reached, else Target 1 price if T1 was reached
    (trailing-SL / cost exits after that are NOT used), else the live / exit price."""
    if tr.t2_hit:
        return tr.t2
    if getattr(tr, "t1_price", None):                  # "near target 1" price is recorded as Target 1
        return tr.t1_price
    if tr.t1_hit:
        return tr.t1
    return tr.exit_price if (not tr.active and tr.exit_price is not None) else live


def _peak(rec, high):
    """PEAK P&L %: investment = entry x lot, value at the HIGH = high x lot, so the % is the gain on the money put in for one lot."""
    lot, e = _lot(rec), rec.get("entry")
    if not e:
        return
    rec["high_pl_pct"] = round((high - e) / e * 100, 1)                      # % return at the HIGH (works even without lot)
    if lot:
        inv, val = e * lot, high * lot
        rec["invest_rs"], rec["high_value_rs"], rec["high_pl_rs"] = round(inv), round(val), round(val - inv)
    else:
        rec["invest_rs"] = rec["high_value_rs"] = rec["high_pl_rs"] = ""


def _isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _fix_near(r, evs):
    """One-time repair of OLD rows: 'Near T1' was reached but the row was saved as NEAR COST / SL AT COST.
    The near-target price (from the events file) becomes Target 1 and the P&L = that price."""
    if str(r.get("status", "")).startswith(("RUNNING", "ABANDONED")) or r.get("exit_reason") == "TARGET 2 HIT":
        return False
    if not r.get("near_time") or r.get("t1_time"):
        return False
    e = r.get("entry")
    px = next((x.get("option_price") for x in evs if x.get("trade_id") == r.get("id") and x.get("event") == "NEAR_T1" and _isnum(x.get("option_price"))), None)
    if not (px and _isnum(e) and e):
        return False
    lot = _lot(r)
    r.update(t1=px, t1_price=px, t1_time=r["near_time"], status="TARGET 1 HIT", exit_reason="TARGET 1 HIT", exit_price=px, ltp=px,
             pnl_pct=round((px - e) / e * 100, 1))
    _set_pnl(r, px)
    return True


def _fix_old(r):
    """One-time clean-up of OLD journal rows (saved before the Target-1-profit rule):
    Target reached -> remark = TARGET 1 / 2 HIT, exit price + P&L = that target's profit, Peak P&L % filled from the High."""
    changed = False
    if str(r.get("status", "")).startswith(("RUNNING", "ABANDONED")):
        return False
    e, t1, t2, hi = r.get("entry"), r.get("t1"), r.get("t2"), r.get("high")
    if not (_isnum(e) and e and _isnum(hi)):
        return False
    if r.get("high_pl_pct") in (None, ""):
        _peak(r, hi)
        changed = True
    r2 = r.get("exit_reason") == "TARGET 2 HIT" or (_isnum(t2) and hi >= t2)
    r1 = bool(r.get("t1_time")) or (_isnum(t1) and hi >= t1)
    if not (r1 or r2) or not _isnum(t1):
        return changed
    px, reason = (t2, "TARGET 2 HIT") if (r2 and _isnum(t2)) else (t1, "TARGET 1 HIT")
    lot = _lot(r)
    new = dict(status=reason, exit_reason=reason, exit_price=px, ltp=px, pnl_pct=round((px - e) / e * 100, 1))
    if not r.get("t1_time"):
        new["t1_time"], new["t1_price"] = r.get("high_time", ""), t1
    if r2 and not r.get("t2_time"):
        new["t2_time"], new["t2_price"] = r.get("exit_time", ""), t2
    if any(r.get(k) != v for k, v in new.items()):
        r.update(new)
        _set_pnl(r, px)
        changed = True
    return changed


TG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "telegram.json")   # written by the owner panel (auth_proxy)


def tg_notify(X, meta, tr):
    """Send the new BUY / SELL entry to every Telegram-linked person (list kept by the owner panel). Never blocks / never raises."""
    def _n(v):
        return f"Rs {float(v):.2f}" if v is not None else "-"
    kind = "CALL (CE)" if meta.get("type") == "CE" else "PUT (PE)"
    text = (f"📢 PAISAGATE - {meta['side']} SIGNAL\n{X.key}: {kind}\n{meta.get('symbol') or tr.symbol}\n\n"
            f"Entry: {_n(tr.entry)}\nStop-loss: {_n(tr.sl)}\nTarget 1: {_n(tr.t1)}\nTarget 2: {_n(tr.t2)}\n"
            f"Time: {dt.datetime.now():%H:%M:%S}\n\nTrading involves risk. Trade at your own discretion.")

    tg_broadcast(text)


def tg_broadcast(text):
    """Send `text` to every Telegram-linked person (background thread, never raises)."""
    def _send():
        import json as _j, requests as _r
        try:
            with open(TG_FILE, encoding="utf-8") as f:
                cfg = _j.load(f)
        except (OSError, ValueError):
            return
        if not cfg.get("enabled", True) or not cfg.get("token"):
            return
        for r in cfg.get("recipients", []):
            if r.get("chat_id"):
                try:
                    _r.post(f"https://api.telegram.org/bot{cfg['token']}/sendMessage", json=dict(chat_id=r["chat_id"], text=text), timeout=10)
                except _r.RequestException as e:
                    bot.log(f"Telegram alert to {r.get('name')} failed: {e}")
    threading.Thread(target=_send, daemon=True).start()


def tg_volatile(X, pts, when):
    """ONLY a 'highly volatile' note goes to Telegram (no Call / Put, no Buy / Sell). One message per index per candle."""
    k = (str(when), X.key)
    if X.CACHE.get("vol_sent") == k:
        return
    X.CACHE["vol_sent"] = k
    tg_broadcast(f"⚠ PAISAGATE - {X.cfg['title']}: HIGHLY VOLATILE")


def big_candle_now(X, closed=True, live=True):
    """(points, label) of a too-big candle: the last CLOSED candle and/or the running (live) candle. None = normal."""
    lim = X.cfg.get("big_candle")
    if not lim:
        return None
    with LOCK:
        cands = []
        if closed and X.S.get("chart"):
            cands.append(X.S["chart"][-1])
        if live and X.S.get("live"):
            cands.append(X.S["live"])
    for c in cands:
        pts = bot.candle_range(h=c.get("h"), l=c.get("l"))
        if pts >= lim:
            return pts, c.get("t")
    return None


_EXIT_HEAD = {"STOP LOSS HIT": "🔴 STOP-LOSS HIT - trade closed",
              "SL AT COST HIT": "🟠 STOP-LOSS HIT AT COST (no loss) - trade closed",
              "TRAILING SL HIT": "🟡 TRAILING STOP HIT (profit booked) - trade closed",
              "NEAR COST EXIT": "🟠 EXIT NEAR COST - trade closed",
              "TARGET 2 HIT": "🎯 TARGET 2 HIT - trade closed",
              "REVERSE SIGNAL": "🔄 OPPOSITE SIGNAL - trade closed",
              "TIME EXIT 3 PM": "⏰ TIME EXIT 3 PM - trade closed"}


def tg_trade_alert(rec, tr, ev):
    """Telegram alert for Target 1 / Target 2 / any exit (stop-loss included) of the running trade."""
    k = ev.get("kind")
    if k not in ("NEAR_T1", "T1", "T2", "EXIT"):
        return
    entry = rec.get("entry")
    if k == "NEAR_T1":
        head = "⚠ NEAR TARGET 1 - Target 1 reached"
        body = (f"Price: Rs {ev['price']} (recorded as Target 1)\nPlease COVER / book Target 1 now.\n"
                f"Stop-loss moved to cost: Rs {tr.sl}\nPlace TRAILING stop-loss: Rs {max(tr.sl, bot.tick_round(tr.high * (1 - bot.TRAIL_PCT / 100)))} ({bot.TRAIL_PCT}% below high, never below cost)")
    elif k == "T1":
        head = "🎯 TARGET 1 HIT"
        body = f"Price: Rs {ev['price']}\nStop-loss moved to cost: Rs {tr.sl}"
    elif k == "T2":
        head = "🎯 TARGET 2 HIT"
        body = f"Price: Rs {ev['price']}"
    else:
        raw = tr.exit_reason or rec.get("exit_reason") or "EXIT"
        head = _EXIT_HEAD.get(raw, f"Trade closed - {raw}")
        if rec.get("t1_price") not in (None, "") and raw != "TARGET 2 HIT":
            head = "🎯 TARGET 1 BOOKED (price came back after near target) - trade closed"
        body = f"Exit price: Rs {rec.get('exit_price')}\nResult: {rec.get('pnl_pct')}%"
    tg_broadcast(f"📢 PAISAGATE - {head}\n{rec.get('index', '')}: {rec.get('symbol', '')}\n\n"
                 f"Entry: Rs {entry}\n{body}\nTime: {dt.datetime.now():%H:%M:%S}")


def j_open(X, meta, tr, fut_px, sg):
    now = dt.datetime.now()
    with LOCK:
        rec = dict(id=max([r.get("id", 0) for r in JOURNAL if isinstance(r.get("id"), (int, float))] or [0]) + 1,
                   index=X.key, date=f"{now.date()}", signal_time=meta["time"], entered_at=f"{now:%H:%M:%S}", side=meta["side"],
                   setup=meta.get("setup", "TL"), strat=meta.get("strat", "MAIN"), why=meta.get("why", ""), symbol=tr.symbol,
                   type=meta["type"], strike=meta["strike"], expiry=str(meta["expiry"]), lot=meta.get("lot"),
                   fut_entry=round(fut_px, 2), entry=tr.entry, sl=tr.sl, t1=tr.t1, t2=tr.t2, fut_t1=sg.get("fut_t1"),
                   fut_t2=sg.get("fut_t2"), basis=f"{tr.basis}: {sg.get('basis', '')}", high=tr.entry, high_time=f"{now:%H:%M:%S}",
                   low=tr.entry, fut_high=round(fut_px, 2), fut_low=round(fut_px, 2), fut_ltp=round(fut_px, 2), ltp=tr.entry,
                   pnl_pct=0.0, gross_rs=0, brokerage=0, pnl_rs=0, max_gain_pct=0.0, max_dd_pct=0.0, low_time=f"{now:%H:%M:%S}", near_time="", t1_time="", t1_price="", t2_time="", t2_price="", status="RUNNING",
                   exit_time="", exit_price="", exit_reason="", duration_min="")
        _peak(rec, tr.entry)
        _set_pnl(rec, tr.entry)
        JOURNAL.append(rec)
        j_event(rec, "SIGNAL", f"{meta['side']} SIGNAL INITIATED ({rec['setup']}) at {rec['entered_at']} | Futures {rec['fut_entry']} | "
                f"{tr.symbol} entry Rs{tr.entry} | SL {tr.sl} | T1 {tr.t1} | T2 {tr.t2} | {rec['why']}", tr.entry, rec["fut_entry"])
        j_save()
    return rec


def j_sync(rec, tr, ltp, fut_px):
    """Called on every live tick: keeps the latest price, high / low, P&L and writes any milestone."""
    now = f"{dt.datetime.now():%H:%M:%S}"
    with LOCK:
        if tr.active or tr.exit_price is not None:
            if fut_px:
                rec["fut_ltp"] = round(fut_px, 2)
                rec["fut_high"], rec["fut_low"] = max(rec["fut_high"], round(fut_px, 2)), min(rec["fut_low"], round(fut_px, 2))
            if tr.high > rec["high"]:
                rec["high_time"] = now
            if tr.low < rec["low"]:
                rec["low_time"] = now                       # LOW is recorded together with HIGH (time + % drawdown)
            rec["high"], rec["low"], rec["sl"], rec["ltp"] = tr.high, tr.low, tr.sl, ltp
            e = rec["entry"]
            bpx = _booked(tr, ltp)                      # Target 2 / Target 1 profit once reached, else the live price
            rec["pnl_pct"] = round((bpx - e) / e * 100, 1)
            _set_pnl(rec, bpx)
            rec["max_gain_pct"], rec["max_dd_pct"] = round((tr.high - e) / e * 100, 1), round((tr.low - e) / e * 100, 1)
            _peak(rec, tr.high)
        evs, tr.events = tr.events, []
        for ev in evs:
            k, px = ev["kind"], ev["price"]
            if k == "NEAR_T1":
                rec["near_time"] = now
                old_t1 = rec.get("t1")
                rec["t1_time"], rec["t1_price"], rec["t1"] = now, px, px      # near target price REPLACES Target 1 in the journal
                j_event(rec, k, f"NEAR TARGET 1 at Rs{px} (planned T1 Rs{old_t1}) -> Target 1 modified to Rs{px} and recorded | SL moved to cost Rs{tr.sl}", px, fut_px)
            elif k == "T1_MOVE":
                if rec.get("t1_price") not in (None, ""):
                    continue                                    # Target 1 already recorded (near target) - keep it
                rec["t1"], rec["fut_t1"] = tr.t1, tr.fut_t1
                j_event(rec, k, ev["msg"].replace("↕ ", ""), px, fut_px)
            elif k == "T1":
                if not rec.get("t1_price"):                         # keep the near-target price if it was already recorded
                    rec["t1_time"], rec["t1_price"] = now, px
                j_event(rec, k, f"TARGET 1 HIT at Rs{px} (+{(px - rec['entry']) / rec['entry'] * 100:.1f}%) -> trailing SL ON, SL Rs{tr.sl}", px, fut_px)
            elif k == "T2":
                rec["t2_time"], rec["t2_price"] = now, px
                j_event(rec, k, f"TARGET 2 HIT at Rs{px} (+{(px - rec['entry']) / rec['entry'] * 100:.1f}%)", px, fut_px)
            elif k == "TRAIL":
                pass                                        # trailing-SL moves are NOT journaled (not needed)
            elif k == "EXIT":
                e = rec["entry"]
                reason = "TARGET 2 HIT" if tr.t2_hit else "TARGET 1 HIT" if (tr.t1_hit or tr.t1_price) else tr.exit_reason
                px = _booked(tr, px)                        # T1 reached -> P&L = Target 1 profit, remark = TARGET 1 HIT (never trailing SL / near cost)
                rec["status"], rec["exit_reason"], rec["exit_price"], rec["exit_time"] = reason, reason, px, now
                if reason == "TARGET 1 HIT":                 # exited in the Target-1 stage -> T1 column = the booked / exit price (not cost, not trailing SL)
                    rec["t1_price"] = px
                    rec["t1_time"] = rec.get("t1_time") or now
                elif reason == "TARGET 2 HIT":               # exited in the Target-2 stage -> T2 column = the exit price
                    rec["t2_price"] = px
                    rec["t2_time"] = rec.get("t2_time") or now
                rec["ltp"], rec["pnl_pct"] = px, round((px - e) / e * 100, 1)
                _set_pnl(rec, px)
                try:
                    t0 = dt.datetime.strptime(f"{rec['date']} {rec['entered_at']}", "%Y-%m-%d %H:%M:%S")
                    rec["duration_min"] = round((dt.datetime.now() - t0).total_seconds() / 60, 1)
                except Exception:
                    pass
                j_event(rec, "EXIT", f"{reason} at Rs{px} | P&L {rec['pnl_pct']}% (Net Rs{rec['pnl_rs']}/lot after brokerage Rs{rec['brokerage']}) | High Rs{tr.high} "
                        f"(+{rec['max_gain_pct']}%) | Peak P&L {rec['high_pl_pct']}% (Rs{rec['invest_rs']} -> Rs{rec['high_value_rs']}) | Low Rs{tr.low} at {rec['low_time']} ({rec['max_dd_pct']}%) | Futures {fut_px}", px, fut_px)
        if evs:
            j_save()
    for ev in evs:                                           # Telegram: Target 1 / Target 2 / Stop-loss & every other exit
        try:
            tg_trade_alert(rec, tr, ev)
        except Exception as e:
            bot.log(f"Telegram alert error: {e}")
        try:
            if billa:
                billa.on_exit(rec, tr, ev)                   # SELL (only if a position is open) in Billa Money
        except Exception as e:
            bot.log(f"Billa exit hook error: {e}")


j_load()


def _clamp(x, a=-1.0, b=1.0):
    return max(a, min(b, x))


def meter_inputs(df, pcr, oi_dir, oi_name, pat):
    c, p = df.iloc[-1], df.iloc[-2]
    ref = df.iloc[-4] if len(df) >= 4 else p
    atr = c["atr"] if not pd.isna(c["atr"]) else float((df["high"] - df["low"]).tail(14).mean())
    return dict(ema9=float(c["ema9"]), ema_up=bool(c["ema9"] > p["ema9"]), bb_mid=float(c["bb_mid"]),
                bb_up=float(c["bb_up"]), vwap=float(c["vwap"]), htf=int(c["bias_htf"]), oi_dir=oi_dir, oi_name=oi_name,
                pcr=float(pcr), pat=pat, ref=float(ref["close"]), atr=float(atr) or 1.0)


def market_meter(mi, price):
    """Market Meter: -100 (Strong Bearish) ... +100 (Strong Bullish).
    Blends 8 readings; price-based ones use the LIVE price so the needle moves with every tick."""
    parts = []

    def add(name, w, v, txt):
        parts.append(dict(n=name, w=w, v=round(_clamp(v), 2), t=txt))

    add("9 EMA", 1.0, (0.5 if price > mi["ema9"] else -0.5) + (0.5 if mi["ema_up"] else -0.5),
        f"{'above' if price > mi['ema9'] else 'below'} / {'rising' if mi['ema_up'] else 'falling'}")
    half = max(mi["bb_up"] - mi["bb_mid"], 1e-9)
    add("Bollinger", 1.0, (price - mi["bb_mid"]) / half, "above mid" if price > mi["bb_mid"] else "below mid")
    add("VWAP", 1.5, 1.0 if price > mi["vwap"] else -1.0, "above" if price > mi["vwap"] else "below")
    add("Higher TF trend", 1.5, float(mi["htf"]), {1: "up", -1: "down", 0: "flat"}[mi["htf"]])
    od = {"BUY": 1.0, "SELL": -1.0}.get(mi["oi_dir"], 0.0)
    add("Futures OI", 1.0, od, mi["oi_name"])
    add("PCR", 1.0, 0.0 if mi["pcr"] <= 0 else (mi["pcr"] - 1.0) / 0.3, f"{mi['pcr']:.2f}" if mi["pcr"] > 0 else "n/a")
    add("Momentum", 1.0, float(np.tanh((price - mi["ref"]) / (1.5 * mi["atr"]))), f"{price - mi['ref']:+.1f} pts / 3 candles")
    if mi.get("vol") is not None:                    # volume counts in the direction of the candle
        add("Volume", 1.0, mi["cdir"] * _clamp((mi["vol"] - 1.0) / 1.0), f"{mi['vol']:.1f}x avg")
    pv = {"BUY": 1.0, "SELL": -1.0}.get(mi["pat"], 0.0)
    add("Reversal candle", 0.5, pv, mi["pat"] or "none")
    score = round(sum(x["w"] * x["v"] for x in parts) / sum(x["w"] for x in parts) * 100)
    label = ("Strong Bullish" if score >= 60 else "Bullish" if score >= 20 else
             "Neutral" if score > -20 else "Bearish" if score > -60 else "Strong Bearish")
    for x in parts:
        x.pop("w")
    return dict(score=score, label=label, parts=parts)


def _chain(v, kind, m, k):
    """Connect the extremes like a trader does.
    SUPPORT   : start at the LOWEST low of the window, then jump to the later candle that gives the
                flattest rise (smallest slope) -> every other low stays ABOVE the line; repeat.
    RESISTANCE: start at the HIGHEST high, then jump to the later candle that gives the flattest fall
                (largest slope) -> every other high stays BELOW the line; repeat.
    A new lower low (or higher high) automatically becomes the new starting point.
    Vertices must be confirmed (at least k candles after them). Returns (chain indexes, start index)."""
    rev = v[::-1]
    i = (m - 1 - int(np.argmin(rev))) if kind == "sup" else (m - 1 - int(np.argmax(rev)))   # latest of equal extremes
    chain = [i]
    if i > m - 1 - k:
        return [], i                                # extreme is too fresh to connect from
    anchor = i
    while True:
        js = np.arange(i + 1, m)
        if len(js) == 0:
            break
        sl = (v[js] - v[i]) / (js - i)
        best = sl.min() if kind == "sup" else sl.max()
        j = int(js[sl == best][0])                  # nearest of equally-sloped points (keeps collinear touches)
        if j > m - 1 - k:
            break                                   # next point is not confirmed yet
        chain.append(j)
        i = j
    return (chain if len(chain) >= 2 else []), anchor


def _find_chain(v, kind, m, k):
    """Start from the complete low/high. If price has already run through every line from it
    (no unbroken line), restart from the next lowest low / highest high AFTER it, and so on."""
    start = 0
    while m - start >= k + 3:
        ch, anchor = _chain(v[start:], kind, m - start, k)
        if ch:
            return [q + start for q in ch]
        start += anchor + 1
    return []


def _rsi(close, n):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return (100 - 100 / (1 + up / dn.replace(0, float("nan")))).fillna(100.0).where(up.notna())


def rsi_confirm(df, side, live=None):
    """TRENDLINE + RSI mix.  BUY: RSI >= RSI_MID (and rising).  SELL: RSI <= RSI_MID (and falling).
    live = current futures price: RSI is then calculated with it as the running candle (compared with the last closed candle).
    Returns (ok, info) - info = dict(now, prev, why)."""
    vals = [float(x) for x in df["close"].values] + ([float(live)] if live is not None else [])
    r = _rsi(pd.Series(vals), RSI_PERIOD).dropna()
    if len(r) < 2:
        return False, dict(now=None, prev=None, why="RSI not ready yet")
    now, prev = float(r.iloc[-1]), float(r.iloc[-2])
    if side == "BUY":
        ok = now >= RSI_MID and (not RSI_NEED_DIRECTION or now > prev)
        need = f"needs RSI >= {RSI_MID}" + (" and rising" if RSI_NEED_DIRECTION else "")
    else:
        ok = now <= RSI_MID and (not RSI_NEED_DIRECTION or now < prev)
        need = f"needs RSI <= {RSI_MID}" + (" and falling" if RSI_NEED_DIRECTION else "")
    return ok, dict(now=round(now, 1), prev=round(prev, 1), why=f"RSI {now:.1f} (prev {prev:.1f}) - {need}")


def trendlines(df, pend=None, tf=5):
    """Auto trendlines from the candles BEFORE the last one.
    TWO-STEP ENTRY (a plain touch / even a break alone never gives a signal):
      1) the last candle BREAKS a line (closes beyond it)  -> it becomes the BREAKOUT CANDLE, a pending setup is stored
      2) a LATER candle / live price goes above that candle's HIGH (BUY) or below its LOW (SELL) -> signal
    The pending setup is cancelled if price closes back inside the line, or after TL_TRIGGER_CANDLES candles.
    `pend` = the pending setup of the previous call (kept by the caller). The live check happens in quote_loop."""
    out = dict(res=None, sup=None, sig=None, pend=pend)
    if len(df) < TL_PIVOT + 12:
        return out
    prior = df.iloc[:-1]
    w = prior.tail(TL_LOOKBACK)
    off, m = len(prior) - len(w), len(w)          # last (breakout-test) candle = global index off+m
    h, l = w["high"].values, w["low"].values
    atr = prior["atr"].iloc[-1]
    atr = float((h - l).mean()) if pd.isna(atr) else float(atr)
    buf = TL_BUF_ATR * atr
    for name, vals in (("res", h), ("sup", l)):
        ch = _find_chain(vals, name, m, TL_PIVOT)
        if not ch:
            continue
        iu, iv = ch[-2], ch[-1]
        slope = (vals[iv] - vals[iu]) / (iv - iu)  # last edge, extended to the right
        at = lambda x: vals[iv] + slope * (x - iv)
        out[name] = dict(chain=[(q + off, float(vals[q])) for q in ch],
                         now=float(at(m)), nxt=float(at(m + 1)), prev=float(at(m - 1)))
    c, p, ct = df.iloc[-1], df.iloc[-2], df.index[-1]
    r, s_ = out["res"], out["sup"]
    brk = None                                     # did THIS candle break a line? (first close beyond it)
    if r and c["close"] > r["now"] + buf and c["close"] > c["open"] and p["close"] <= r["prev"] + 1e-6:
        brk = dict(side="BUY", line="resistance", level=r["now"], touches=len(r["chain"]), trigger=float(c["high"]))
    elif s_ and c["close"] < s_["now"] - buf and c["close"] < c["open"] and p["close"] >= s_["prev"] - 1e-6:
        brk = dict(side="SELL", line="support", level=s_["now"], touches=len(s_["chain"]), trigger=float(c["low"]))
    new = pend
    if new and ct > new["b_time"]:                 # a pending setup from an EARLIER candle -> test the candle that just closed
        up = new["side"] == "BUY"
        crossed = c["high"] > new["trigger"] if up else c["low"] < new["trigger"]
        failed = c["close"] < new["level"] if up else c["close"] > new["level"]
        if new.get("fired"):
            new = None                             # already entered live
        elif crossed:
            out["sig"] = dict(side=new["side"], line=new["line"], level=new["level"], touches=new["touches"],
                              trigger=new["trigger"], breakout_time=new["b_time"])
            new = None
        elif failed or ct >= new["expires"]:
            bot.log(f"TL {new['side']} setup cancelled - " + ("price closed back inside the line" if failed else "trigger not crossed in time"))
            new = None
    if brk and not (new and new["b_time"] == ct):
        new = dict(brk, b_time=ct, expires=ct + pd.Timedelta(minutes=tf * (TL_TRIGGER_CANDLES + 1)), fired=False)
        bot.log(f"TL {brk['side']} setup: {brk['line']} broken at {ct:%H:%M} - waiting for price "
                f"{'above' if brk['side'] == 'BUY' else 'below'} the breakout candle {'high' if brk['side'] == 'BUY' else 'low'} {brk['trigger']:.1f}")
    out["pend"] = new
    if out["sig"]:
        out["sig"].update(spot=float(c["close"]), atr=atr, candle_time=ct)
    return out


def tl_view(df, tl, bias):
    view = dict(res=None, sup=None, pivots=[], status="Watching")
    last_t = calendar.timegm(df.index[-1].timetuple())
    for name, kind in (("res", "H"), ("sup", "L")):
        L = tl[name]
        if not L:
            continue
        pts = [dict(time=calendar.timegm(df.index[q].timetuple()), value=f(val)) for q, val in L["chain"]]
        pts.append(dict(time=last_t, value=f(L["now"])))          # last edge extended to the latest candle
        view[name] = dict(pts=pts, now=f(L["now"]), nxt=f(L["nxt"]), touches=len(L["chain"]))
        view["pivots"] += [dict(t=x["time"], k=kind) for x in pts[:-1]]
    pd_ = tl.get("pend")
    if tl["sig"]:
        sg = tl["sig"]
        view["status"] = ("BREAKOUT ▲ breakout-candle high crossed - BUY" if sg["side"] == "BUY" else "BREAKDOWN ▼ breakout-candle low broken - SELL")
    elif pd_ and not pd_.get("fired"):
        view["pend"] = dict(side=pd_["side"], trigger=round(pd_["trigger"], 1))
        view["status"] = (f"WAITING ▲ line broken - BUY above {pd_['trigger']:.1f}" if pd_["side"] == "BUY"
                          else f"WAITING ▼ line broken - SELL below {pd_['trigger']:.1f}")
    elif not (view["res"] or view["sup"]):
        view["status"] = "No valid trendline yet"
    if TL_USE_RSI:
        rr = _rsi(pd.Series([float(x) for x in df["close"].values]), RSI_PERIOD).dropna()
        if len(rr):
            view["status"] += f"  •  RSI {rr.iloc[-1]:.1f}"
    return view


def evaluate(api, df, tf, X):
    df = bot.add_indicators(df, tf)
    c = df.iloc[-1]
    chain = api.option_chain(X.cfg["underlying"])
    pcr, sup, res, sub = bot.option_chain_view(chain, c["close"], X.cfg["step"], X.cfg["strikes_range"])
    side, setup, why, rules = bot.decide(df, tf, pcr, (sup, res))
    pchain = bot.pick_chain(chain, c["close"], X.cfg["step"], X.cfg.get("pick_range", 4500))   # wide strike window for choosing the option
    X.CACHE["rules"] = rules                                      # used to move Target 1 with the bands
    oi_dir, oi_name = bot.futures_oi_view(df, tf)
    pat = bot.trend_reversal(df)
    cb, cs, bias, d = rules["BUY"]["conds"], rules["SELL"]["conds"], rules["bias"], rules["dirs"]
    ar = {1: "↑", -1: "↓", 0: "→"}
    market = dict(pcr=pcr, support=f(sup, 0), resistance=f(res, 0), oi=oi_name, bias=bias,
                  ema9=f(c["ema9"]), vwap=f(c["vwap"]), pattern=pat or "None",
                  buy_score=sum(cb.values()), sell_score=sum(cs.values()), buy=cb, sell=cs,
                  dirs=f"Upper {ar[d['up']]}  Mid {ar[d['mid']]}  Lower {ar[d['lo']]}", ema_dir=ar[d["ema"]],
                  vol=("n/a" if rules["vol_ratio"] is None else f"{rules['vol_ratio']:.1f}x avg" + (" 🔥 SURGE" if rules["vol_ratio"] >= bot.VOL_SURGE else "")),
                  candle=f"{df.index[-1]:%H:%M}")
    sig = None
    if side:
        sd = rules[side]
        sig = dict(side=side, setup=setup, why=why, score=sum(sd["conds"].values()), conds=sd["conds"], spot=float(c["close"]),
                   atr=float(c["atr"]), chain=pchain, candle_time=df.index[-1], oi=oi_name, pcr=pcr, **bot.band_targets(df, side, rules, setup=setup))
    tl = trendlines(df, X.CACHE.get("tl_pend"), tf)
    npd = tl.get("pend")
    if TL_MIN_VOL and npd and npd.get("b_time") == df.index[-1] and rules["vol_ratio"] is not None and rules["vol_ratio"] < TL_MIN_VOL:
        bot.log(f"TL {npd['side']} breakout ignored - breakout candle volume only {rules['vol_ratio']:.1f}x avg (needs {TL_MIN_VOL}x)")
        tl["pend"] = None
    with LOCK:
        X.CACHE["tl_pend"] = tl["pend"]                           # pending breakout candle (checked LIVE in quote_loop)
        X.CACHE["ctx"] = dict(df=df, rules=rules, pchain=pchain, atr=float(c["atr"]))
    if tl["sig"]:
        if TL_USE_BIAS and ((tl["sig"]["side"] == "BUY" and bias == "Bearish") or (tl["sig"]["side"] == "SELL" and bias == "Bullish")):
            bot.log(f"Trendline {tl['sig']['side']} ignored (bias {bias})")
            tl["sig"] = None
        else:
            tl["sig"]["chain"] = pchain
            tl["sig"].update(bot.band_targets(df, tl["sig"]["side"], rules))
    if tl["sig"] and TL_USE_RSI:                                   # TRENDLINE + RSI mix
        ok_, ri_ = rsi_confirm(df, tl["sig"]["side"])
        if ok_:
            tl["sig"]["rsi"] = ri_["now"]
            tl["sig"]["why_rsi"] = ri_["why"]
        else:
            bot.log(f"Trendline {tl['sig']['side']} ignored - RSI does not agree: {ri_['why']}")
            tl["sig"] = None
    cp = bot.candle_pattern(df)                                    # Hammer / Shooting Star / Hanging Man
    market["cpat"] = f"{cp[0]} ({cp[1]})" if cp else "None"
    patsig = None
    if cp:
        name, pside = cp
        pr_ = rules[pside]
        why_no = None
        if PAT_NEED_VOLUME and not pr_["conds"]["Volume"]:
            why_no = "volume too low"
        elif PAT_NEED_OI and not (pr_["conds"]["FutOI"] or pr_["conds"]["OptOI"]):
            why_no = "Futures OI / PCR do not agree"
        elif PAT_NEED_OI and not pr_["room"]:
            why_no = "too close to the OI support / resistance wall"
        if why_no:
            bot.log(f"{name} {pside} pattern ignored - {why_no}")
            cp = None
            market["cpat"] = "None"
    if cp:
        patsig = dict(side=pside, setup=name, why=f"{name.title()} candle pattern", pattern=name, spot=float(c["close"]),
                      atr=float(c["atr"]), chain=pchain, candle_time=df.index[-1], oi=oi_name, pcr=pcr,
                      **bot.band_targets(df, pside, rules))
    market["_mi"] = meter_inputs(df, pcr, oi_dir, oi_name, pat)
    market["_mi"].update(vol=rules["vol_ratio"], cdir=rules["cdir"])
    return df, market, sig, tl, patsig


def pick(sig, api, X):
    """Option choice using LIVE premiums (option-chain LTP can be stale) - see bot.pick_option."""
    return bot.pick_option(sig, api, X.cfg)


def trade_view(tr, meta):
    ltp = meta.get("ltp") or tr.entry
    if tr.active:
        status = "TARGET 1 HIT - TRAILING" if tr.t1_hit else ("NEAR TARGET 1 REACHED - RECORDED AS T1 (SL AT COST)" if tr.near_hit else "RUNNING")
    else:
        status = "TARGET 2 HIT" if tr.t2_hit else "TARGET 1 HIT" if (tr.t1_hit or tr.t1_price) else (tr.exit_reason or "CLOSED")
        ltp = tr.exit_price or ltp
    exp = meta["expiry"]
    return dict(symbol=tr.symbol, type=meta["type"], strike=meta["strike"], delta=meta["delta"], lot=meta["lot"], oi=meta.get("oi"),
                expiry=str(exp), expiry_day=exp.strftime("%A"), days_left=(exp - dt.date.today()).days,
                entry=tr.entry, t1=tr.t1, t2=tr.t2, sl=tr.sl, high=tr.high, ltp=ltp,
                pnl=round((ltp - tr.entry) / tr.entry * 100, 1),
                pnl_rs=(round((ltp - tr.entry) * float(meta["lot"]) - float(meta["lot"]) * _brk_rate(dict(symbol=tr.symbol)), 2) if str(meta.get("lot", "")).replace(".", "", 1).isdigit() else None),
                brokerage=(round(float(meta["lot"]) * _brk_rate(dict(symbol=tr.symbol)), 2) if str(meta.get("lot", "")).replace(".", "", 1).isdigit() else None),
                status=status, active=tr.active, fut_t1=meta.get("fut_t1"), fut_t2=meta.get("fut_t2"), basis=meta.get("basis", ""),
                setup=meta.get("setup", "TL"), why=meta.get("why", ""),
                side=meta["side"], time=meta["time"], t1_hit=tr.t1_hit, strat=meta.get("strat", "MAIN"))


def in_market():
    now = dt.datetime.now()
    return now.weekday() <= 4 and bot.MARKET_START <= now.time() <= bot.MARKET_END


def quote_loop(X):
    """FAST thread: live futures LTP + live option premium + trade levels + Market Meter, every QUOTE_SECONDS.
    (Before, this ran inside the slow candle loop, so prices froze for many seconds while candles / option
    chain were downloading.)"""
    _TAG.v = X.key
    while X.SH["api"] is None:
        time.sleep(0.5)
    api = X.SH["api"]
    time.sleep(3)                                                 # let the first candle / option-chain calls finish first
    while api:
        try:
            sym = X.SH["sym"]
            with X.TLOCK:
                tr = X.SH["trade"]
                syms = [sym] + ([tr.symbol] if tr and tr.active else [])
            q = api.quotes(syms)                              # network call OUTSIDE the locks
            ts = time.time()
            fl = q.get(sym, {}).get("ltp")
            if q.get(sym, {}).get("oi"):
                X.SH["fut_oi"] = q[sym]["oi"]                       # futures OI comes from the quote (no extra futureChain call)
            if fl:
                with LOCK:
                    X.S["fut_ltp"], X.S["ltp_ts"] = fl, ts
            pend = X.CACHE.get("tl_pend")                          # TRENDLINE: live cross of the breakout candle's high / low
            if fl and pend and not pend.get("fired") and not X.CACHE.get("tl_fire") and dt.datetime.now() < pend["expires"]:
                if (fl > pend["trigger"]) if pend["side"] == "BUY" else (fl < pend["trigger"]):
                    ok_, ri_ = True, None
                    bias_ = (X.CACHE.get("rules") or {}).get("bias")
                    if TL_USE_BIAS and ((pend["side"] == "BUY" and bias_ == "Bearish") or (pend["side"] == "SELL" and bias_ == "Bullish")):
                        ok_ = False                                # bias disagrees -> do not fire (checked again on the next tick)
                        if not pend.get("bias_noted"):
                            pend["bias_noted"] = True
                            bot.log(f"TL {pend['side']} trigger crossed but bias is {bias_} - waiting")
                    elif TL_USE_RSI:                                 # TRENDLINE + RSI mix (RSI with the live price)
                        ctx_ = X.CACHE.get("ctx")
                        ok_, ri_ = rsi_confirm(ctx_["df"], pend["side"], live=float(fl)) if ctx_ else (False, None)
                        if not ok_ and not pend.get("rsi_noted"):
                            pend["rsi_noted"] = True
                            bot.log(f"TL {pend['side']} trigger crossed but RSI does not agree yet - waiting: " + (ri_["why"] if ri_ else "no data"))
                    if ok_:
                        pend["fired"] = True
                        X.CACHE["tl_fire"] = dict(pend, price=float(fl), rsi=(ri_ or {}).get("now"), why_rsi=(ri_ or {}).get("why"))
            with X.TLOCK:
                tr, meta = X.SH["trade"], X.SH["meta"]
                if tr and tr.active and q.get(tr.symbol, {}).get("ltp"):
                    meta["ltp"], meta["ltp_ts"] = q[tr.symbol]["ltp"], ts
                    tr.update(meta["ltp"])                    # may close the trade (SL / T2)
                    if X.SH["rec"]:
                        j_sync(X.SH["rec"], tr, meta["ltp"], fl)     # high / low / P&L + milestones -> journal
                    view = trade_view(tr, meta)
                    view["ltp_ts"] = ts
                    with LOCK:
                        X.S["trade"] = view
            now_ = dt.datetime.now()
            if now_.weekday() <= 4 and now_.time() >= bot.SQUAREOFF_TIME:      # ---- 3:00 PM: COVER ALL POSITIONS ----
                with X.TLOCK:
                    tr, meta = X.SH["trade"], X.SH["meta"]
                    if tr and tr.active:
                        last = meta.get("ltp") or tr.entry
                        tr.force_close(last, "TIME EXIT 3 PM", voice="")
                        if X.SH["rec"]:
                            j_sync(X.SH["rec"], tr, last, fl)
                        with LOCK:
                            X.S["trade"] = dict(trade_view(tr, meta), ltp_ts=ts)
                if now_.time() < bot.MARKET_CLOSE and X.SH.get("sq_day") != now_.date():
                    X.SH["sq_day"] = now_.date()
                    bot.log("⏰ 3:00 PM - COVER ALL POSITIONS (open trade, if any, closed at the last price)")
                    bot.speak("Three P M. Cover all open positions")
            mi = X.CACHE["meter"]
            if mi and fl:
                m = market_meter(mi, fl)
                m["ts"] = ts
                with LOCK:
                    X.S["meter"] = m
        except Exception as e:
            push_log(f"Quote error: {e}")
        time.sleep(QUOTE_SECONDS)


def _option_candles(api, X):
    """Candles of the recommended option (same timeframe as the futures chart) for the small option chart."""
    tr, meta = X.SH["trade"], X.SH["meta"]
    if not tr or not in_market():
        return
    if not tr.active and X.SH.get("opt_final") == tr.symbol:
        return                                                    # closed trade: its chart was already fetched one last time
    tf = X.S["tf"]
    try:
        d = bot.to_timeframe(api.candles_1m(tr.symbol, 1), tf, closed_only=False)
        d = d.loc[d.index.date == dt.date.today()].tail(90)
        rows = [dict(t=calendar.timegm(ix.timetuple()), o=f(r.open), h=f(r.high), l=f(r.low), c=f(r.close)) for ix, r in d.iterrows()]
        px = (X.SH["meta"] or {}).get("ltp")
        if rows and px and tr.active:                             # running candle follows the live premium
            rows[-1].update(c=f(px), h=max(rows[-1]["h"], f(px)), l=min(rows[-1]["l"], f(px)))
        with LOCK:
            X.S["opt_chart"], X.S["opt_symbol"], X.S["opt_err"] = rows, tr.symbol, ""
            X.S["opt_v"] += 1
        if not tr.active:
            X.SH["opt_final"] = tr.symbol
    except Exception as e:
        with LOCK:
            first = X.S["opt_err"] == ""
            X.S["opt_symbol"], X.S["opt_err"] = tr.symbol, str(e)
        if first:
            push_log(f"Option chart: {e}")


def live_candle_loop(X):
    """Display only: builds the running (forming) candle so the chart moves with the price."""
    _TAG.v = X.key
    while X.SH["api"] is None:
        time.sleep(0.5)
    api = X.SH["api"]
    while api and LIVE_CANDLE_SEC:
        try:
            sym = X.SH["sym"]
            if in_market() and X.S["chart"]:
                tf = X.S["tf"]
                d = bot.to_timeframe(api.candles_1m(sym, 1), tf, closed_only=False)
                last_closed = X.S["chart"][-1]["t"]
                live = None
                if len(d):
                    r, t = d.iloc[-1], calendar.timegm(d.index[-1].timetuple())
                    if t > last_closed and X.S["tf"] == tf:
                        px = X.S["fut_ltp"] or r.close
                        live = dict(t=t, tf=tf, o=f(r.open), h=f(max(r.high, px)), l=f(min(r.low, px)), c=f(px))
                with LOCK:
                    X.S["live"] = live
            _option_candles(api, X)
        except Exception as e:
            push_log(f"Live candle: {e}")
        time.sleep(max(2, LIVE_CANDLE_SEC))


def bot_loop(X):
    """SLOW thread: candles, indicators, signals, option selection."""
    _TAG.v = X.key
    time.sleep(X.cfg.get("start_delay", 0))                       # stagger start-up so both tabs do not hit the API at the same instant
    while True:                                                    # login + futures lookup, retried until it works
        try:
            api = get_api()
            fut = api.nifty_future(underlying=X.cfg["underlying"])
            break
        except Exception as e:
            X.S["error"] = f"Login / setup failed: {e}"
            print("ERROR:", X.S["error"], flush=True)
            time.sleep(15)
    sym = fut["tradingSymbol"]
    bot.log(f"Futures found: {sym}")
    X.S["fut_symbol"] = f"{sym}  (exp {fut['expiryDate']})"
    X.SH["api"], X.SH["sym"] = api, sym                           # starts the quote / live-candle threads
    oi_hist, last_key, cur_tf, last_sig = {5: {}, 15: {}}, None, None, {}
    fut_day, candle_pending = dt.date.today(), None
    def try_enter(cands, tf, late):
        """Open a trade from the first usable signal (cooldown / reverse / option pick / journal / voice)."""
        for strat, sg in cands:
            prev = last_sig.get(strat)
            if prev and prev[1] == sg["side"] and sg["candle_time"] - prev[0] < dt.timedelta(minutes=tf * bot.COOLDOWN_CANDLES):
                continue                       # same-direction repeat inside the cooldown
            with X.TLOCK:
                cur, cmeta = X.SH["trade"], X.SH["meta"]
                running = cur is not None and cur.active
                if running and cmeta["side"] == sg["side"]:
                    continue                   # already in a trade in this direction
                if running:                    # OPPOSITE signal -> book the running trade first
                    cur.force_close(cmeta.get("ltp"), "REVERSE SIGNAL")
                    j_sync(X.SH["rec"], cur, cmeta.get("ltp") or cur.entry, X.S["fut_ltp"])
                    with LOCK:
                        X.S["trade"] = trade_view(cur, cmeta)
            if late:
                continue                       # after 2:45 PM an opposite signal may close a trade, never open one
            opt = pick(sg, api, X)                # live-verified premium, highest OI
            if not opt:
                bot.log(f"{strat} {sg['side']} signal but no option between Rs{X.cfg['min_premium']}-{X.cfg['max_premium']} (live price)")
                bot.speak(f"{VOICE.get(strat, '')}{'Buy' if sg['side'] == 'BUY' else 'Sell'} signal. No option in the premium range")
                continue
            last_sig[strat] = (sg["candle_time"], sg["side"])
            lot = api.quotes([opt["symbol"]]).get(opt["symbol"], {}).get("lot", "?")
            with X.TLOCK:
                trade = bot.Trade(opt, sg["spot"], sg.get("fut_t1"), sg.get("fut_t2"), t1_frac=sg.get("t1_frac"), fut_sl=sg.get("fut_sl"))
                meta = dict(opt, lot=lot, side=sg["side"], ltp=opt["ltp"], ltp_ts=time.time(),
                            time=f"{sg['candle_time']:%H:%M}", strat=strat, setup=sg.get("setup", "TL"),
                            why=sg.get("why") or f"Trendline breakout {sg.get('line', '')}",
                            fut_t1=sg.get("fut_t1"), fut_t2=sg.get("fut_t2"),
                            basis=f"{trade.basis}: {sg.get('basis', '')}")
                X.SH["trade"], X.SH["meta"] = trade, meta
                X.SH["rec"] = j_open(X, meta, trade, X.S["fut_ltp"] or sg["spot"], sg)
                with LOCK:
                    if strat == "TL" and X.S["tl_last"]:
                        X.S["tl_last"]["option"] = opt["symbol"]
                    X.S["trade"] = trade_view(trade, meta)
            bot.log(f"{strat if strat != 'MAIN' else ''} {sg['side']} -> {opt['symbol']} @ {opt['ltp']}  (OI {opt.get('oi', 0):,.0f})")
            bot.speak(f"{VOICE.get(strat, '')}{'Buy' if sg['side'] == 'BUY' else 'Sell'}. "
                      f"{'Call' if opt['type'] == 'CE' else 'Put'} option {opt['strike']:.0f}. Entry {opt['ltp']:.0f} rupees")
            try:
                tg_notify(X, meta, trade)                     # Telegram alert to the registered people
            except Exception as e:
                bot.log(f"Telegram alert error: {e}")
            try:
                if billa:
                    billa.on_entry(X.key, meta, trade)        # BUY order in Billa Money (queued, never blocks)
            except Exception as e:
                bot.log(f"Billa entry hook error: {e}")
            break

    while True:
        try:
            tf = X.S["tf"]
            if tf != cur_tf:
                cur_tf, last_key = tf, None
                bot.log(f"Timeframe set to {tf}-min")
            now = dt.datetime.now()
            in_mkt = in_market()
            X.S["session"] = "MARKET OPEN" if in_mkt else "MARKET CLOSED"

            if fut_day != now.date():                          # new day -> make sure we are on the CURRENT-month future
                fut_day = now.date()
                nf = api.nifty_future(force=True, underlying=X.cfg["underlying"])
                if nf["tradingSymbol"] != X.SH["sym"]:
                    X.SH["sym"] = sym = nf["tradingSymbol"]
                    X.S["fut_symbol"] = f"{sym}  (exp {nf['expiryDate']})"
                    last_key = None
                    bot.log(f"Futures contract changed -> {sym}")
            key = now.replace(minute=now.minute - now.minute % tf, second=0, microsecond=0)
            fire = X.CACHE.pop("tl_fire", None)                # TRENDLINE live trigger (set by quote_loop) -> enter NOW, no waiting for the candle close
            if fire and in_mkt:
                ctx = X.CACHE.get("ctx")
                big_ = big_candle_now(X)
                if ctx and big_:
                    bot.log(f"TL {fire['side']} trigger IGNORED - highly volatile candle ({big_[0]:.0f} pts, limit {X.cfg['big_candle']})")
                    tg_volatile(X, big_[0], big_[1])
                elif ctx and bot.entries_allowed(now, X.S["tf"]):
                    ct_ = pd.Timestamp(key)
                    up_ = fire["side"] == "BUY"
                    sg_ = dict(side=fire["side"], setup="TL", line=fire["line"], level=fire["level"], touches=fire["touches"], trigger=fire["trigger"],
                               why=f"Trendline {fire['line']} broken, then price crossed the breakout candle {'high' if up_ else 'low'} {fire['trigger']:.1f}" + (f" | {fire['why_rsi']}" if fire.get("why_rsi") else ""),
                               spot=float(fire["price"]), atr=ctx["atr"], chain=ctx["pchain"], candle_time=ct_)
                    sg_.update(bot.band_targets(ctx["df"], fire["side"], ctx["rules"]))
                    with LOCK:
                        X.S["signals"].append(dict(t=calendar.timegm(ct_.timetuple()), side=fire["side"], tf=X.S["tf"], strat="TL", rsi=fire.get("rsi")))
                        X.S["tl_last"] = dict(side=fire["side"], time=f"{dt.datetime.now():%H:%M:%S}", tf=X.S["tf"], line=fire["line"],
                                              level=round(fire["level"], 1), touches=fire["touches"], trigger=round(fire["trigger"], 1), option=None, rsi=fire.get("rsi"))
                    bot.log(f"TRENDLINE{'+RSI' if fire.get('rsi') is not None else ''} {fire['side']} (LIVE): price {fire['price']:.1f} crossed the breakout candle {'high' if up_ else 'low'} {fire['trigger']:.1f}" + (f" | {fire['why_rsi']}" if fire.get("why_rsi") else ""))
                    try_enter([("TL", sg_)], X.S["tf"], False)
                else:
                    bot.log(f"TL {fire['side']} trigger ignored - outside the signal window (first {bot.SIGNAL_START_TIME:%I:%M} candle close to {bot.NO_NEW_ENTRY_TIME:%I:%M %p})")
            if last_key is None or (in_mkt and key != last_key and now.second >= 8):
                df = bot.to_timeframe(api.candles_1m(sym, bot.LOOKBACK_DAYS), tf)
                expected = key - dt.timedelta(minutes=tf)     # start time of the candle that just closed
                if (in_mkt and last_key is not None and (df.empty or df.index[-1] < expected)
                        and (now - key).total_seconds() < 90):
                    bot.log(f"{tf}-min candle {expected:%H:%M} not published yet - retrying")
                    time.sleep(bot.POLL_SECONDS)
                    continue                                  # retry; do NOT skip the candle
                last_key = candle_pending = key
                if len(df) >= 25:
                    oi_hist[tf][df.index[-1]] = bot.num(X.SH.get("fut_oi")) or bot.num(api.nifty_future(underlying=X.cfg["underlying"]).get("openInterest"))
                    df["oi"] = pd.Series(oi_hist[tf]).reindex(df.index)
                    try:                                      # draw the chart FIRST - it must load even if the option chain fails
                        with LOCK:
                            X.S["chart"] = build_chart(bot.add_indicators(df.copy(), tf))
                            X.S["chart_v"] += 1
                    except Exception as e:
                        push_log(f"Chart build failed: {e}")
                    df, market, sig, tl, patsig = evaluate(api, df, tf, X)
                    X.CACHE["meter"] = market.pop("_mi")
                    with X.TLOCK:                              # BAND MOVED -> running trade's Target 1 follows it (80%), up or down
                        cur_, cm_ = X.SH["trade"], X.SH["meta"]
                        if in_mkt and cur_ is not None and cur_.active:
                            bt_ = bot.band_targets(df, cm_["side"], X.CACHE.get("rules"))
                            if cur_.retarget_t1(bt_["fut_t1"]):
                                cm_["fut_t1"] = cur_.fut_t1
                                if X.SH["rec"]:
                                    j_sync(X.SH["rec"], cur_, cm_.get("ltp") or cur_.entry, X.S["fut_ltp"])
                                with LOCK:
                                    X.S["trade"] = trade_view(cur_, cm_)
                    tlsig = tl["sig"]
                    early = in_mkt and bot.too_early(now, tf)                  # before 9:30 AM: NO signal at all
                    late = in_mkt and not early and not bot.entries_allowed(now, tf)   # after 2:45 PM: no NEW positions
                    if early:
                        for sg_ in [x for x in (sig, tlsig, patsig) if x]:
                            bot.log(f"{sg_['side']} signal IGNORED - first {bot.SIGNAL_START_TIME:%I:%M} {tf}-min candle not closed yet")
                        sig = tlsig = patsig = None
                    elif late:
                        for sg_ in [x for x in (sig, tlsig, patsig) if x]:
                            bot.log(f"{sg_['side']} signal IGNORED - after {bot.NO_NEW_ENTRY_TIME:%I:%M %p}, no new positions")
                        tlsig = patsig = None
                    lim_ = X.cfg.get("big_candle")
                    if in_mkt and lim_ and not early and len(df):
                        pts_ = bot.candle_range(h=df["high"].iloc[-1], l=df["low"].iloc[-1])
                        if pts_ >= lim_:                       # HIGHLY VOLATILE candle: no new signal, no reverse signal, nothing but the volatile note
                            had_ = [x for x in (sig, tlsig, patsig) if x]
                            for sg_ in had_:
                                bot.log(f"{sg_['side']} signal IGNORED - highly volatile candle ({pts_:.0f} pts, limit {lim_})")
                            if had_:
                                tg_volatile(X, pts_, df.index[-1])
                            sig = tlsig = patsig = None
                    with LOCK:
                        X.S["chart"], X.S["market"] = build_chart(df), market
                        X.S["tl"] = tl_view(df, tl, market["bias"])
                        X.S["chart_v"] += 1
                        if tlsig:
                            tt = calendar.timegm(tlsig["candle_time"].timetuple())
                            if not any(x["t"] == tt and x["tf"] == tf and x.get("strat") == "TL" for x in X.S["signals"]):
                                X.S["signals"].append(dict(t=tt, side=tlsig["side"], tf=tf, strat="TL", rsi=tlsig.get("rsi")))
                                X.S["tl_last"] = dict(side=tlsig["side"], time=f"{tlsig['candle_time']:%H:%M}", tf=tf,
                                                        line=tlsig["line"], level=round(tlsig["level"], 1),
                                                        touches=tlsig["touches"], trigger=round(tlsig["trigger"], 1), option=None, rsi=tlsig.get("rsi"))
                                bot.log(f"TRENDLINE{'+RSI' if tlsig.get('rsi') is not None else ''} {tlsig['side']}: {tlsig['line']} {tlsig['level']:.1f} was broken, now breakout candle "
                                        f"{'high' if tlsig['side'] == 'BUY' else 'low'} {tlsig['trigger']:.1f} crossed ({tlsig['touches']} touches)")
                    cands = [("MAIN", sig)] if sig else []
                    if tlsig:
                        cands.append(("TL", tlsig))
                    if patsig:                                 # Hammer / Shooting Star / Hanging Man
                        tt = calendar.timegm(patsig["candle_time"].timetuple())
                        with LOCK:
                            if not any(x["t"] == tt and x["tf"] == tf and x.get("strat") == "PAT" for x in X.S["signals"]):
                                X.S["signals"].append(dict(t=tt, side=patsig["side"], tf=tf, strat="PAT", name=patsig["pattern"]))
                        bot.log(f"{patsig['pattern']} candle pattern -> {patsig['side']}")
                        cands.append(("PAT", patsig))
                    for strat, sg in cands:                    # arrow + voice for EVERY signal
                        if strat == "MAIN" and in_mkt and not late:
                            tt = calendar.timegm(sg["candle_time"].timetuple())
                            with LOCK:
                                if not any(x["t"] == tt and x["tf"] == tf and x.get("strat") == "MAIN" for x in X.S["signals"]):
                                    X.S["signals"].append(dict(t=tt, side=sg["side"], tf=tf, strat="MAIN"))
                                    X.S["signal"] = dict(side=sg["side"], time=f"{sg['candle_time']:%H:%M}", score=sg["score"], conds=sg["conds"],
                                                           spot=round(sg["spot"], 1), tf=tf, setup=sg["setup"], why=sg["why"])
                            bot.log(f"{sg['side']} SIGNAL ({sg['setup']}): {sg['why']}")
                    if in_mkt:
                        try_enter(cands, tf, late)
                else:
                    bot.log(f"Only {len(df)} candles of {tf}-min yet - waiting for more data")
            candle_pending = None
            X.S["updated"] = f"{dt.datetime.now():%H:%M:%S}"
            X.S["error"] = None
        except Exception as e:
            X.S["error"] = str(e)
            if candle_pending:                                # candle processing failed -> try the same candle again
                last_key, candle_pending = None, None
            push_log(f"Error: {e}")
            print("ERROR:", e, flush=True)
        time.sleep(bot.POLL_SECONDS)


app = Flask(__name__)


@app.after_request
def _add_cors_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    return resp


@app.route("/")
def index():
    page = PAGE.replace("/*CX_CSS*/", equity_tab.CSS + backtest_tab.CSS).replace("<!--CX_HTML-->", equity_tab.HTML).replace("/*CX_JS*/", equity_tab.JS + backtest_tab.JS).replace("<!--BT_BTN-->", backtest_tab.BTN).replace("<!--BT_HTML-->", backtest_tab.HTML).replace("/*IDX_KEYS*/", json.dumps(list(INST)))
    return Response(page, mimetype="text/html")


# ======================= CLIENT VERSION  (served at /client) =======================
# Owner version = "/" (unchanged).  Client version = "/client" : same page with the owner-only parts removed.
# auth_proxy.py decides per user ID which one is shown and blocks a client from the owner URLs.
_CLIENT_CUTS = [
    (r'''<b style="color:var(--c-ema)">— 9 EMA</b><b style="color:var(--c-bb)">— Bollinger</b><b style="color:var(--c-vw)">— VWAP</b>''', r''''''),
    (r'''<b style="color:var(--c-rs)">┄ Resistance TL</b><b style="color:var(--c-sp)">┄ Support TL</b><b style="color:var(--tlb)">TL BUY</b><b style="color:var(--tls)">TL SELL</b>''', r''''''),
    (r'''<div class="card"><h3>Market Snapshot</h3>''', r'''<div class="card" style="display:none"><h3>Market Snapshot</h3>'''),
    (r'''<div class="card"><h3>Signal</h3>''', r'''<div class="card" style="display:none"><h3>Signal</h3>'''),
    (r'''<div class="card"><h3>Trendline Strategy</h3>''', r'''<div class="card" style="display:none"><h3>Trendline Strategy</h3>'''),
    (r'''<div class="card"><h3>Event Log</h3>''', r'''<div class="card" style="display:none"><h3>Event Log</h3>'''),
    (r'''<div class="rep" id="rep">''', r'''<div class="rep" id="rep" style="display:none">'''),
    (r'''<div id="mparts" style="margin-top:8px">''', r'''<div id="mparts" style="display:none">'''),
    (r'''<select id="tf">''', r'''<select id="tf" style="display:none">'''),
    (r'''class="dl" id="dl1"''', r'''class="dl" id="dl1" style="display:none"'''),
    (r'''class="dl" id="dl2"''', r'''class="dl" id="dl2" style="display:none"'''),
    (r'''<span class="tag">${howOf(t)}</span>''', r''''''),
    (r'''${t.time} • ${howOf(t)} • ''', r'''${t.time} • '''),
    (r'''${cur.date} • ${how} • ''', r'''${cur.date} • '''),
    (r'''<div class="it c5"><small>OPEN INTEREST</small><b>${t.oi!=null?Number(t.oi).toLocaleString('en-IN'):'--'}</b></div>''', r''''''),
    (r'''<div style="font-size:11px;color:var(--mut);margin-top:7px;text-align:center">Targets from: ${t.basis||'—'}</div>''', r''''''),
]
CLIENT_CSS = r"""
/* ---- client version ---- */
.side{display:none}main{grid-template-columns:minmax(0,1fr)!important}
.jt th:nth-child(5),.jt td:nth-child(5){display:none}
@media(min-width:1151px){.top{grid-template-columns:minmax(0,1.7fr) minmax(0,.9fr)}}
"""


def _client_page():
    # client version: NO equity tab (its CSS / HTML / JS are not included at all)
    page = PAGE.replace("/*CX_CSS*/", "").replace("<!--CX_HTML-->", "").replace("/*CX_JS*/", "function renderTabs(s){renderTabs0(s)}").replace("<!--BT_BTN-->", "").replace("<!--BT_HTML-->", "").replace("/*IDX_KEYS*/", json.dumps(list(INST)))
    for old, new in _CLIENT_CUTS:
        if old not in page:
            print("WARNING client page: text not found ->", old[:60])
        page = page.replace(old, new)
    page = page.replace("/api/state?idx=", "/api/cstate?idx=")          # client page reads the filtered data only
    page = page.replace("</style></head>", CLIENT_CSS + "</style></head>", 1)
    return page


EXTRA_TABS = [dict(id="EQUITY", title="Equity")]           # NEW TAB later? add it here -> it appears as a checkbox in the owner panel


@app.route("/api/tabs")
def api_tabs():
    tabs = [dict(id=k, title=x.cfg["title"], kind="index") for k, x in INST.items()]
    tabs += [dict(t, kind="extra") for t in EXTRA_TABS]
    return jsonify(tabs=tabs)


@app.route("/pg-sw.js")
def pg_sw():
    js = ("self.addEventListener('install',e=>self.skipWaiting());self.addEventListener('fetch',e=>{});self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));"
          "self.addEventListener('notificationclick',e=>{e.notification.close();e.waitUntil(self.clients.matchAll({type:'window',includeUncontrolled:true})"
          ".then(l=>{for(const c of l){if('focus' in c)return c.focus()}if(self.clients.openWindow)return self.clients.openWindow('/')}))});")
    return Response(js, mimetype="application/javascript", headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


@app.route("/client")
def client_index():
    return Response(_client_page(), mimetype="text/html")


def day_banner():
    n = dt.datetime.now()
    if n.weekday() > 4 or n.time() < bot.NO_NEW_ENTRY_TIME or n.time() >= bot.MARKET_CLOSE:
        return None
    if n.time() >= bot.SQUAREOFF_TIME:
        return dict(level="red", text=f"⏰ {bot.SQUAREOFF_TIME:%I:%M %p} – COVER ALL POSITIONS. Any open trade has been closed at the last price. No new entries.")
    return dict(level="amber", text=f"⛔ After {bot.NO_NEW_ENTRY_TIME:%I:%M %p} – NO NEW POSITIONS. Cover open positions by {bot.SQUAREOFF_TIME:%I:%M %p}.")


def _X():
    return INST.get(str(request.args.get("idx", "NIFTY")).upper()) or INST["NIFTY"]


@app.route("/api/state")
def state():
    X = _X()
    with LOCK:
        jr = [r for r in JOURNAL if (r.get("index") or "NIFTY") == X.key]
        ids = {r.get("id") for r in jr}
        ev = [e for e in EVENTS if e.get("trade_id") in ids]
        tabs = {}
        for k, x in INST.items():
            t = x.S["trade"]
            tabs[k] = dict(title=x.cfg["title"], ltp=x.S["fut_ltp"], session=x.S["session"], error=bool(x.S["error"]),
                           trade=(dict(side=t["side"], pnl=t["pnl"], status=t["status"]) if t and t["active"] else None))
        jtot = [dict(index=(r.get("index") or "NIFTY"), date=r.get("date"), status=r.get("status"), pnl_rs=r.get("pnl_rs"))
                for r in JOURNAL]
        return jsonify(dict(X.S, journal=jr, jtot=jtot, events=ev, log=G["log"], voice=G["voice"], tabs=tabs, idx=X.key, title=X.cfg["title"],
                            now=time.time(), stale=STALE_SECONDS, today=f"{dt.date.today()}", banner=day_banner()))


_CS_CACHE = {}                                   # idx -> (time, bytes): ONE build per second, shared by ALL users


@app.route("/api/cstate")
def client_state():
    k = str(request.args.get("idx", "NIFTY")).upper()
    c = _CS_CACHE.get(k)
    if c and time.time() - c[0] < 1.0:
        return Response(c[1], mimetype="application/json")
    resp = _client_state_build()
    _CS_CACHE[k] = (time.time(), resp.get_data())
    return resp


def _client_state_build():
    """Same data as /api/state but WITHOUT the owner-only fields (strategy, logs, events, market snapshot, OI, target basis)."""
    import json as _json
    d = _json.loads(state().get_data())
    d["log"] = []
    d["events"] = []
    d["market"] = {}
    d["tl_last"] = None
    sg = d.get("signal")
    if sg:
        d["signal"] = dict(side=sg.get("side"), time=sg.get("time"), tf=sg.get("tf"), spot=sg.get("spot"), conds={}, why="", setup="")
    tl = d.get("tl")
    if tl:
        d["tl"] = dict(res=tl.get("res"), sup=tl.get("sup"), pivots=tl.get("pivots", []), pend=None, status="")
    tr = d.get("trade")
    if tr:
        for k in ("basis", "oi", "setup", "why", "strat"):
            tr[k] = "" if k != "oi" else None
    d["journal"] = [dict(r, setup="", strat="", why="", basis="") for r in d.get("journal", [])]
    for c in d.get("chart", []):                       # candles only - no EMA / Bollinger / VWAP
        for k in ("ema", "bu", "bm", "bl", "vw"):
            c.pop(k, None)
    d["tl"] = dict(res=None, sup=None, pivots=[], pend=None, status="")          # no trendlines on the chart
    d["signals"] = [dict(x, strat="MAIN", name="", setup="", why="") for x in d.get("signals", [])]   # plain BUY / SELL arrows
    return jsonify(d)


def _csv(rows, cols, name):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={name}"})


def _in_range(r):
    """?from=YYYY-MM-DD&to=YYYY-MM-DD (either optional) - the same range the Trade Journal radio buttons show."""
    fr, to = str(request.args.get("from", "")), str(request.args.get("to", ""))
    d_ = str(r.get("date", ""))
    return (not fr or d_ >= fr) and (not to or d_ <= to)


@app.route("/api/journal.csv")
def journal_csv():
    idx = str(request.args.get("idx", "")).upper()
    with LOCK:
        rows = [r for r in JOURNAL if (not idx or (r.get("index") or "NIFTY") == idx) and _in_range(r)]
        return _csv(rows, JCOLS, f"{idx.lower() or 'all'}_trades_{dt.date.today()}.csv")


@app.route("/api/events.csv")
def events_csv():
    idx = str(request.args.get("idx", "")).upper()
    with LOCK:
        ids = {r.get("id") for r in JOURNAL if (not idx or (r.get("index") or "NIFTY") == idx) and _in_range(r)}
        rows = [e for e in EVENTS if e.get("trade_id") in ids]
        return _csv(rows, ECOLS, f"{idx.lower() or 'all'}_events_{dt.date.today()}.csv")


@app.route("/api/tf", methods=["POST"])
def set_tf():
    tf = int(request.args.get("tf", 5))
    if tf in (5, 15):
        _X().S["tf"] = tf
    return jsonify(ok=True)


def _admin_ok(req):
    pwd = os.environ.get("ADMIN_PASSWORD", "Paisa637408")
    got = req.headers.get("X-Admin-Password") or (req.get_json(silent=True) or {}).get("password") or ""
    return got == pwd


@app.route("/api/admin/keys", methods=["GET", "POST"])
def api_admin_keys():
    if not _admin_ok(request):
        return jsonify(ok=False, error="Invalid admin password"), 401
    kf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "samco_keys.json")
    if request.method == "GET":
        cur = {}
        try:
            with open(kf, encoding="utf-8") as f:
                cur = json.load(f)
        except Exception:
            pass
        ak = cur.get("api_key", "")
        as_ = cur.get("api_secret", "")
        return jsonify(ok=True, has_keys=bool(ak and as_), api_key_hint=("..." + ak[-4:]) if len(ak) >= 4 else "")
    d = request.get_json(silent=True) or {}
    ak = (d.get("api_key") or "").strip()
    as_ = (d.get("api_secret") or "").strip()
    if not ak or not as_:
        return jsonify(ok=False, error="Both api_key and api_secret are required"), 400
    with open(kf, "w", encoding="utf-8") as f:
        json.dump({"api_key": ak, "api_secret": as_}, f)
    bot.API_KEY = ak
    bot.API_SECRET = as_
    with _API_LK:
        _API[0] = None
    for X_ in INST.values():
        X_.S["err"] = ""
    try:
        get_api()
    except Exception as e:
        return jsonify(ok=False, error=f"Keys saved, but Samco login failed: {e}"), 400
    return jsonify(ok=True, message="Samco API keys saved & connected")


PAGE = r"""<!doctype html><html data-theme="dark"><head><meta charset="utf-8"><title>PAISAGATE</title>
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><link rel="manifest" href="/manifest.webmanifest"><meta name="theme-color" content="#0b0f14"><meta name="mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"><meta name="apple-mobile-web-app-title" content="PAISAGATE"><link rel="apple-touch-icon" href="/pg-icon-192.png"><link rel="icon" type="image/png" href="/pg-icon-192.png">
<script src="https://unpkg.com/lightweight-charts@4.1.3/dist/lightweight-charts.standalone.production.js"></script>
<script>if(!window.LightweightCharts)document.write('<script src="https://cdn.jsdelivr.net/npm/lightweight-charts@4.1.3/dist/lightweight-charts.standalone.production.js"><\/script>')</script>
<script>if(!window.LightweightCharts)document.write('<script src="https://cdnjs.cloudflare.com/ajax/libs/lightweight-charts/4.1.3/lightweight-charts.standalone.production.js"><\/script>')</script>
<style>
/* ---------- 3 colour themes: dark / light / blue ---------- */
:root,[data-theme=dark]{--bg:#0b0f14;--card:#121821;--line:#1f2933;--tx:#d7dee6;--mut:#7d8b99;--g:#26a69a;--r:#ef5350;--y:#f5c542;
 --pill:#243040;--ctl:#1b2430;--ctlb:#2b394a;--gbg:#12372f;--rbg:#3a1d1d;--wbg:#222c38;--chip:#1b2430;--trk:#222c38;--grid:#1a222c;--ax:#aab6c3;
 --c-ema:#f5c542;--c-bb:#5b9bf5;--c-vw:#b784f7;--c-rs:#ff7043;--c-sp:#66bb6a;--tlb:#00e5ff;--tls:#ff9800;--errtx:#ffb4b4}
[data-theme=light]{--bg:#eceff4;--card:#ffffff;--line:#d8dfe8;--tx:#1b2633;--mut:#617085;--g:#0f9d7a;--r:#d93636;--y:#b7791f;
 --pill:#e3e8ef;--ctl:#f2f4f8;--ctlb:#c6cfdb;--gbg:#d6f2e9;--rbg:#fbdcdc;--wbg:#e9edf3;--chip:#edf1f6;--trk:#e3e8ef;--grid:#eef1f5;--ax:#52627a;
 --c-ema:#d97706;--c-bb:#2563eb;--c-vw:#7c3aed;--c-rs:#ea580c;--c-sp:#16a34a;--tlb:#0891b2;--tls:#ea580c;--errtx:#8a1c1c}
[data-theme=blue]{--bg:#06142b;--card:#0b2447;--line:#17407a;--tx:#dbeafe;--mut:#8fb0dc;--g:#2dd4bf;--r:#fb7185;--y:#fbbf24;
 --pill:#143a6e;--ctl:#113160;--ctlb:#1f4f94;--gbg:#0d4a52;--rbg:#561f3a;--wbg:#10305c;--chip:#10305c;--trk:#123662;--grid:#123662;--ax:#9bb8e0;
 --c-ema:#fbbf24;--c-bb:#60a5fa;--c-vw:#c4a3ff;--c-rs:#fb923c;--c-sp:#4ade80;--tlb:#22d3ee;--tls:#fb923c;--errtx:#ffd0d8}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:14px/1.4 system-ui,Segoe UI,Roboto,sans-serif;transition:background .25s,color .25s}
header{display:flex;gap:12px;align-items:center;flex-wrap:wrap;padding:10px 16px;border-bottom:1px solid var(--line);background:var(--card)}
h1{font-size:16px;margin:0;margin-right:auto}.pill{padding:3px 10px;border-radius:99px;font-size:12px;font-weight:600;background:var(--pill)}
.open{background:var(--gbg);color:var(--g)}.closed{background:var(--rbg);color:var(--r)}
select,button{background:var(--ctl);color:var(--tx);border:1px solid var(--ctlb);border-radius:6px;padding:5px 10px;font-size:13px;cursor:pointer}
.seg{display:inline-flex;border:1px solid var(--ctlb);border-radius:8px;overflow:hidden}.seg button{border:0;border-radius:0;background:var(--ctl);padding:5px 11px}
.seg button+button{border-left:1px solid var(--ctlb)}.seg button.on{background:var(--tx);color:var(--card);font-weight:700}
.big{font-size:20px;font-weight:700}main{display:grid;grid-template-columns:minmax(0,1fr) 380px;gap:12px;padding:12px}
@media(max-width:1000px){main{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;transition:background .25s}
.card h3{margin:0 0 8px;font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:var(--mut)}
.cbox{width:100%;height:var(--hc);resize:vertical;overflow:hidden;min-height:130px;max-height:760px}#ochart{height:var(--ho)}
:root{--hc:270px;--ho:200px}[data-size=s]{--hc:200px;--ho:150px}[data-size=l]{--hc:430px;--ho:300px}
.top{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(0,.85fr) minmax(0,.9fr);gap:12px;padding:12px 12px 0}@media(max-width:1150px){.top{grid-template-columns:1fr}}
.tgrid{display:grid;grid-template-columns:minmax(0,.9fr) minmax(0,1.1fr);gap:14px;margin-top:10px}@media(max-width:760px){.tgrid{grid-template-columns:1fr}}
.thead{display:flex;gap:12px;align-items:center;flex-wrap:wrap}.thead .badge{font-size:22px;padding:6px 14px}.hl{margin-left:auto;font-size:24px;font-weight:800;text-align:right}.hl small{display:block;font-size:12px}.legend{font-size:12px;color:var(--mut);margin-bottom:6px}.legend b{margin-right:12px}
.sig{display:flex;align-items:center;gap:12px}.badge{font-size:26px;font-weight:800;padding:8px 18px;border-radius:8px}
.BUY{background:var(--gbg);color:var(--g)}.SELL{background:var(--rbg);color:var(--r)}.WAIT{background:var(--wbg);color:var(--mut)}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}.chip{font-size:12px;padding:2px 8px;border-radius:5px;background:var(--chip);color:var(--mut)}
.chip.ok{background:var(--gbg);color:var(--g)}table{width:100%;border-collapse:collapse}td{padding:4px 0}td:last-child{text-align:right;font-weight:600}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:8px}.lv{background:var(--chip);border-radius:8px;padding:8px;text-align:center}
.lv small{display:block;color:var(--mut);font-size:11px}.lv b{font-size:17px}.t{color:var(--g)}.s{color:var(--r)}
.bar{height:8px;background:var(--trk);border-radius:5px;position:relative;margin:10px 0 2px}.bar i{position:absolute;top:-3px;width:3px;height:14px;background:var(--tx)}
#log{height:150px;overflow:auto;font:12px ui-monospace,Consolas,monospace;color:var(--mut)}#err{background:var(--rbg);color:var(--errtx);padding:8px 16px;display:none}
.side{display:flex;flex-direction:column;gap:12px}
/* ---------- market meter ---------- */
#gauge{width:100%;max-width:240px;display:block;margin:0 auto}#gauge text{fill:var(--mut);font-size:9px}
.mval{text-align:center;margin-top:-6px}.mval b{font-size:30px;font-weight:800}.mval div{font-size:15px;font-weight:700}
.mp{display:grid;grid-template-columns:104px 1fr 92px;gap:8px;align-items:center;font-size:12px;padding:2px 0}
.mp span{color:var(--mut)}.mp em{font-style:normal;text-align:right;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mt{height:6px;background:var(--trk);border-radius:4px;position:relative}.mt:after{content:"";position:absolute;left:50%;top:-2px;width:1px;height:10px;background:var(--mut);opacity:.6}
.mt i{position:absolute;top:0;height:6px;border-radius:4px}
.left{display:flex;flex-direction:column;gap:12px;min-width:0}
.grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}@media(max-width:700px){.grid4{grid-template-columns:repeat(2,1fr)}}
.grid4 .lv b{font-size:15px}.rep{font:12px/1.55 ui-monospace,Consolas,monospace;color:var(--mut);max-height:190px;overflow:auto;margin-top:8px;padding:8px;background:var(--chip);border-radius:8px}
.rep div{padding:1px 0}.rep b{color:var(--tx)}.wrap{overflow:auto;max-height:280px}
.jt{width:100%;font-size:12px;white-space:nowrap}.jt th{position:sticky;top:0;background:var(--card);color:var(--mut);text-align:left;font-weight:600;padding:5px 8px;border-bottom:1px solid var(--line)}
.jt td{padding:5px 8px;border-bottom:1px solid var(--line);text-align:left;font-weight:500}.jt td:last-child{text-align:left}
.jf{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin:0 0 8px}.jf label{cursor:pointer;display:inline-flex;gap:5px;align-items:center;font-size:13px;color:var(--tx)}.jf input[type=radio]{accent-color:var(--g);cursor:pointer}.jf input[type=date]{background:var(--ctl);color:var(--tx);border:1px solid var(--ctlb);border-radius:6px;padding:3px 6px;font-size:13px}.jf input[type=date]:disabled{opacity:.45}
.dl{display:inline-block;text-decoration:none;background:var(--ctl);color:var(--tx);border:1px solid var(--ctlb);border-radius:6px;padding:5px 10px;font-size:13px}
@media (display-mode:standalone){body{padding-top:env(safe-area-inset-top,0)}}
.disc{font-size:9.5px;line-height:1.45;color:var(--mut);opacity:.85;padding:10px 16px calc(18px + env(safe-area-inset-bottom,0));margin:6px auto 0;max-width:1700px;text-align:justify;border-top:1px solid var(--line)}.disc b{font-weight:700}
.banner{padding:9px 16px;font-weight:700;font-size:14px;text-align:center}.bn-amber{background:var(--wbg);color:var(--y)}.bn-red{background:var(--rbg);color:var(--r)}
.tabs{display:flex;gap:6px;padding:10px 16px 0;background:var(--card);border-bottom:1px solid var(--line)}
.tab{background:var(--ctl);border:1px solid var(--ctlb);border-bottom:none;border-radius:9px 9px 0 0;padding:8px 18px;cursor:pointer;font-weight:700;color:var(--mut);font-size:14px;white-space:nowrap}
.tab.on{background:var(--bg);color:var(--tx);border-color:var(--line);box-shadow:0 2px 0 var(--bg)}.tab small{font-weight:600;margin-left:9px;font-size:12px}
.vbox{display:inline-flex;gap:4px;align-items:center;border:1px solid var(--ctlb);border-radius:8px;padding:3px 6px;background:var(--ctl)}
.vbox label{display:inline-flex;align-items:center;gap:5px;cursor:pointer;font-size:13px;padding:2px 6px;border-radius:6px;user-select:none}
.vbox label.on{background:var(--gbg);color:var(--g);font-weight:700}.vbox input{accent-color:var(--g);cursor:pointer}
/* ---------- bright trade-level panel ---------- */
.opth{border-radius:14px;padding:12px 14px;color:#fff;background:linear-gradient(135deg,#00b09b,#27d17f 55%,#a8e063);box-shadow:0 4px 14px rgba(39,209,127,.35)}
.opth.PE{background:linear-gradient(135deg,#ff2d55,#ff5e3a 60%,#ffa63d);box-shadow:0 4px 14px rgba(255,76,60,.35)}
.opth .sym{font-size:17px;font-weight:800;text-shadow:0 1px 2px rgba(0,0,0,.3)}
.opth .tag{display:inline-block;background:rgba(255,255,255,.26);border-radius:99px;padding:2px 10px;font-size:11px;font-weight:700;margin:6px 6px 0 0}
.prem{display:flex;align-items:center;gap:10px;margin-top:8px;flex-wrap:wrap}.prem b{font-size:32px;font-weight:900;text-shadow:0 2px 4px rgba(0,0,0,.25)}
.prem span{background:rgba(0,0,0,.28);border-radius:9px;padding:3px 10px;font-weight:800;font-size:14px}
.itiles,.lgrid{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:9px}
.it,.lt{border-radius:11px;padding:8px 10px;color:#fff;font-weight:800;text-shadow:0 1px 2px rgba(0,0,0,.25);text-align:left}
.it small,.lt small{display:block;opacity:.9;font-size:10px;letter-spacing:.06em;font-weight:700}.it b{font-size:14px}.lt b{font-size:17px}
.c1{background:linear-gradient(135deg,#6a11cb,#2575fc)}.c2{background:linear-gradient(135deg,#f7971e,#ffd200);color:#3b2a00;text-shadow:none}
.c3{background:linear-gradient(135deg,#11998e,#38ef7d)}.c4{background:linear-gradient(135deg,#ee0979,#ff6a00)}
.c5{background:linear-gradient(135deg,#00c6ff,#0072ff)}.c6{background:linear-gradient(135deg,#8e2de2,#f857a6)}
.l-en{background:linear-gradient(135deg,#396afc,#2948ff)}.l-t1{background:linear-gradient(135deg,#00b09b,#96c93d)}
.l-t2{background:linear-gradient(135deg,#f7b733,#fc4a1a)}.l-sl{background:linear-gradient(135deg,#cb2d3e,#ef473a)}
.l-hi{background:linear-gradient(135deg,#8e2de2,#4a00e0)}.l-up{background:linear-gradient(135deg,#00b09b,#27d17f)}.l-dn{background:linear-gradient(135deg,#ff2d55,#ff7a45)}
.l-f1{background:linear-gradient(135deg,#06beb6,#48b1bf)}.l-f2{background:linear-gradient(135deg,#5f2c82,#49a09d)}
.gbar{height:12px;border-radius:8px;position:relative;margin:14px 0 4px;background:linear-gradient(90deg,#ff2d55,#ffc837 45%,#27d17f)}
.gbar i{position:absolute;top:-4px;width:6px;height:20px;border-radius:3px;background:#fff;box-shadow:0 0 0 2px rgba(0,0,0,.55),0 0 8px rgba(255,255,255,.9);transform:translateX(-3px)}
.gbar u{position:absolute;top:2px;width:2px;height:8px;background:rgba(0,0,0,.55)}
.glab{display:flex;justify-content:space-between;font-size:11px;font-weight:700;color:var(--mut)}
.stat{margin-top:9px;text-align:center;font-weight:800;border-radius:99px;padding:6px 10px;color:#3b2a00;background:linear-gradient(90deg,#ffd200,#f7971e)}
.stat.off{background:var(--chip);color:var(--mut)}
.brand{font-weight:900;letter-spacing:.16em;background:linear-gradient(90deg,#26a69a,#5b9bf5 55%,#b784f7);-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent;color:transparent}
/*CX_CSS*/</style></head><body>
<header><h1><span>📈</span> <span id="ttl" class="brand">PAISAGATE</span></h1><span id="fut" class="pill"></span><span class="big" id="ltp">--</span><span id="age" class="pill">--</span>
<select id="tf"><option value="5">5 min</option><option value="15">15 min</option></select>
<span id="sess" class="pill">--</span>
<span class="seg" id="themes"><button data-t="dark">🌙 Dark</button><button data-t="light">☀️ Light</button><button data-t="blue">🌊 Blue</button></span>
<span id="vhint" class="pill" style="display:none">🔊 click anywhere once to enable voice</span><span class="vbox" id="vbox" title="Tick = voice ON for that index, untick = muted"></span><span id="upd" style="color:var(--mut);font-size:12px"></span></header>
<div id="banner" class="banner" style="display:none"></div>
<div class="tabs" id="tabs"></div>
<div id="err"></div>
<!--CX_HTML-->
<section class="top">
<div class="card"><h3>Trade Levels – Option Premium</h3><div id="thead" class="thead"></div>
<div class="tgrid"><div id="opt" style="color:var(--mut)">Waiting for a signal…</div><div id="lv" style="color:var(--mut)">—</div></div></div>
<div class="card"><h3>Market Snapshot</h3><table id="mk"></table></div>
<div class="card"><h3>Market Meter</h3>
<svg id="gauge" viewBox="0 0 220 135"><g id="arcs"></g><text x="12" y="130">Bearish</text><text x="208" y="130" text-anchor="end">Bullish</text><text x="110" y="14" text-anchor="middle">Neutral</text>
<g id="needle" style="transform-origin:110px 110px;transition:transform .6s ease"><polygon points="106.5,110 110,32 113.5,110" fill="var(--tx)"/></g><circle cx="110" cy="110" r="7" fill="var(--tx)"/><circle cx="110" cy="110" r="3" fill="var(--card)"/></svg>
<div class="mval"><b id="mscore">--</b><div id="mlabel" style="color:var(--mut)">Waiting for data…</div></div>
<div id="mparts" style="margin-top:8px"></div></div>
</section>
<main><div class="left">
<div class="card"><div class="legend" style="display:flex;flex-wrap:wrap;align-items:center;gap:2px 0"><b style="color:var(--c-ema)">— 9 EMA</b><b style="color:var(--c-bb)">— Bollinger</b><b style="color:var(--c-vw)">— VWAP</b><b style="color:var(--g)">▲ BUY</b><b style="color:var(--r)">▼ SELL</b><b style="color:var(--c-rs)">┄ Resistance TL</b><b style="color:var(--c-sp)">┄ Support TL</b><b style="color:var(--tlb)">TL BUY</b><b style="color:var(--tls)">TL SELL</b><!--BT_BTN--><button id="admBtn" onclick="openAdmin()" style="margin-left:8px;padding:3px 9px;border-radius:6px;border:1px solid var(--bd);background:var(--bg2);color:var(--fg);cursor:pointer;font-size:12px">⚙ Admin</button><span class="seg" id="sizes" style="margin-left:auto"><button data-z="s" title="Small">S</button><button data-z="m" title="Medium">M</button><button data-z="l" title="Large">L</button></span><span id="ohlc" style="margin-left:14px;font:600 12px ui-monospace,Consolas,monospace"></span></div><!--BT_HTML--><div id="cmsg" style="display:none;margin:6px 0;padding:8px 10px;border-radius:8px;background:var(--wbg);color:var(--y);font-size:13px"></div><div id="chart" class="cbox"></div></div>
<div class="card"><div class="legend"><b id="oname">Option chart</b><b style="margin-left:12px;color:var(--mut)">━ Entry</b><b style="color:var(--r)">┄ SL</b><b style="color:var(--g)">┄ T1</b><b style="color:var(--g)">━ T2</b></div>
<div id="omsg" style="display:none;margin:6px 0;padding:8px 10px;border-radius:8px;background:var(--wbg);color:var(--y);font-size:13px"></div><div id="ochart" class="cbox"></div></div>
<div class="card"><h3>Signal Tracker (live)</h3><div id="trk" style="color:var(--mut)">No signal yet – waiting for a BUY / SELL signal…</div></div>
<div class="card"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px"><h3 id="jh" style="margin:0;margin-right:auto">Trade Journal &amp; Report</h3><a class="dl" id="dl1" href="/api/journal.csv">⬇ Trades CSV</a><a class="dl" id="dl2" href="/api/events.csv">⬇ Events CSV</a></div>
<div id="jtot" style="margin-bottom:8px"></div>
<div class="jf"><label><input type="radio" name="jr" value="today" checked> Today</label><label><input type="radio" name="jr" value="all"> All</label><label><input type="radio" name="jr" value="custom"> Custom</label><span id="jcust" style="display:inline-flex;gap:6px;align-items:center"><label>From <input type="date" id="jfrom" disabled></label><label>To <input type="date" id="jto" disabled></label></span></div>
<div id="jsum" style="margin-bottom:8px"></div><div class="wrap"><table class="jt" id="jt"></table></div><div class="rep" id="rep">No events yet.</div>
<h3 style="margin:16px 0 6px">Trade Log <span style="font-size:12px;font-weight:500;color:var(--mut)">(bought / sold, in order)</span></h3><div class="wrap"><table class="jt" id="tlog"></table></div></div>
</div>
<div class="side">
<div class="card"><h3>Signal</h3><div class="sig"><div id="badge" class="badge WAIT">WAIT</div><div id="sigtxt" style="color:var(--mut)">No signal yet</div></div><div class="chips" id="chips"></div><div id="live"></div></div>
<div class="card"><h3>Trendline Strategy</h3><div id="tl" style="color:var(--mut)">Waiting for data…</div></div>
<div class="card"><h3>Event Log</h3><div id="log"></div></div></div></main>
<div class="disc" id="disc"><b>Disclaimer.</b> Everything on this website - market views, signals, option strategies and strike lists, support / resistance and other levels, probabilities, scores, margins, targets, stop levels, scanner results, news and charts - is shown for educational and informational purposes only. It is not investment advice, not a research report or recommendation, and not an offer or solicitation to buy, sell or hold any security, futures or options contract. We do not guarantee that any information is accurate, complete or up to date; data and prices can be delayed, incomplete or wrong. Trading in equity, futures and options carries a high risk of loss, and options can expire worthless; you can lose more than you expect, and past or paper (hypothetical) results do not indicate future results. Probabilities, scores and levels are model estimates, not promises. Margin figures are indicative and can change during the day. Please speak to a SEBI-registered investment adviser before acting and decide on your own risk; you alone are responsible for your trading decisions and their results. Investments in securities market are subject to market risks. Read all the related documents carefully before investing.</div>
<script>
const $=id=>document.getElementById(id);
const css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const THEMES=['dark','light','blue'];
let idx='NIFTY';try{const v=localStorage.getItem('nifty-idx');if(v)idx=v}catch(e){}
/* ---- per-user tab permission (the login proxy sets window.PG_TABS; null = every tab) ---- */
const ALL_IDX=/*IDX_KEYS*/,PGT=Array.isArray(window.PG_TABS)?window.PG_TABS:null;
const pgOk=k=>!PGT||PGT.indexOf(String(k).toUpperCase())>=0;
if(!pgOk(idx)){const f=ALL_IDX.find(pgOk);if(f)idx=f}
let theme='dark';try{theme=localStorage.getItem('nifty-theme')||'dark'}catch(e){}
if(!THEMES.includes(theme))theme='dark';
document.documentElement.dataset.theme=theme;
const NOP=()=>{},NOS={setData:NOP,update:NOP,applyOptions:NOP,setMarkers:NOP,createPriceLine:()=>({}),removePriceLine:NOP};
const mkChart=el=>!window.LightweightCharts?{applyOptions:NOP,subscribeCrosshairMove:NOP,addCandlestickSeries:()=>NOS,addLineSeries:()=>NOS,timeScale:()=>({fitContent:NOP})}:LightweightCharts.createChart(el,{width:el.clientWidth,height:el.clientHeight||240,layout:{background:{color:css('--card')},textColor:css('--ax')},
 grid:{vertLines:{color:css('--grid')},horzLines:{color:css('--grid')}},timeScale:{timeVisible:true,secondsVisible:false,borderColor:css('--line')},rightPriceScale:{borderColor:css('--line')}});
const chart=mkChart($('chart')),ochart=mkChart($('ochart'));
new ResizeObserver(()=>chart.applyOptions({width:$('chart').clientWidth,height:$('chart').clientHeight})).observe($('chart'));
new ResizeObserver(()=>ochart.applyOptions({width:$('ochart').clientWidth,height:$('ochart').clientHeight})).observe($('ochart'));
const cs=chart.addCandlestickSeries({upColor:css('--g'),downColor:css('--r'),borderVisible:false,wickUpColor:css('--g'),wickDownColor:css('--r')});
const ocs=ochart.addCandlestickSeries({upColor:css('--g'),downColor:css('--r'),borderVisible:false,wickUpColor:css('--g'),wickDownColor:css('--r')});
let ocv=-1,osym='',osig='',olines=[];
const ln=(c,w=1,s=0)=>chart.addLineSeries({color:c,lineWidth:w,lineStyle:s,priceLineVisible:false,lastValueVisible:false});
const rs=ln(css('--c-rs'),2,2),sp=ln(css('--c-sp'),2,2);
const ema=ln(css('--c-ema'),2),bu=ln(css('--c-bb')),bm=ln(css('--c-bb'),1,2),bl=ln(css('--c-bb')),vw=ln(css('--c-vw'));
let cv=-1,lastVoice=null,lastBar=null,unlocked=false;
let voiceOn={};try{voiceOn=JSON.parse(localStorage.getItem('nifty-voice2')||'{}')||{}}catch(e){voiceOn={}}     // per index: false = muted (default = ON)
const vOn=k=>voiceOn[k]!==false;
const anyVoice=()=>Object.keys(lastTabs).length?Object.keys(lastTabs).some(vOn):true;
let lastTabs={};
function paint(){
 chart.applyOptions({layout:{background:{color:css('--card')},textColor:css('--ax')},grid:{vertLines:{color:css('--grid')},horzLines:{color:css('--grid')}},
  rightPriceScale:{borderColor:css('--line')},timeScale:{borderColor:css('--line')}});
 ochart.applyOptions({layout:{background:{color:css('--card')},textColor:css('--ax')},grid:{vertLines:{color:css('--grid')},horzLines:{color:css('--grid')}},
  rightPriceScale:{borderColor:css('--line')},timeScale:{borderColor:css('--line')}});
 ocs.applyOptions({upColor:css('--g'),downColor:css('--r'),wickUpColor:css('--g'),wickDownColor:css('--r')});osig='';
 cs.applyOptions({upColor:css('--g'),downColor:css('--r'),wickUpColor:css('--g'),wickDownColor:css('--r')});
 rs.applyOptions({color:css('--c-rs')});sp.applyOptions({color:css('--c-sp')});ema.applyOptions({color:css('--c-ema')});
 [bu,bm,bl].forEach(x=>x.applyOptions({color:css('--c-bb')}));vw.applyOptions({color:css('--c-vw')});
 cv=-1;                                    // redraw markers with the new colours on the next tick
}
function setTheme(t){theme=t;document.documentElement.dataset.theme=t;try{localStorage.setItem('nifty-theme',t)}catch(e){}
 document.querySelectorAll('#themes button').forEach(b=>b.classList.toggle('on',b.dataset.t===t));paint();if(lastM)drawMeter(lastM)}
document.querySelectorAll('#themes button').forEach(b=>b.onclick=()=>setTheme(b.dataset.t));
(function(){const cx=110,cy=110,r=88,seg=36,gap=2,cols=['var(--r)','var(--r)','var(--y)','var(--g)','var(--g)'],op=[1,.55,.8,.55,1];let h='';
 for(let i=0;i<5;i++){const a0=(180+seg*i+gap/2)*Math.PI/180,a1=(180+seg*(i+1)-gap/2)*Math.PI/180,p=a=>[cx+r*Math.cos(a),cy+r*Math.sin(a)].map(v=>v.toFixed(2)).join(' ');
  h+=`<path d="M ${p(a0)} A ${r} ${r} 0 0 1 ${p(a1)}" stroke="${cols[i]}" stroke-opacity="${op[i]}" stroke-width="16" fill="none"/>`}
 $('arcs').innerHTML=h})();
let lastM=null;
function drawMeter(M){lastM=M;const sc=M.score,col=sc>=20?'var(--g)':sc<=-20?'var(--r)':'var(--y)';
 $('needle').style.transform=`rotate(${sc/100*90}deg)`;
 $('mscore').textContent=(sc>0?'+':'')+sc;$('mscore').style.color=col;$('mlabel').textContent=M.label;$('mlabel').style.color=col;
 $('mparts').innerHTML=M.parts.map(p=>{const w=Math.abs(p.v)*50,c=p.v>=0?'var(--g)':'var(--r)',l=p.v>=0?50:50-w;
  return `<div class="mp"><span>${p.n}</span><div class="mt"><i style="left:${l}%;width:${w}%;background:${c}"></i></div><em style="color:${p.v>0.15?'var(--g)':p.v<-0.15?'var(--r)':'var(--mut)'}">${p.t}</em></div>`}).join('')}
function showOHLC(d,t){const el=$('ohlc');if(!d){el.textContent='';return}
 const up=d.close>=d.open,f=v=>Number(v).toFixed(2),ts=new Date(t*1000).toISOString();
 el.style.color=up?css('--g'):css('--r');
 el.textContent=`${ts.slice(8,10)}-${ts.slice(5,7)} ${ts.slice(11,16)}   O ${f(d.open)}   H ${f(d.high)}   L ${f(d.low)}   C ${f(d.close)}`}
chart.subscribeCrosshairMove(p=>{const d=p.time&&p.seriesData?p.seriesData.get(cs):null;
 if(d)showOHLC(d,p.time);else if(lastBar)showOHLC(lastBar.d,lastBar.t)});
const sndLabel=()=>{$('vhint').style.display=(anyVoice()&&!unlocked)?'inline-block':'none'};
function renderVoice(s){const T=s.tabs||{},ks=Object.keys(T);lastTabs=T;
 const sig=ks.join('|')+'|'+ks.map(vOn).join(',');if($('vbox')._sig===sig)return;$('vbox')._sig=sig;
 $('vbox').innerHTML='🔊 '+ks.map(k=>`<label class="${vOn(k)?'on':''}"><input type="checkbox" data-k="${k}" ${vOn(k)?'checked':''}>${T[k].title}</label>`).join('');sndLabel()}
$('vbox').onchange=e=>{const k=e.target.dataset&&e.target.dataset.k;if(!k)return;voiceOn[k]=!!e.target.checked;try{localStorage.setItem('nifty-voice2',JSON.stringify(voiceOn))}catch(x){}
 $('vbox')._sig='';renderVoice({tabs:lastTabs});
 try{if(!vOn(k)){if(!anyVoice())speechSynthesis.cancel()}else speechSynthesis.speak(new SpeechSynthesisUtterance((lastTabs[k]?lastTabs[k].title:k).toLowerCase()+' voice on'))}catch(x){}};
['pointerdown','keydown'].forEach(ev=>addEventListener(ev,()=>{if(!unlocked){unlocked=true;try{speechSynthesis.speak(new SpeechSynthesisUtterance(' '))}catch(e){}try{if('Notification' in window&&Notification.permission==='default')Notification.requestPermission()}catch(e){}keepAwake();sndLabel()}},{once:false}));sndLabel();
/* ---- phone sleep / lock-screen handling: notification + voice for every alert, screen kept awake while voice is ON ---- */
let swReg=null,wl=null,wasHidden=false;
try{if('serviceWorker' in navigator)navigator.serviceWorker.register('/pg-sw.js').then(r=>{swReg=r}).catch(()=>{})}catch(e){}
function pgNotify(text){try{if(!('Notification' in window)||Notification.permission!=='granted')return;const o={body:text,tag:'pg-'+Date.now(),renotify:true,vibrate:[250,120,250]};if(swReg&&swReg.showNotification)swReg.showNotification('PAISAGATE',o);else new Notification('PAISAGATE',o)}catch(e){}try{if(navigator.vibrate)navigator.vibrate([250,120,250])}catch(e){}}
async function keepAwake(){try{if(anyVoice()&&'wakeLock' in navigator&&!document.hidden&&!wl){wl=await navigator.wakeLock.request('screen');wl.addEventListener('release',()=>{wl=null})}}catch(e){wl=null}}
function speakNow(t){try{speechSynthesis.resume();speechSynthesis.speak(new SpeechSynthesisUtterance(t))}catch(e){}}
document.addEventListener('visibilitychange',()=>{if(document.hidden){wasHidden=true}else{try{speechSynthesis.cancel();speechSynthesis.resume()}catch(e){}keepAwake();tick()}});
$('tf').onchange=()=>fetch('/api/tf?idx='+idx+'&tf='+$('tf').value,{method:'POST'});
const n=(v,d=2)=>v==null?'--':Number(v).toFixed(d);
function row(a,b){return `<tr><td style="color:var(--mut)">${a}</td><td>${b}</td></tr>`}
const fm2=(v,d=2)=>(v===''||v==null||isNaN(v))?'--':Number(v).toFixed(d);
const pc=v=>(v===''||v==null||isNaN(v))?'--':((v>0?'+':'')+Number(v).toFixed(1)+'%');
const cl=v=>v>0?'var(--g)':v<0?'var(--r)':'var(--mut)';
let jmode='today',jfrom='',jto='',jlast=null;
function jRange(s){if(jmode==='today')return [s.today,s.today];if(jmode==='custom'){let a=jfrom,b=jto;if(a&&b&&a>b){const t=a;a=b;b=t}return [a,b]}return ['','']}
function setDL(s){const r=jRange(s);const q='idx='+idx+(r[0]?'&from='+r[0]:'')+(r[1]?'&to='+r[1]:'');$('dl1').href='/api/journal.csv?'+q;$('dl2').href='/api/events.csv?'+q}
document.querySelectorAll('input[name=jr]').forEach(r=>r.onchange=()=>{jmode=r.value;const c=jmode==='custom';$('jfrom').disabled=!c;$('jto').disabled=!c;
 if(c&&jlast&&!$('jfrom').value&&!$('jto').value){$('jfrom').value=$('jto').value=jlast.today;jfrom=jto=jlast.today}
 if(jlast)renderJournal(jlast)});
$('jfrom').onchange=()=>{jfrom=$('jfrom').value;if(jlast)renderJournal(jlast)};
$('jto').onchange=()=>{jto=$('jto').value;if(jlast)renderJournal(jlast)};
function renderJournal(s){
 jlast=s;setDL(s);
 const JA=s.journal||[],rg=jRange(s),J=JA.filter(r=>(!rg[0]||r.date>=rg[0])&&(!rg[1]||r.date<=rg[1])),ids=new Set(J.map(r=>r.id)),E=(s.events||[]).filter(x=>ids.has(x.trade_id)),cur=JA.length?JA[JA.length-1]:null;
 const lbl=jmode==='today'?'Today':jmode==='all'?'All':(rg[0]||'…')+' → '+(rg[1]||'…');
 if(!cur){$('trk').innerHTML='<span style="color:var(--mut)">No signal yet – waiting for a BUY / SELL signal…</span>'}
 else{
  const run=cur.status==='RUNNING',buy=cur.side==='BUY',e=cur.entry;
  const fmv=buy?cur.fut_ltp-cur.fut_entry:cur.fut_entry-cur.fut_ltp,fbest=buy?cur.fut_high-cur.fut_entry:cur.fut_entry-cur.fut_low;
  const ms=(ok,t)=>`<span class="chip ${ok?'ok':''}">${ok?'✔':'○'} ${t}</span>`;
  const how=howOf(cur);
  const box=(l,v,c)=>`<div class="lv"><small>${l}</small><b${c?` style="color:${c}"`:''}>${v}</b></div>`;
  $('trk').innerHTML=`<div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:8px"><span class="badge ${cur.side}" style="font-size:15px;padding:4px 12px">${buy?'🟢 BUY':'🔴 SELL'} SIGNAL INITIATED</span><b>${cur.entered_at}</b><span style="color:var(--mut)">${cur.date} • ${how} • <b style="color:${run?'var(--y)':'var(--tx)'}">${run?'RUNNING':cur.status}</b></span></div>
  <div class="grid4">${box('FUTURES @ SIGNAL',fm2(cur.fut_entry))}${box('FUTURES NOW',fm2(cur.fut_ltp)+' ('+(fmv>=0?'+':'')+fm2(fmv,1)+')',cl(fmv))}${box('BEST FUTURES MOVE',(fbest>=0?'+':'')+fm2(fbest,1)+' pts',cl(fbest))}${box('OPTION ENTRY','₹'+fm2(e))}
  ${box(run?'OPTION NOW':'OPTION EXIT','₹'+fm2(cur.ltp)+' ('+pc((cur.ltp-e)/e*100)+')',cl(cur.ltp-e))}${box('HIGH SINCE ENTRY','₹'+fm2(cur.high)+' ('+pc(cur.max_gain_pct)+')<br><span style="font-size:11px;font-weight:500;color:var(--mut)">at '+cur.high_time+'</span>','var(--g)')}${box('LOW SINCE ENTRY','₹'+fm2(cur.low)+' ('+pc(cur.max_dd_pct)+')<br><span style="font-size:11px;font-weight:500;color:var(--mut)">at '+(cur.low_time||'--')+'</span>','var(--r)')}${box(cur.t1_time?'NET P&amp;L PER LOT (TARGET PROFIT)':'NET P&amp;L PER LOT',cur.pnl_rs===''?'--':'₹'+Number(cur.pnl_rs).toLocaleString('en-IN'),cl(cur.pnl_rs))}${box('INVESTED / LOT',cur.invest_rs?'₹'+Number(cur.invest_rs).toLocaleString('en-IN'):'--')}${box('PEAK P&amp;L % (AT HIGH)',pc(cur.high_pl_pct!==undefined&&cur.high_pl_pct!==''?cur.high_pl_pct:cur.max_gain_pct)+'<br><span style="font-size:11px;font-weight:500;color:var(--mut)">'+(cur.invest_rs?'₹'+Number(cur.invest_rs).toLocaleString('en-IN')+' → ₹'+Number(cur.high_value_rs).toLocaleString('en-IN')+' (+₹'+Number(cur.high_pl_rs).toLocaleString('en-IN')+')':'')+'</span>','var(--g)')}</div>
  <div class="chips" style="margin-top:10px">${ms(true,'Signal '+cur.entered_at+' • '+cur.symbol)}${ms(!!cur.near_time,'Near T1 → recorded as T1'+(cur.near_time?' ₹'+fm2(cur.t1_price)+' '+cur.near_time+' (SL→cost)':''))}${ms(!!cur.t1_time,'T1 ₹'+fm2(cur.t1_price!==''&&cur.t1_price!=null?cur.t1_price:cur.t1)+(cur.t1_time?' '+cur.t1_time:''))}${ms(!!cur.t2_time,'T2 ₹'+fm2(cur.t2)+(cur.t2_time?' '+cur.t2_time:''))}${ms(!run,run?'SL ₹'+fm2(cur.sl):cur.exit_reason+' ₹'+fm2(cur.exit_price)+' '+cur.exit_time)}</div>`}
 {const T=(s.jtot||[]).filter(r=>(!rg[0]||r.date>=rg[0])&&(!rg[1]||r.date<=rg[1])&&r.status!=='RUNNING'),NM={NIFTY:'Nifty',BANKNIFTY:'Bank Nifty',SENSEX:'Sensex'};
  let tot=0;const parts=Object.keys(NM).map(k=>{const v=T.filter(r=>r.index===k).reduce((a,r)=>a+(Number(r.pnl_rs)||0),0);tot+=v;
   return `<span class="chip">${NM[k]} <b style="color:${cl(v)}">₹${v.toLocaleString('en-IN')}</b></span>`}).join(' ');
  $('jtot').innerHTML=`<span class="chip">${lbl} – Net after brokerage:</span> ${parts} <span class="chip"><b>Total</b> <b style="color:${cl(tot)}">₹${tot.toLocaleString('en-IN')}</b></span>`}
 const td=J,dn=td.filter(r=>r.status!=='RUNNING'),w=dn.filter(r=>r.pnl_pct>0).length,l=dn.filter(r=>r.pnl_pct<=0).length;
 const np=dn.reduce((a,r)=>a+(Number(r.pnl_pct)||0),0),nr=dn.reduce((a,r)=>a+(Number(r.pnl_rs)||0),0),nb=dn.reduce((a,r)=>a+(Number(r.brokerage)||0),0);
 $('jsum').innerHTML=`<span class="chip">${lbl}: <b>${td.length}</b> trades</span> <span class="chip ok">Wins ${w}</span> <span class="chip" style="color:var(--r)">Losses ${l}</span> <span class="chip">Net <b style="color:${cl(np)}">${pc(np)}</b></span> <span class="chip">Brokerage <b style="color:var(--r)">₹${nb.toLocaleString('en-IN')}</b></span> <span class="chip">Net ₹ (after brokerage) <b style="color:${cl(nr)}">₹${nr.toLocaleString('en-IN')}</b></span>`;
 $('jt').innerHTML='<tr><th>#</th><th>Date</th><th>Time</th><th>Direction</th><th>Setup</th><th>Option</th><th>Fut@Sig</th><th>Entry</th><th>High</th><th>Peak P&amp;L %</th><th>Low</th><th>T1</th><th>T2</th><th>Exit ₹</th><th>Result</th><th>P&amp;L %</th><th>Gross ₹</th><th>Brokerage ₹</th><th>Net P&amp;L ₹</th><th>Min</th></tr>'+
  J.slice().reverse().slice(0,500).map(r=>`<tr><td>${r.id}</td><td>${r.date}</td><td>${r.entered_at}</td><td style="color:${r.side==='BUY'?'var(--g)':'var(--r)'};font-weight:700">${r.side}</td><td>${r.setup}</td><td>${r.symbol}</td><td>${fm2(r.fut_entry)}</td><td>${fm2(r.entry)}</td><td style=\"color:var(--g)\">${fm2(r.high)}</td><td style="color:var(--g);font-weight:700" title="Invested ₹${r.invest_rs||'--'} → value at High ₹${r.high_value_rs||'--'}">${pc(r.high_pl_pct!==undefined&&r.high_pl_pct!==''?r.high_pl_pct:r.max_gain_pct)}</td><td style=\"color:var(--r)\">${fm2(r.low)}</td><td>${r.t1_time?'✔ '+(r.t1_price!==''&&r.t1_price!=null?'₹'+fm2(r.t1_price)+' ':'')+r.t1_time:'--'}</td><td>${r.t2_time?'✔ '+(r.t2_price!==''&&r.t2_price!=null?'₹'+fm2(r.t2_price)+' ':'')+r.t2_time:'--'}</td><td>${r.exit_price===''?'--':fm2(r.exit_price)}</td><td>${r.status}</td><td style="color:${cl(r.pnl_pct)};font-weight:700">${pc(r.pnl_pct)}</td><td style="color:${cl(r.gross_rs)}">${r.gross_rs===''||r.gross_rs==null?'--':Number(r.gross_rs).toLocaleString('en-IN')}</td><td style="color:var(--r)">${r.brokerage===''||r.brokerage==null?'--':Number(r.brokerage).toLocaleString('en-IN')}</td><td style="color:${cl(r.pnl_rs)};font-weight:700">${r.pnl_rs===''?'--':Number(r.pnl_rs).toLocaleString('en-IN')}</td><td>${r.duration_min===''?'--':r.duration_min}</td></tr>`).join('');
 {const L=[];J.forEach(r=>{
   L.push({k:r.date+' '+r.entered_at,d:r.date,t:r.entered_at,buy:true,r});
   if(r.status!=='RUNNING'&&r.exit_time)L.push({k:r.date+' '+r.exit_time,d:r.date,t:r.exit_time,buy:false,r})});
  L.sort((a,b)=>a.k<b.k?-1:a.k>b.k?1:(a.buy?-1:1));
  let h='<tr><th>Time</th><th>Action</th><th>Contract</th><th>Price</th><th>Details</th></tr>',pd='';
  L.forEach(x=>{const r=x.r;if(x.d!==pd){h+='<tr><td colspan="5" style="font-weight:700;background:var(--wbg)">'+x.d+'</td></tr>';pd=x.d}
   if(x.buy){h+='<tr><td>'+x.t+'</td><td style="color:var(--g);font-weight:700">🟢 BOUGHT</td><td>'+r.symbol+'</td><td><b>₹'+fm2(r.entry)+'</b></td><td>Trade #'+r.id+' • '+(r.side==='BUY'?'BUY':'SELL')+' signal • Nifty Fut '+fm2(r.fut_entry)+(r.status==='RUNNING'?' • <span style="color:var(--y)">running</span>':'')+'</td></tr>'}
   else{h+='<tr><td>'+x.t+'</td><td style="color:var(--r);font-weight:700">🔴 SOLD</td><td>'+r.symbol+'</td><td><b>₹'+fm2(r.exit_price)+'</b></td><td>Trade #'+r.id+' • '+r.status+' • <span style="color:'+cl(r.pnl_pct)+';font-weight:700">'+pc(r.pnl_pct)+(r.pnl_rs===''?'':' (Net ₹'+Number(r.pnl_rs).toLocaleString('en-IN')+'/lot)')+'</span></td></tr>'}});
  $('tlog').innerHTML=L.length?h:'<tr><td>No trades in this range.</td></tr>'}
 $('rep').innerHTML=E.length?E.slice().reverse().slice(0,300).map(x=>`<div><b>#${x.trade_id}</b> ${x.date===s.today?'':x.date+' '}${x.time} — ${x.detail}</div>`).join(''):(J.length?'No events yet.':'No trades in this range.');
}
let zsize='m';try{zsize=localStorage.getItem('nifty-size')||'m'}catch(e){}
function setSize(z){zsize=z;document.documentElement.dataset.size=z;try{localStorage.setItem('nifty-size',z)}catch(e){}$('chart').style.height='';$('ochart').style.height='';
 document.querySelectorAll('#sizes button').forEach(b=>b.classList.toggle('on',b.dataset.z===z))}
document.querySelectorAll('#sizes button').forEach(b=>b.onclick=()=>setSize(b.dataset.z));
function howOf(o){return o.strat==='PAT'?'Candle pattern: '+(o.setup||'')+' (Hammer / Star / Hanging Man)':o.strat==='TL'?'Trendline breakout':o.setup==='REV'?'Trend reversal':'Bollinger + EMA + Bias'}
function renderHead(s){const t=(s.trade&&s.trade.active)?s.trade:null,sg=(s.trade&&!s.trade.active)?null:s.signal,el=$('thead');
 if(t){const buy=t.side==='BUY';el.innerHTML=`<span class="badge ${t.side}">${buy?'▲ BUY':'▼ SELL'}</span><div><div style="font-size:18px;font-weight:800">${t.type==='CE'?'CALL (CE)':'PUT (PE)'} • ${t.symbol}</div><div style="color:var(--mut);font-size:12px">${t.time} • ${howOf(t)} • <b style="color:${t.active?'var(--y)':'var(--tx)'}">${t.status}</b></div></div><div class="hl">₹${n(t.ltp)}<small class="${t.pnl>=0?'t':'s'}">${t.pnl>=0?'+':''}${t.pnl}%</small></div>`}
 else if(sg){el.innerHTML=`<span class="badge ${sg.side}">${sg.side==='BUY'?'▲ BUY':'▼ SELL'}</span><div style="color:var(--mut)">Signal ${sg.time} – no option in the premium range yet</div>`}
 else el.innerHTML='<span class="badge WAIT">WAIT</span><div style="color:var(--mut)">Waiting for a fresh BUY / SELL signal…</div>'}
function renderOption(s){const t=(s.trade&&s.trade.active)?s.trade:null,has=!!(t&&s.opt_symbol&&t.symbol===s.opt_symbol),om=$('omsg');
 $('oname').textContent=t?('Option chart – '+t.symbol+' ('+s.tf+'-min)'):'Option chart';
 if(!t){om.style.display='block';om.textContent='The recommended option’s premium chart loads here after a BUY / SELL signal.';
  if(osym||olines.length){olines.forEach(l=>{try{ocs.removePriceLine(l)}catch(e){}});olines=[];osig='';osym='';ocv=-1;ocs.setData([])}}
 else if(s.opt_err&&!(has&&s.opt_chart.length)){om.style.display='block';om.textContent='⚠ Option chart not available – '+s.opt_err}
 else if(!has||!s.opt_chart.length){om.style.display='block';om.textContent='⏳ Loading option candles…'}
 else om.style.display='none';
 if(has&&s.opt_chart.length&&s.opt_v!==ocv){const first=osym!==s.opt_symbol;osym=s.opt_symbol;ocv=s.opt_v;
  ocs.setData(s.opt_chart.map(d=>({time:d.t,open:d.o,high:d.h,low:d.l,close:d.c})));if(first)ochart.timeScale().fitContent()}
 if(t){const sg=[t.symbol,t.entry,t.sl,t.t1,t.t2,t.t1_hit].join('|');
  if(sg!==osig){osig=sg;olines.forEach(l=>{try{ocs.removePriceLine(l)}catch(e){}});olines=[];
   const L=(p,c,ti,st)=>olines.push(ocs.createPriceLine({price:p,color:c,lineWidth:1,lineStyle:st,axisLabelVisible:true,title:ti}));
   L(t.entry,css('--mut'),'Entry',0);L(t.sl,css('--r'),t.t1_hit?'Trail SL':'SL',2);L(t.t1,css('--g'),'T1',2);L(t.t2,css('--g'),'T2',0)}}}
function resetPanels(){
 $('thead').innerHTML='';ocs.setData([]);olines.forEach(l=>{try{ocs.removePriceLine(l)}catch(e){}});olines=[];osig='';osym='';ocv=-1;
 $('badge').textContent='WAIT';$('badge').className='badge WAIT';$('sigtxt').textContent='No signal yet';$('chips').innerHTML='';$('live').innerHTML='';
 $('tl').innerHTML='Waiting for data…';$('opt').innerHTML='Waiting for a signal…';$('lv').innerHTML='—';$('mk').innerHTML='';
 $('mscore').textContent='--';$('mlabel').textContent='Waiting for data…';$('mlabel').style.color='var(--mut)';$('mscore').style.color='var(--mut)';$('mparts').innerHTML='';$('needle').style.transform='rotate(0deg)';
 $('trk').innerHTML='<span style="color:var(--mut)">No signal yet – waiting for a BUY / SELL signal…</span>';$('jt').innerHTML='';$('rep').innerHTML='No events yet.';$('jsum').innerHTML='';
 lastM=null;cv=-1;lastBar=null;$('ohlc').textContent='';$('ltp').textContent='--';$('fut').textContent='connecting…';
 [cs,ema,bu,bm,bl,vw,rs,sp].forEach(x=>x.setData([]));cs.setMarkers([]);
}
function switchIdx(k){if(k===idx||!pgOk(k))return;if(window.BT_ON||(window.BT&&BT.running))btExit();idx=k;try{localStorage.setItem('nifty-idx',k)}catch(e){}resetPanels();tick()}
if(PGT){const tb=$('tabs'),hide=()=>{Array.prototype.forEach.call(tb.children,el=>{const dk=el.dataset&&el.dataset.k;const key=dk?dk:((el.textContent||'').toUpperCase().indexOf('EQUITY')>=0?'EQUITY':null);if(key&&!pgOk(key))el.style.display='none'})};new MutationObserver(hide).observe(tb,{childList:true});hide()}
$('tabs').onclick=e=>{const b=e.target.closest?e.target.closest('[data-k]'):null;if(b)switchIdx(b.dataset.k)};
function renderTabs0(s){const T=s.tabs||{};$('tabs').innerHTML=Object.keys(T).filter(pgOk).map(k=>{const t=T[k],tr=t.trade;
 return `<div class="tab ${k===idx?'on':''}" data-k="${k}">${t.title}<small>${t.ltp!=null?Number(t.ltp).toFixed(2):'--'}</small>${tr?`<small style="color:${tr.side==='BUY'?'var(--g)':'var(--r)'}">● ${tr.side} ${tr.pnl>0?'+':''}${tr.pnl}%</small>`:''}${t.error?'<small style="color:var(--r)">⚠</small>':''}</div>`}).join('')}
async function tick(){
 let s;const want=idx;try{s=await (await fetch('/api/state?idx='+idx)).json()}catch(e){return}
 if(want!==idx)return;                                    // tab was switched while this request was in flight
 if(s.idx&&s.idx!==idx){idx=s.idx}
 $('ttl').textContent='PAISAGATE';document.title='PAISAGATE – '+s.title;$('jh').textContent='Trade Journal & Report – '+s.title;
 renderTabs(s);renderVoice(s);
 {const bn=$('banner');if(s.banner){bn.style.display='block';bn.className='banner bn-'+s.banner.level;bn.textContent=s.banner.text}else bn.style.display='none'}
 $('ltp').textContent=n(s.fut_ltp);$('fut').textContent=s.fut_symbol||'connecting…';
 $('sess').textContent=s.session||'--';$('sess').className='pill '+(s.session==='MARKET OPEN'?'open':'closed');
 const live=s.session==='MARKET OPEN',age=s.ltp_ts?Math.max(0,s.now-s.ltp_ts):null;
 if(age==null){$('age').textContent='no price yet';$('age').className='pill'}
 else if(live&&age>s.stale){$('age').textContent='⚠ STALE '+age.toFixed(0)+'s';$('age').className='pill closed'}
 else if(live){$('age').textContent='● LIVE '+age.toFixed(0)+'s';$('age').className='pill open'}
 else{$('age').textContent='last price';$('age').className='pill'}
 $('upd').textContent=s.updated?'candles '+s.updated:'';if(document.activeElement!==$('tf'))$('tf').value=s.tf;
 $('err').style.display=s.error?'block':'none';$('err').textContent=s.error||'';
 {const cm=$('cmsg');if(!window.LightweightCharts){cm.style.display='block';cm.textContent='⚠ Chart library could not be loaded (internet / CDN blocked). Prices, signals and journal keep working – check your internet or firewall and refresh.'}
  else if(!s.chart.length){cm.style.display='block';cm.textContent=s.error?('⏳ Chart waiting for data – '+s.error):'⏳ Loading candles… the first load can take 10–30 seconds (needs at least 25 candles of '+s.tf+'-min).'}
  else cm.style.display='none'}
 if(!window.BT_ON&&s.chart_v!==cv&&s.chart.length){cv=s.chart_v;const k=x=>s.chart.filter(d=>d[x]!=null).map(d=>({time:d.t,value:d[x]}));
  cs.setData(s.chart.map(d=>({time:d.t,open:d.o,high:d.h,low:d.l,close:d.c})));ema.setData(k('ema'));bu.setData(k('bu'));bm.setData(k('bm'));bl.setData(k('bl'));vw.setData(k('vw'));
  const lb=s.chart[s.chart.length-1];lastBar={t:lb.t,d:{open:lb.o,high:lb.h,low:lb.l,close:lb.c}};showOHLC(lastBar.d,lastBar.t);
  const times=new Set(s.chart.map(d=>d.t)),G=css('--g'),R=css('--r'),TB=css('--tlb'),TS=css('--tls'),PB='#ffd600',PS='#e040fb';
  const mk=s.signals.filter(x=>times.has(x.t)&&(x.tf==null||x.tf===s.tf)).map(x=>x.strat==='PAT'
   ?(x.side==='BUY'?{time:x.t,position:'belowBar',color:PB,shape:'arrowUp',text:(x.name||'PAT')}:{time:x.t,position:'aboveBar',color:PS,shape:'arrowDown',text:(x.name||'PAT')})
   :x.strat==='TL'
   ?(x.side==='BUY'?{time:x.t,position:'belowBar',color:TB,shape:'arrowUp',text:(x.rsi!=null?'TL+RSI':'TL')+' BUY'}:{time:x.t,position:'aboveBar',color:TS,shape:'arrowDown',text:(x.rsi!=null?'TL+RSI':'TL')+' SELL'})
   :(x.side==='BUY'?{time:x.t,position:'belowBar',color:G,shape:'arrowUp',text:'BUY'}:{time:x.t,position:'aboveBar',color:R,shape:'arrowDown',text:'SELL'}));
  const tlw=s.tl||{};rs.setData(tlw.res?tlw.res.pts:[]);sp.setData(tlw.sup?tlw.sup.pts:[]);
  (tlw.pivots||[]).filter(p=>times.has(p.t)).forEach(p=>mk.push({time:p.t,position:p.k==='H'?'aboveBar':'belowBar',color:p.k==='H'?css('--c-rs'):css('--c-sp'),shape:'circle'}));
  cs.setMarkers(mk.sort((a,b)=>a.time-b.time));}
 if(!window.BT_ON&&s.live&&lastBar&&s.live.tf===s.tf&&s.live.t>lastBar.t){try{cs.update({time:s.live.t,open:s.live.o,high:s.live.h,low:s.live.l,close:s.live.c})}catch(e){}}   // running candle
 if(s.meter)drawMeter(s.meter);
 const T=s.tl;
 if(T){const L=x=>x?`₹${n(x.now)} <span style="color:var(--mut);font-weight:400">(${x.touches} touches)</span>`:'—';
  const brk=/BREAK|WAIT/.test(T.status),col=!brk?'var(--mut)':/▲/.test(T.status)?'var(--g)':'var(--r)';
  const ll=s.tl_last?`<div style="margin-top:8px;font-size:12px;color:var(--mut)">Last TL signal: <b style="color:${s.tl_last.side==='BUY'?'var(--g)':'var(--r)'}">${s.tl_last.rsi!=null?'TL+RSI':'TL'} ${s.tl_last.side}</b> ${s.tl_last.time}${s.tl_last.rsi!=null?' • RSI '+s.tl_last.rsi:''} (${s.tl_last.tf}m) • broke ${s.tl_last.line} ${s.tl_last.level}${s.tl_last.trigger?' • crossed '+s.tl_last.trigger:''}${s.tl_last.option?' → '+s.tl_last.option:''}</div>`:'';
  $('tl').innerHTML=`<table>${row('Falling resistance (lower highs)',L(T.res))}${row('Rising support (higher lows)',L(T.sup))}${row('Resistance (break level)',T.res?'₹'+n(T.res.nxt):'—')}${row('Support (break level)',T.sup?'₹'+n(T.sup.nxt):'—')}${row('TL BUY trigger (breakout candle HIGH)',T.pend&&T.pend.side==='BUY'?'₹'+n(T.pend.trigger):'—')}${row('TL SELL trigger (breakout candle LOW)',T.pend&&T.pend.side==='SELL'?'₹'+n(T.pend.trigger):'—')}${row('Status',`<span style="color:${col}">${T.status}</span>`)}</table>`+ll}
 const sg=s.signal,m=s.market||{};
 if(sg){$('badge').textContent=sg.side;$('badge').className='badge '+sg.side;$('sigtxt').innerHTML=`${sg.time} • ${sg.tf}-min • ${sg.setup==='REV'?'Trend reversal':'Bollinger+EMA+Bias'}<br>Futures ${sg.spot}<br><span style="font-size:12px">${sg.why||''}</span>`;
  $('chips').innerHTML=Object.entries(sg.conds).map(([k,v])=>`<span class="chip ${v?'ok':''}">${v?'✔':'✘'} ${k}</span>`).join('')}
 if(m.candle){const cr=(lab,col,cd)=>`<div style="margin-top:6px;font-size:12px"><b style="color:${col}">${lab}</b> `+Object.entries(cd).map(([k,v])=>`<span class="chip ${v?'ok':''}">${v?'✔':'✘'} ${k}</span>`).join(' ')+`</div>`;
  $('live').innerHTML=`<div style="color:var(--mut);font-size:12px;border-top:1px solid var(--line);padding-top:6px">Live check • candle ${m.candle}<br>Bollinger ${m.dirs} • 9 EMA ${m.ema_dir}</div>`+cr('BUY','var(--g)',m.buy)+cr('SELL','var(--r)',m.sell)}
 const t=(s.trade&&s.trade.active)?s.trade:null;
 if(!t){$('opt').innerHTML='Waiting for a signal…';$('lv').innerHTML='—'}
 if(t){const col=t.type==='CE'?'var(--g)':'var(--r)',pa=t.ltp_ts?Math.max(0,s.now-t.ltp_ts):null,
   pts=pa==null?'':` <span style="color:${t.active&&live&&pa>s.stale?'var(--r)':'var(--mut)'};font-weight:400;font-size:11px">${t.active?(pa>s.stale&&live?'⚠ stale ':'')+pa.toFixed(0)+'s ago':''}</span>`;
  const lotN=Number(t.lot),inv=lotN?Math.round(t.entry*lotN):null,up=t.pnl>=0;
  $('opt').innerHTML=`<div class="opth ${t.type}"><div class="sym">${t.symbol}</div><span class="tag">${t.type==='CE'?'🟢 CALL (CE)':'🔴 PUT (PE)'}</span><span class="tag">Strike ${t.strike}</span><span class="tag">${howOf(t)}</span>
   <div class="prem"><b>₹${n(t.ltp)}</b><span>${up?'▲':'▼'} ${t.pnl}%</span></div></div>
   <div style="font-size:11px;margin-top:4px">${pts}</div>
   <div class="itiles"><div class="it c1"><small>EXPIRY</small><b>${t.expiry}</b><small>${t.expiry_day} • Weekly</small></div><div class="it c2"><small>DAYS TO EXPIRY</small><b>${t.days_left}</b></div>
   <div class="it c3"><small>LOT SIZE</small><b>${t.lot}</b></div><div class="it c4"><small>DELTA</small><b>${n(t.delta)}</b></div>
   <div class="it c5"><small>OPEN INTEREST</small><b>${t.oi!=null?Number(t.oi).toLocaleString('en-IN'):'--'}</b></div><div class="it c6"><small>INVESTED / LOT</small><b>${inv?'₹'+inv.toLocaleString('en-IN'):'--'}</b></div></div>`;
  const span=(t.t2-t.sl)||1,pc_=v=>Math.max(0,Math.min(100,(v-t.sl)/span*100)),pos=pc_(t.ltp);
  $('lv').innerHTML=`<div class="lgrid"><div class="lt l-en"><small>ENTRY</small><b>₹${n(t.entry)}</b></div>
  <div class="lt ${up?'l-up':'l-dn'}"><small>LTP / P&amp;L</small><b>₹${n(t.ltp)} (${t.pnl}%)</b>${t.pnl_rs!=null?`<small>Net ₹${t.pnl_rs.toLocaleString('en-IN')} / lot (brokerage ₹${t.brokerage})</small>`:''}</div>
  <div class="lt l-t1"><small>TARGET 1 ${t.t1_hit?'✔ HIT':''}</small><b>₹${n(t.t1)}</b></div><div class="lt l-t2"><small>TARGET 2</small><b>₹${n(t.t2)}</b></div>
  <div class="lt l-sl"><small>${t.t1_hit?'TRAILING SL':'STOP LOSS'}</small><b>₹${n(t.sl)}</b></div><div class="lt l-hi"><small>HIGH SINCE ENTRY</small><b>₹${n(t.high)}</b></div>
  <div class="lt l-f1"><small>FUTURES T1</small><b>${n(t.fut_t1)}</b></div><div class="lt l-f2"><small>FUTURES T2</small><b>${n(t.fut_t2)}</b></div></div>
  <div style="font-size:11px;color:var(--mut);margin-top:7px;text-align:center">Targets from: ${t.basis||'—'}</div>
  <div class="gbar"><u style="left:${pc_(t.entry)}%"></u><u style="left:${pc_(t.t1)}%"></u><i style="left:${pos}%"></i></div>
  <div class="glab"><span>SL ₹${n(t.sl)}</span><span>Entry ₹${n(t.entry)}</span><span>T1 ₹${n(t.t1)}</span><span>T2 ₹${n(t.t2)}</span></div>
  <div class="stat ${t.active?'':'off'}">${t.status}</div>`}
 if(m.candle)$('mk').innerHTML=row('Bias',`<span style="color:${m.bias==='Bullish'?'var(--g)':m.bias==='Bearish'?'var(--r)':'var(--mut)'}">${m.bias}</span>`)+row('Bollinger direction',m.dirs)+row('9 EMA direction',m.ema_dir==='↑'?'↑ rising':m.ema_dir==='↓'?'↓ falling':'→ flat')+row('Volume',m.vol||'--')+row('Futures OI',m.oi)+row('PCR',m.pcr)+row('Support (max PE OI)',m.support)+row('Resistance (max CE OI)',m.resistance)+row('Candle pattern',m.pattern)+row('Hammer / Star / Hanging',m.cpat||'None')+row('9 EMA / VWAP',`${n(m.ema9)} / ${n(m.vwap)}`);
 renderJournal(s);renderHead(s);renderOption(s);
 $('log').innerHTML=s.log.slice().reverse().join('<br>');
 const v=s.voice;if(lastVoice===null)lastVoice=v.length?v[v.length-1].id:0;
 const fresh=v.filter(x=>x.id>lastVoice);fresh.forEach(x=>{lastVoice=x.id});
 const play=fresh.filter(x=>x.idx?vOn(x.idx):anyVoice()).slice(-6);          // every alert: voice + notification (also after the phone slept)
 play.forEach(x=>{speakNow(x.text);if(document.hidden||wasHidden)pgNotify(x.text)});
 if(play.length&&!document.hidden)wasHidden=false;
}
/*CX_JS*/
function openAdmin(){
  let m=document.getElementById('adminModal');
  if(!m){
    m=document.createElement('div');m.id='adminModal';
    m.style.cssText='position:fixed;inset:0;background:rgba(0,0,0,.65);display:flex;align-items:center;justify-content:center;z-index:9999';
    m.innerHTML=`<div style="background:var(--bg);border:1px solid var(--bd);border-radius:12px;padding:18px;width:min(420px,92vw);color:var(--fg)">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
        <b style="font-size:15px">⚙ Admin Panel — Samco API Keys</b>
        <button onclick="document.getElementById('adminModal').style.display='none'" style="background:none;border:none;color:var(--mut);font-size:18px;cursor:pointer">✕</button>
      </div>
      <div style="display:flex;flex-direction:column;gap:8px;font-size:13px">
        <label>Admin Password<input id="admPwd" type="password" placeholder="Enter admin password" style="width:100%;margin-top:3px;padding:7px;border-radius:6px;border:1px solid var(--bd);background:var(--bg2);color:var(--fg)"></label>
        <label>Samco API Key<input id="admKey" type="text" placeholder="Paste Samco API Key" style="width:100%;margin-top:3px;padding:7px;border-radius:6px;border:1px solid var(--bd);background:var(--bg2);color:var(--fg)"></label>
        <label>Samco API Secret<input id="admSec" type="password" placeholder="Paste Samco API Secret" style="width:100%;margin-top:3px;padding:7px;border-radius:6px;border:1px solid var(--bd);background:var(--bg2);color:var(--fg)"></label>
        <div id="admMsg" style="min-height:18px;font-size:12px;color:var(--mut)"></div>
        <button onclick="saveAdminKeys()" style="padding:8px 12px;border-radius:6px;border:none;background:var(--g);color:#fff;font-weight:600;cursor:pointer">Save API Keys</button>
      </div></div>`;
    document.body.appendChild(m);
  }
  m.style.display='flex';
}
async function saveAdminKeys(){
  const msg=document.getElementById('admMsg');
  msg.style.color='var(--mut)';msg.textContent='Saving...';
  try{
    const r=await fetch('/api/admin/keys',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({password:document.getElementById('admPwd').value,api_key:document.getElementById('admKey').value,api_secret:document.getElementById('admSec').value})});
    const d=await r.json();
    if(d.ok){msg.style.color='var(--g)';msg.textContent='✔ '+d.message;}
    else{msg.style.color='var(--r)';msg.textContent='✖ '+(d.error||'Failed');}
  }catch(e){msg.style.color='var(--r)';msg.textContent='✖ Network error';}
}
setSize(zsize);setTheme(theme);tick();setInterval(tick,1000);
</script></body></html>"""

if __name__ == "__main__":
    for X_ in INST.values():                                       # 3 threads per index: candles/signals, live quotes, running candle
        for fn in (bot_loop, quote_loop, live_candle_loop):
            threading.Thread(target=fn, args=(X_,), daemon=True).start()
    backtest_tab.install(app, get_api, _log, sys.modules[__name__])   # NEW: Back Test routes (/api/bt/*)
    equity_tab.install(app, get_api, _log)                        # NEW: Equity scanner routes + background scan
    port = int(os.environ.get("PORT", args.port))
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    url = f"http://{host}:{port}"
    print(f"Dashboard: {url}   (tabs: {', '.join(INST)})")
    if not args.no_browser and not os.environ.get("PORT"):
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    app.run(host=host, port=port, debug=False, threaded=True)
