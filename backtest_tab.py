"""
BACK TEST  (replay on the chart window)          -  backtest_tab.py  (keep in the SAME folder as nifty_dashboard.py)
=============================================================================================================
Adds a  "🧪 Back Test"  button to the chart window of every index tab (Nifty / Bank Nifty / Sensex).
  * From date + time  ->  To date + time   (1 week / 2 weeks / 1 month / 2 months presets, up to 100 days)
  * Speed combo  1x .. 10x (+20x, 50x)  -  1x = 1 candle per second
  * Press Start -> the old candles are downloaded from Samco, the SAME strategy code as the live dashboard is run
    candle by candle, and the result is replayed on the chart: candles + EMA/Bollinger/VWAP + BUY/SELL arrows +
    exit marks, with a running trade table and P&L summary under the chart.
  * Pause / Seek slider / Exit (returns the chart to LIVE).

NOTES
  - Signals come from the SAME code as the live dashboard (MAIN, REV, TL+RSI, candle patterns) with the same time windows.
  - Old Futures-OI / option-chain PCR data does not exist, so those OI conditions are skipped in the back test.
  - Each trade is shown in chart (futures) points: entry price, exit price, points gained. Worst case is assumed inside a candle.
"""
import calendar
import datetime as dt
import os
import threading
import time
import uuid

import numpy as np
import pandas as pd
from flask import jsonify, request

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(HERE, "bt_cache")       # finished days are cached here, so a 2nd run is fast
WARMUP = {5: 8, 15: 10, 60: 25, 1440: 70}   # extra calendar days loaded before "From" (indicators, volume slots, higher-timeframe bias)
MAX_DAYS = 100
WINDOW = {5: 450, 15: 300, 60: 300, 1440: 200}      # candles given to the indicators at every step (same result as the full history, much faster)
DEFAULT_DELTA = 0.40
MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

_JOBS, _LK = {}, threading.Lock()


class Cancelled(Exception):
    pass


def _r(v, nd=2):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if v != v else round(v, nd)


def _ep(ts):
    return calendar.timegm(pd.Timestamp(ts).timetuple())


# ============================ DATA ============================
def _fetch(api, bot, sym, d):
    r = api._req("GET", "/intraday/candleData", params={"exchange": bot.exchange_of(sym), "symbolName": sym,
                                                         "fromDate": f"{d} 09:15:00", "toDate": f"{d} 15:30:00"})
    rows = r.get("intradayCandleData", [])
    if not rows:
        return None
    df = pd.DataFrame(rows)
    df["dateTime"] = pd.to_datetime(df["dateTime"])
    df = df.set_index("dateTime").sort_index()
    df = df[~df.index.duplicated()]
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df[["open", "high", "low", "close", "volume"]].dropna()


def _day(api, bot, und, sticky, d):
    """1-minute candles of ONE day.  Tries the contract used the day before first (so the series does not jump between
    contracts), then this month / next month / month after.  Returns (df, symbol)."""
    cands = [sticky] if sticky else []
    for k in range(3):
        m0 = d.month - 1 + k
        s = f"{und}{(d.year + m0 // 12) % 100:02d}{MON[m0 % 12]}FUT"
        if s not in cands:
            cands.append(s)
    for sym in cands:
        p = os.path.join(CACHE_DIR, f"{sym}_{d}.pkl")
        if os.path.exists(p):
            try:
                return pd.read_pickle(p), sym
            except Exception:
                pass
        try:
            df = _fetch(api, bot, sym, d)
        except Exception:
            continue
        if df is not None and len(df):
            if d < dt.date.today():
                try:
                    os.makedirs(CACHE_DIR, exist_ok=True)
                    df.to_pickle(p)
                except Exception:
                    pass
            return df, sym
    return None, sticky


# ============================ SIMULATION ============================
def _flags(bot, rules, side):
    """MAIN / REV conditions WITHOUT the OI part (old OI data does not exist)."""
    sd = rules[side]
    cd = sd["conds"]
    v_ok = cd["Volume"] or not bot.VOL_REQUIRED
    return (cd["Bollinger"] and cd["9EMA"] and cd["Bias"] and v_ok and sd["room"]), (cd["Reversal"] and v_ok and sd["room"])


def _simulate(dash, cfg, tfdf, ends, tf, pos, strats, delta, p0, cancel, prog):
    bot = dash.bot
    W = WINDOW.get(tf, 400)
    sq, lim = bot.SQUAREOFF_TIME, cfg.get("big_candle")
    pend, prev_main, last_sig = None, {"BUY": False, "SELL": False}, {}
    st = dict(trade=None, meta=None)
    signals, trades, notes = [], [], dict(errors=0, volatile=0)
    prev = (None, None)                                   # (ts, close) of the previous candle
    intraday, carry = tf <= 15, tf >= 1440                # 5/15 min: all live time rules | 1 day: trades may be held for days

    def prem(side, f):
        m = st["meta"]
        p = m["p0"] + (1 if side == "BUY" else -1) * delta * (f - m["f0"])
        return max(0.05, round(round(p / 0.05) * 0.05, 2))

    def record(exit_ts, fut_exit):
        t, m = st["trade"], st["meta"]
        pts = round((fut_exit - m["f0"]) * (1 if m["side"] == "BUY" else -1), 2)      # chart (futures) points gained
        trades.append(dict(n=len(trades) + 1, strat=m["strat"], setup=m["setup"], why=m["why"], side=m["side"],
                           entry_t=m["entry_t"], exit_t=_ep(exit_ts), fut_entry=_r(m["f0"]), fut_exit=_r(fut_exit),
                           pts=pts,
                           t1=bool(t.t1_hit or t.near_hit), t2=bool(t.t2_hit), reason=t.exit_reason))
        st["trade"] = st["meta"] = None

    def close_now(ts, fut_px, reason):
        t, m = st["trade"], st["meta"]
        if t is None:
            return
        if t.active:
            t.force_close(prem(m["side"], fut_px), reason, voice="")
        record(ts, fut_px)

    def walk(ts, o, h, l, c):                              # worst case first: adverse extreme, then favourable extreme
        side = st["meta"]["side"]
        adv, fav = (l, h) if side == "BUY" else (h, l)
        for f in (o, adv, fav, c):
            st["trade"].update(prem(side, f))
            if not st["trade"].active:
                record(ts, f)
                return

    def open_trade(sg, px, ts, i, strat):
        side = sg["side"]
        opt = dict(symbol=f"{cfg['label']} {'CE' if side == 'BUY' else 'PE'} (sim)", ltp=p0, delta=delta)
        st["trade"] = bot.Trade(opt, px, sg.get("fut_t1"), sg.get("fut_t2"), t1_frac=sg.get("t1_frac"), fut_sl=sg.get("fut_sl"))
        st["meta"] = dict(side=side, strat=strat, setup=sg.get("setup", "TL"), why=sg.get("why", ""), f0=px, p0=p0,
                          entry_t=_ep(ts), date=ts.date(), entry_i=i)

    n = len(pos)
    for k, i in enumerate(pos):
        if cancel():
            raise Cancelled()
        if k % 8 == 0:
            prog(k / max(n, 1))
        ts = tfdf.index[i]
        end = ends[i]
        row = tfdf.iloc[i]
        o, h, l, c = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
        if (not carry) and st["trade"] is not None and ts.date() != st["meta"]["date"]:          # never carried overnight
            close_now(prev[0], prev[1], "DAY END")
        if st["trade"] is not None and st["meta"]["entry_i"] < i:
            walk(ts, o, h, l, c)
        try:
            df = bot.add_indicators(tfdf.iloc[max(0, i - W + 1):i + 1], tf)
            if len(df) < 26:
                continue
            rules = bot.setup_rules(df, 0, tf, None)
            if st["trade"] is not None:                    # the band moved -> Target 1 follows it (same as live)
                try:
                    st["trade"].retarget_t1(bot.band_targets(df, st["meta"]["side"], rules)["fut_t1"])
                except Exception:
                    pass
            vr, bias = rules["vol_ratio"], rules["bias"]
            cands = []
            # ---- MAIN / REV ----
            fl = {s: _flags(bot, rules, s) for s in ("BUY", "SELL")}
            sig = None
            for side in ("BUY", "SELL"):
                main, rev = fl[side]
                if main and not prev_main[side]:
                    sig = dict(side=side, setup="MAIN", why=f"{rules[side]['bb_why']} + 9EMA + Bias {bias}" + (f" + Volume {vr:.1f}x" if vr else ""))
                    break
                if rev:
                    sig = dict(side=side, setup="REV", why="Trend reversal pattern (band pierce + confirm candle)" + (f" + Volume {vr:.1f}x" if vr else ""))
                    break
            prev_main = {s: fl[s][0] for s in fl}
            if sig and "MAIN" in strats:
                sig.update(spot=c, candle_time=ts, **bot.band_targets(df, sig["side"], rules, setup=sig.get("setup")))
                cands.append(("MAIN", sig, c))
            # ---- TRENDLINE + RSI ----
            if "TL" in strats:
                tl = dash.trendlines(df, pend, tf)
                npd = tl.get("pend")
                if dash.TL_MIN_VOL and npd and npd.get("b_time") == df.index[-1] and vr is not None and vr < dash.TL_MIN_VOL:
                    tl["pend"] = None
                pend = tl["pend"]
                ts_ = tl["sig"]
                if ts_ and dash.TL_USE_BIAS and ((ts_["side"] == "BUY" and bias == "Bearish") or (ts_["side"] == "SELL" and bias == "Bullish")):
                    ts_ = None
                if ts_ and dash.TL_USE_RSI:
                    ok_, ri_ = dash.rsi_confirm(df, ts_["side"])
                    if ok_:
                        ts_["rsi"], ts_["why_rsi"] = ri_["now"], ri_["why"]
                    else:
                        ts_ = None
                if ts_:
                    up = ts_["side"] == "BUY"
                    px = min(max(ts_["trigger"], o), h) if up else max(min(ts_["trigger"], o), l)     # filled at the trigger (or the gap open)
                    ts_.update(setup="TL", why=f"Trendline {ts_['line']} broken, then price crossed the breakout candle {'high' if up else 'low'} {ts_['trigger']:.1f}"
                               + (f" | {ts_['why_rsi']}" if ts_.get("why_rsi") else ""), **bot.band_targets(df, ts_["side"], rules))
                    cands.append(("TL", ts_, px))
            # ---- CANDLE PATTERN (Hammer / Shooting Star / Hanging Man) ----
            if "PAT" in strats:
                cp = bot.candle_pattern(df)
                if cp:
                    name, pside = cp
                    if dash.PAT_NEED_VOLUME and not rules[pside]["conds"]["Volume"]:
                        cp = None
                if cp:
                    cands.append(("PAT", dict(side=pside, setup=name, why=f"{name.title()} candle pattern", pattern=name, spot=c,
                                              candle_time=ts, **bot.band_targets(df, pside, rules)), c))
            # ---- time windows / volatile candle (same rules as the live loop) ----
            if intraday:
                early = bot.too_early(end, tf)
                late = (not early) and (not bot.entries_allowed(end, tf))
            else:                                           # 1 hour / 1 day: no 9:30 start rule; 1 hour keeps the 2:45 PM no-new-entry rule
                early, late = False, (tf == 60 and end.time() >= bot.NO_NEW_ENTRY_TIME)
            if early:
                cands = []
            elif late:
                cands = [x for x in cands if x[0] == "MAIN"]
            if cands and lim and intraday and not early and (h - l) >= lim:
                cands = []
                notes["volatile"] += 1
            # ---- arrows + entry ----
            for strat, sg, px in cands:
                rec = dict(t=_ep(ts), side=sg["side"], strat=strat)
                if strat == "PAT":
                    rec["name"] = sg["pattern"]
                if strat == "TL":
                    rec["rsi"] = sg.get("rsi")
                if strat == "MAIN" and late:
                    continue
                signals.append(rec)
            for strat, sg, px in cands:
                pv = last_sig.get(strat)
                if pv and pv[1] == sg["side"] and ts - pv[0] < dt.timedelta(minutes=tf * bot.COOLDOWN_CANDLES):
                    continue
                if st["trade"] is not None:
                    if st["meta"]["side"] == sg["side"]:
                        continue
                    close_now(ts, c, "REVERSE SIGNAL")
                if late:
                    continue
                open_trade(sg, px, ts, i, strat)
                last_sig[strat] = (ts, sg["side"])
                break
        except Cancelled:
            raise
        except Exception:
            notes["errors"] += 1
        if (not carry) and st["trade"] is not None and end.time() >= sq:
            close_now(ts, c, "3 PM SQUARE-OFF")
        prev = (ts, c)
    if st["trade"] is not None:
        close_now(prev[0], prev[1], "END OF TEST")
    return signals, trades, notes


def _to_tf(bot, df1, tf):
    """1-minute -> 5 / 15 min (bot code), 1 hour (09:15, 10:15 ...) or 1 day candles."""
    if tf in (5, 15):
        return bot.to_timeframe(df1, tf)
    d = df1.copy()
    if d.index.time.min() >= dt.time(9, 16):                  # candles labelled by END time
        d.index = d.index - pd.Timedelta(minutes=1)
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    if tf == 60:
        return d.resample("60min", offset="15min").agg(agg).dropna(subset=["open"])
    out = d.groupby(d.index.normalize()).agg(agg)
    out.index = out.index + pd.Timedelta(hours=9, minutes=15)
    return out


def _ends(idx, tf):
    """Time at which each candle is complete (hour / day candles are cut at 15:30)."""
    cap = idx.normalize() + pd.Timedelta(hours=15, minutes=30)
    if tf == 1440:
        return cap
    e = idx + pd.Timedelta(minutes=tf)
    return e.where(e <= cap, cap)


def _candles(full, positions):
    out = []
    for i in positions:
        r = full.iloc[i]
        out.append(dict(t=_ep(full.index[i]), o=_r(r.open), h=_r(r.high), l=_r(r.low), c=_r(r.close), v=_r(r.volume, 0),
                        ema=_r(r.ema9), bu=_r(r.bb_up), bm=_r(r.bb_mid), bl=_r(r.bb_lo), vw=_r(r.vwap)))
    return out


def _run(job, get_api, dash, X, p):
    dash._TAG.v = X.key
    dash._TAG.mute = True                  # the back test must never write into the live event log / voice queue
    bot = dash.bot
    try:
        def say(pct, msg):
            job["pct"], job["msg"] = pct, msg

        def cancel():
            return job["cancel"]

        say(0.01, "Logging in to Samco…")
        api = get_api()
        d0, d1 = (p["start"] - dt.timedelta(days=WARMUP[p["tf"]])).date(), p["end"].date()
        days = [d0 + dt.timedelta(days=k) for k in range((d1 - d0).days + 1)]
        days = [d for d in days if d.weekday() < 5]
        frames, missing, used, sticky = [], [], [], None
        for k, d in enumerate(days):
            if cancel():
                raise Cancelled()
            say(0.02 + 0.45 * k / max(len(days), 1), f"Downloading {d}  ({k + 1}/{len(days)})")
            df, sym = _day(api, bot, X.cfg["underlying"], sticky, d)
            if df is None:
                missing.append(str(d))
                continue
            sticky = sym
            if sym not in used:
                used.append(sym)
            frames.append(df)
        if not frames:
            raise RuntimeError("Samco returned no candle data for this period (holiday range, or old futures candles are not available).")
        df1 = pd.concat(frames).sort_index()
        df1 = df1[~df1.index.duplicated()]
        tfdf = _to_tf(bot, df1, p["tf"])
        tfdf["oi"] = np.nan
        full = bot.add_indicators(tfdf, p["tf"])
        ends = _ends(tfdf.index, p["tf"])
        mask = (tfdf.index >= p["start"]) & (ends <= p["end"])
        pos = list(np.where(mask)[0])
        if len(pos) < 5:
            raise RuntimeError(f"Only {len(pos)} candles inside the chosen period - choose a longer / different range.")
        say(0.5, f"Running the strategy on {len(pos)} candles…")
        signals, trades, notes = _simulate(dash, X.cfg, tfdf, ends, p["tf"], pos, p["strats"], p["delta"], p["p0"], cancel,
                                           lambda f: say(0.5 + 0.48 * f, f"Running the strategy… {int(f * 100)}%"))
        warn = []
        real_missing = [m for m in missing if dt.date.fromisoformat(m) >= p["start"].date()]
        if real_missing:
            warn.append(f"No data for {len(real_missing)} day(s): {', '.join(real_missing[:8])}{' …' if len(real_missing) > 8 else ''} (holiday, or not available from Samco).")
        if len(used) > 1:
            warn.append(f"Contract changed inside the data: {' → '.join(used)} (small price jump at the roll day).")
        if notes["errors"]:
            warn.append(f"{notes['errors']} candle(s) skipped because of a calculation error.")
        job["result"] = dict(idx=X.key, tf=p["tf"], symbols=used, warnings=warn, 
                             pre=_candles(full, list(range(max(0, pos[0] - 60), pos[0]))), candles=_candles(full, pos),
                             signals=signals, trades=trades, volatile_skipped=notes["volatile"])
        job["state"], job["pct"], job["msg"] = "done", 1.0, "Done"
    except Cancelled:
        job["state"], job["msg"] = "cancelled", "Cancelled"
    except Exception as e:
        job["state"], job["error"] = "error", str(e)


# ============================ ROUTES ============================
def install(app, get_api, log, dash):
    for tf_, htf_ in ((60, 240), (1440, 7200)):               # higher-timeframe bias bins + OI look-back for the 1 hour / 1 day back test
        dash.bot.HTF_MIN.setdefault(tf_, htf_)
        dash.bot.OI_LOOKBACK.setdefault(tf_, 2)
    def _parse(d, t):
        return dt.datetime.strptime(f"{d} {t}", "%Y-%m-%d %H:%M")

    @app.route("/api/bt/run", methods=["POST"])
    def bt_run():
        b = request.get_json(force=True, silent=True) or {}
        X = dash.INST.get(str(b.get("idx", "NIFTY")).upper())
        if X is None:
            return jsonify(error="Unknown index"), 400
        try:
            start, end = _parse(b.get("from_d"), b.get("from_t") or "09:15"), _parse(b.get("to_d"), b.get("to_t") or "15:30")
        except (TypeError, ValueError):
            return jsonify(error="Please choose valid From / To date and time."), 400
        end = min(end, dt.datetime.now())
        if end <= start:
            return jsonify(error="'To' must be after 'From' (and not in the future)."), 400
        if (end - start).days > MAX_DAYS:
            return jsonify(error=f"Maximum {MAX_DAYS} days per back test."), 400
        tf = int(b.get("tf", 5) or 5)
        tf = tf if tf in (5, 15, 60, 1440) else 5
        strats = [s for s in b.get("strats", ["MAIN", "TL", "PAT"]) if s in ("MAIN", "TL", "PAT")]
        if not strats:
            return jsonify(error="Select at least one strategy."), 400
        delta, p0 = DEFAULT_DELTA, (X.cfg["min_premium"] + X.cfg["max_premium"]) / 2      # internal exit model only - not shown
        with _LK:                                                  # one back test at a time: protects the live feed's API budget
            if any(v.get("state") == "running" for v in _JOBS.values()):
                return jsonify(error="Another back test is running. Please try again in a minute."), 429
        job = dict(id=uuid.uuid4().hex[:8], state="running", pct=0.0, msg="Starting…", error=None, result=None, cancel=False, t=time.time())
        with _LK:
            for k in [k for k, v in _JOBS.items() if time.time() - v["t"] > 3600]:
                _JOBS.pop(k, None)
            _JOBS[job["id"]] = job
        threading.Thread(target=_run, daemon=True, args=(job, get_api, dash, X,
                         dict(start=start, end=end, tf=tf, strats=strats, delta=delta, p0=p0))).start()
        return jsonify(job=job["id"])

    @app.route("/api/bt/status")
    def bt_status():
        j = _JOBS.get(request.args.get("job", ""))
        if not j:
            return jsonify(state="error", error="Back test not found (server restarted?)")
        return jsonify(state=j["state"], pct=j["pct"], msg=j["msg"], error=j["error"])

    @app.route("/api/bt/result")
    def bt_result():
        j = _JOBS.get(request.args.get("job", ""))
        if not j or j["state"] != "done":
            return jsonify(error="Result not ready"), 404
        return jsonify(j["result"])

    @app.route("/api/bt/cancel", methods=["POST"])
    def bt_cancel():
        j = _JOBS.get((request.get_json(force=True, silent=True) or {}).get("job", ""))
        if j:
            j["cancel"] = True
        return jsonify(ok=True)


# ============================ FRONT-END (injected into the dashboard PAGE) ============================
CSS = r"""
#btp{display:none;margin:8px 0;padding:10px;border:1px solid var(--line);border-radius:10px;background:var(--card)}
#btp .btrow{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;margin-bottom:8px;font-size:13px}
#btp input,#btp select{background:var(--chip);color:var(--tx);border:1px solid var(--line);border-radius:6px;padding:4px 6px;font:inherit}
.btb{background:var(--chip);color:var(--tx);border:1px solid var(--line);border-radius:8px;padding:5px 12px;font-weight:700;cursor:pointer}
.btb:hover{filter:brightness(1.15)}.btb:disabled{opacity:.45;cursor:default}
.btb.go{background:linear-gradient(90deg,#26a69a,#2e7d6f);color:#fff;border-color:transparent}
.btb.on{outline:2px solid var(--g)}
#bt_msg{color:var(--mut);font-size:12px}
#bt_sum{display:flex;flex-wrap:wrap;gap:8px;margin:6px 0}
#bt_sum div{background:var(--chip);border-radius:8px;padding:5px 10px;min-width:90px}
#bt_sum small{display:block;color:var(--mut);font-size:10px;font-weight:700;letter-spacing:.04em}
#bt_warn{color:var(--y);font-size:12px;margin:4px 0}
"""
BTN = r"""<button id="bt_open" class="btb" style="margin-left:12px" title="Replay the strategy on old candles">🧪 Back Test</button>"""
HTML = r"""<div id="btp">
<div class="btrow"><b>🧪 BACK TEST</b>
<label>From <input type="date" id="bt_fd"> <input type="time" id="bt_ft" value="09:15"></label>
<label>To <input type="date" id="bt_td"> <input type="time" id="bt_tt" value="15:30"></label>
<span class="seg" id="bt_pre"><button data-d="7">1 Week</button><button data-d="14">2 Weeks</button><button data-d="30">1 Month</button><button data-d="60">2 Months</button></span></div>
<div class="btrow"><label>Timeframe <select id="bt_tf"><option value="5">5 min</option><option value="15">15 min</option><option value="60">1 hour</option><option value="1440">1 day</option></select></label>
<label>Speed <select id="bt_sp"><option value="1">1x</option><option value="2">2x</option><option value="3">3x</option><option value="4">4x</option><option value="5" selected>5x</option><option value="6">6x</option><option value="7">7x</option><option value="8">8x</option><option value="9">9x</option><option value="10">10x</option><option value="20">20x</option><option value="50">50x</option></select></label>
<label><input type="checkbox" id="bt_s1" checked> Main</label><label><input type="checkbox" id="bt_s2" checked> Trendline+RSI</label><label><input type="checkbox" id="bt_s3" checked> Candle pattern</label>
</div>
<div class="btrow"><button id="bt_go" class="btb go">▶ Start</button><button id="bt_pause" class="btb" disabled>⏸ Pause</button><button id="bt_exit" class="btb">✖ Exit back test</button>
<input type="range" id="bt_seek" min="0" max="0" value="0" style="flex:1;min-width:140px" disabled><span id="bt_msg">Choose From / To, speed, then press Start.</span></div>
<div id="bt_warn"></div><div id="bt_sum"></div>
<div class="btrow"><button id="bt_csv" class="btb" style="display:none">⬇ Trades CSV</button></div>
<div class="wrap" style="max-height:260px;overflow:auto"><table class="jt" id="bt_tbl"></table></div>
<div style="font-size:11px;color:var(--mut);margin-top:6px">Points = futures (chart) points gained per trade. Old Futures-OI / PCR data is not available, so those conditions are skipped in the back test.</div>
</div>"""
JS = r"""
const BT={res:null,job:null,k:0,timer:null,poll:null,acc:0,paused:false,markers:[],ev:[],ep:0};
window.BT_ON=false;
const btDef={NIFTY:'',BANKNIFTY:'',SENSEX:''};
function btDs(d){const p=x=>String(x).padStart(2,'0');return d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate())}
function btPreset(n){let to=new Date();if(to.getHours()<15||(to.getHours()===15&&to.getMinutes()<30)){}else{to.setHours(15,30,0,0)}
 const fr=new Date(to.getTime()-n*864e5);$('bt_td').value=btDs(to);$('bt_fd').value=btDs(fr);$('bt_ft').value='09:15';$('bt_tt').value=(to.getHours()>=15&&to.getMinutes()>=30)||to.getHours()>15?'15:30':String(to.getHours()).padStart(2,'0')+':'+String(to.getMinutes()).padStart(2,'0')}
function btT(t){return new Date(t*1000).toISOString().slice(0,16).replace('T',' ')}
function btMsg(t){$('bt_msg').textContent=t}
function btSet(a){cs.setData(a.map(d=>({time:d.t,open:d.o,high:d.h,low:d.l,close:d.c})));
 const k=x=>a.filter(d=>d[x]!=null).map(d=>({time:d.t,value:d[x]}));ema.setData(k('ema'));bu.setData(k('bu'));bm.setData(k('bm'));bl.setData(k('bl'));vw.setData(k('vw'))}
function btEvents(res){const G=css('--g'),R=css('--r'),TB=css('--tlb'),TS=css('--tls'),ev=[];
 res.signals.forEach(x=>{const b=x.side==='BUY';
  if(x.strat==='PAT')ev.push(b?{time:x.t,position:'belowBar',color:'#ffd600',shape:'arrowUp',text:x.name||'PAT'}:{time:x.t,position:'aboveBar',color:'#e040fb',shape:'arrowDown',text:x.name||'PAT'});
  else if(x.strat==='TL')ev.push(b?{time:x.t,position:'belowBar',color:TB,shape:'arrowUp',text:'TL BUY'}:{time:x.t,position:'aboveBar',color:TS,shape:'arrowDown',text:'TL SELL'});
  else ev.push(b?{time:x.t,position:'belowBar',color:G,shape:'arrowUp',text:'BUY'}:{time:x.t,position:'aboveBar',color:R,shape:'arrowDown',text:'SELL'})});
 res.trades.forEach(t=>{const w=t.pts>0;ev.push({time:t.exit_t,position:t.side==='BUY'?'aboveBar':'belowBar',color:w?G:R,shape:'circle',text:'EXIT '+(t.pts>0?'+':'')+t.pts.toFixed(1)})});
 return ev.sort((a,b)=>a.time-b.time)}
function btStats(L){const n=L.length;if(!n)return null;const w=L.filter(x=>x.pts>0),l=L.filter(x=>x.pts<=0),sum=a=>a.reduce((s,x)=>s+x.pts,0);
 let cum=0,pk=0,dd=0;L.forEach(x=>{cum+=x.pts;pk=Math.max(pk,cum);dd=Math.max(dd,pk-cum)});
 const gw=sum(w),gl=-sum(l);return{n,w:w.length,l:l.length,wr:w.length/n*100,pts:sum(L),aw:w.length?gw/w.length:0,al:l.length?gl/l.length:0,pf:gl>0?gw/gl:(gw>0?Infinity:0),dd,best:Math.max(...L.map(x=>x.pts)),worst:Math.min(...L.map(x=>x.pts))}}
function btRender(){const R=BT.res;if(!R)return;const cur=BT.k>0?R.candles[BT.k-1].t:0;
 const closed=R.trades.filter(t=>t.exit_t<=cur),run=R.trades.filter(t=>t.entry_t<=cur&&t.exit_t>cur);const S=btStats(closed);
 const c=v=>v>=0?'var(--g)':'var(--r)',box=(a,b,col)=>`<div><small>${a}</small><b${col?` style="color:${col}"`:''}>${b}</b></div>`;
 $('bt_sum').innerHTML=S?box('TRADES',S.n+(run.length?' (+1 running)':''))+box('WIN %',S.wr.toFixed(0)+'%  ('+S.w+'W / '+S.l+'L)',S.wr>=50?'var(--g)':'var(--r)')
  +box('NET POINTS',(S.pts>=0?'+':'')+S.pts.toFixed(1),c(S.pts))+box('AVG WIN / LOSS','+'+S.aw.toFixed(1)+' / -'+S.al.toFixed(1))
  +box('PROFIT FACTOR',S.pf===Infinity?'∞':S.pf.toFixed(2))+box('MAX DRAWDOWN','-'+S.dd.toFixed(1)+' pts','var(--r)')+box('BEST / WORST',S.best.toFixed(1)+' / '+S.worst.toFixed(1)):(run.length?box('TRADES','1 running'):'');
 const rows=closed.slice(-250).reverse().map(t=>`<tr><td>${t.n}</td><td>${t.strat}${t.strat==='MAIN'?' '+t.setup:''}</td><td style="color:${t.side==='BUY'?'var(--g)':'var(--r)'}">${t.side}</td><td>${btT(t.entry_t)}</td><td>${t.fut_entry}</td><td>${btT(t.exit_t)}</td><td>${t.fut_exit}</td><td style="color:${c(t.pts)};font-weight:700">${t.pts>=0?'+':''}${t.pts.toFixed(1)}</td><td>${t.t2?'T2':t.t1?'T1+':''} ${t.reason}</td></tr>`);
 const runr=run.map(t=>`<tr><td>${t.n}</td><td>${t.strat}</td><td>${t.side}</td><td>${btT(t.entry_t)}</td><td>${t.fut_entry}</td><td colspan="4" style="color:var(--y)">RUNNING…</td></tr>`);
 $('bt_tbl').innerHTML='<tr><th>#</th><th>Strategy</th><th>Side</th><th>Entry time</th><th>Entry</th><th>Exit time</th><th>Exit</th><th>Points</th><th>Exit reason</th></tr>'+runr.join('')+rows.join('');
 $('bt_csv').style.display=R.trades.length?'':'none'}
function btFeed(n){const R=BT.res;let ch=false;
 for(let j=0;j<n;j++){if(BT.k>=R.candles.length){btFinish();break}
  const d=R.candles[BT.k++];cs.update({time:d.t,open:d.o,high:d.h,low:d.l,close:d.c});
  if(d.ema!=null)ema.update({time:d.t,value:d.ema});if(d.bu!=null)bu.update({time:d.t,value:d.bu});if(d.bm!=null)bm.update({time:d.t,value:d.bm});if(d.bl!=null)bl.update({time:d.t,value:d.bl});if(d.vw!=null)vw.update({time:d.t,value:d.vw});
  while(BT.ep<BT.ev.length&&BT.ev[BT.ep].time<=d.t){BT.markers.push(BT.ev[BT.ep++]);ch=true}
  showOHLC({open:d.o,high:d.h,low:d.l,close:d.c},d.t)}
 if(ch)cs.setMarkers(BT.markers.slice());
 $('bt_seek').value=BT.k;btMsg((BT.paused?'⏸ ':'▶ ')+BT.k+' / '+R.candles.length+' candles • '+(BT.k?btT(R.candles[BT.k-1].t):''));btRender()}
function btFinish(){BT.paused=true;$('bt_pause').textContent='⏸ Pause';$('bt_pause').disabled=true;btMsg('✔ Back test finished • '+BT.res.candles.length+' candles • drag the slider to review')}
function btTick(){if(!BT.res||BT.paused||BT.k>=BT.res.candles.length)return;BT.acc+=Number($('bt_sp').value)*0.1;const n=Math.floor(BT.acc);if(n<1)return;BT.acc-=n;btFeed(n)}
function btSeek(v){const R=BT.res;if(!R)return;v=Math.max(0,Math.min(R.candles.length,v));
 btSet(R.pre.concat(R.candles.slice(0,v)));BT.k=v;BT.markers=[];BT.ep=0;const cur=v?R.candles[v-1].t:0;
 while(BT.ep<BT.ev.length&&BT.ev[BT.ep].time<=cur)BT.markers.push(BT.ev[BT.ep++]);cs.setMarkers(BT.markers.slice());
 btMsg('⏸ '+v+' / '+R.candles.length+' candles • '+(v?btT(R.candles[v-1].t):''));btRender()}
function btLoad(R){BT.res=R;BT.ev=btEvents(R);BT.ep=0;BT.markers=[];BT.k=0;BT.acc=0;BT.paused=false;window.BT_ON=true;
 rs.setData([]);sp.setData([]);cs.setMarkers([]);btSet(R.pre);
 $('bt_seek').max=R.candles.length;$('bt_seek').value=0;$('bt_seek').disabled=false;$('bt_pause').disabled=false;$('bt_pause').textContent='⏸ Pause';
 $('bt_warn').innerHTML=(R.warnings||[]).map(w=>'⚠ '+w).join('<br>')+(R.volatile_skipped?`<br>ℹ ${R.volatile_skipped} signal(s) skipped on highly volatile candles`:'');
 clearInterval(BT.timer);BT.timer=setInterval(btTick,100);btRender();btMsg('▶ replay started • '+({5:'5 min',15:'15 min',60:'1 hour',1440:'1 day'}[R.tf])+' candles • '+R.symbols.join(' → '))}
function btExit(){clearInterval(BT.timer);clearInterval(BT.poll);if(BT.job&&BT.running){try{fetch('/api/bt/cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({job:BT.job})})}catch(e){}}
 BT.running=false;BT.res=null;BT.job=null;if(window.BT_ON){window.BT_ON=false;cs.setMarkers([]);cv=-1}
 $('bt_go').disabled=false;$('bt_pause').disabled=true;$('bt_seek').disabled=true;$('bt_sum').innerHTML='';$('bt_tbl').innerHTML='';$('bt_warn').innerHTML='';$('bt_csv').style.display='none';btMsg('Choose From / To, speed, then press Start.')}
async function btStart(){
 if(!$('bt_fd').value||!$('bt_td').value){btMsg('⚠ Choose the From and To dates');return}
 btExit();const strats=[$('bt_s1').checked&&'MAIN',$('bt_s2').checked&&'TL',$('bt_s3').checked&&'PAT'].filter(Boolean);
 $('bt_go').disabled=true;btMsg('Starting…');BT.running=true;
 let r;try{r=await (await fetch('/api/bt/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({idx:idx,tf:Number($('bt_tf').value)||5,from_d:$('bt_fd').value,from_t:$('bt_ft').value,to_d:$('bt_td').value,to_t:$('bt_tt').value,strats:strats})})).json()}catch(e){r={error:'Server not reachable'}}
 if(r.error){$('bt_go').disabled=false;BT.running=false;btMsg('⚠ '+r.error);return}
 BT.job=r.job;const myIdx=idx;
 BT.poll=setInterval(async()=>{let s;try{s=await (await fetch('/api/bt/status?job='+BT.job)).json()}catch(e){return}
  if(s.state==='running'){btMsg('⏳ '+s.msg+'  ('+Math.round(s.pct*100)+'%)');return}
  clearInterval(BT.poll);BT.running=false;$('bt_go').disabled=false;
  if(s.state!=='done'){btMsg('⚠ '+(s.error||s.msg||'Back test failed'));return}
  if(myIdx!==idx){btMsg('Index tab changed - back test discarded');return}
  let R;try{R=await (await fetch('/api/bt/result?job='+BT.job)).json()}catch(e){btMsg('⚠ Could not load the result');return}
  btLoad(R)},700)}
$('bt_open').onclick=()=>{const p=$('btp'),show=p.style.display!=='block';p.style.display=show?'block':'none';$('bt_open').classList.toggle('on',show);if(show&&!$('bt_td').value){btPreset(30);$('bt_tf').value=$('tf').value||'5'}if(!show)btExit()};
$('bt_pre').querySelectorAll('button').forEach(b=>b.onclick=()=>btPreset(Number(b.dataset.d)));
$('bt_go').onclick=btStart;$('bt_exit').onclick=()=>{btExit();$('btp').style.display='none';$('bt_open').classList.remove('on')};
$('bt_pause').onclick=()=>{if(!BT.res)return;BT.paused=!BT.paused;$('bt_pause').textContent=BT.paused?'▶ Resume':'⏸ Pause';btMsg((BT.paused?'⏸ ':'▶ ')+BT.k+' / '+BT.res.candles.length+' candles')};
$('bt_seek').oninput=e=>{if(!BT.res)return;BT.paused=true;$('bt_pause').textContent='▶ Resume';$('bt_pause').disabled=false;btSeek(Number(e.target.value))};
$('bt_csv').onclick=()=>{const R=BT.res;if(!R)return;const h=['n','strategy','setup','side','entry_time','exit_time','fut_entry','fut_exit','points','t1','t2','reason','why'];
 const q=v=>'"'+String(v==null?'':v).replace(/"/g,'""')+'"';const rows=R.trades.map(t=>[t.n,t.strat,t.setup,t.side,btT(t.entry_t),btT(t.exit_t),t.fut_entry,t.fut_exit,t.pts,t.t1,t.t2,t.reason,t.why].map(q).join(','));
 const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([h.join(',')+'\n'+rows.join('\n')],{type:'text/csv'}));a.download='backtest_'+R.idx+'.csv';a.click()};
"""
