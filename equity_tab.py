"""
EQUITY BREAKOUT SCANNER TAB  (plugs into nifty_dashboard.py)
==============================================================
Scans NSE cash stocks with the 4 breakout filters (all must pass):
  1. Daily Close * 1.05  >  Max(200, Daily High)            -> close within ~5% of the 200-day high
  2. Max(30, Daily High) <= 30 days ago Max(8, Daily High)   -> tight base, no new high above the high of 30 days ago
  3. Daily Volume        >  SMA(Daily Volume, 50)            -> volume above its 50-day average
  4. Daily Close         >  90

Then RANKS the passed stocks (LIQUIDITY first, then VOLUME, then PRICE position) and shows the TOP 10.
Click a stock -> its daily chart (candles + 200-day high + volume + 50-day volume average) loads on the right.

Files : ind_nifty500list.csv (NSE's Nifty 500 file - if present it is used as the stock universe)\n        equity_symbols.txt  (optional, one NSE symbol per line - your own universe; else the built-in list is used)
        equity_cache.json   (last scan result, so the tab is filled instantly on restart)
"""
import datetime as dt
import json
import os
import threading
import time

import numpy as np
import pandas as pd
from flask import jsonify, request

# ============================ SETTINGS ============================
HERE = os.path.dirname(os.path.abspath(__file__))
SYMBOLS_FILE = os.path.join(HERE, "equity_symbols.txt")
CACHE_FILE = os.path.join(HERE, "equity_cache.json")
HIST_DAYS = 420           # calendar days of daily candles requested (~290 trading days; filters need >= 240)
MIN_BARS = 240
TOP_N = 10
MIN_TURNOVER_CR = 10.0    # LIQUIDITY FLOOR: 50-day average traded value must be >= Rs 10 crore / day
MIN_AVG_VOL = 100000      # and 50-day average volume >= 1 lakh shares
AUTO_RESCAN_MIN = 30      # re-scan automatically this often (minutes) while the dashboard runs; 0 = only on button
# Samco equity symbol: tried as  SYMBOL-EQ  first, then  SYMBOL  (the working form is remembered)
DEFAULT_SYMBOLS = """RELIANCE TCS HDFCBANK INFY ICICIBANK HINDUNILVR ITC SBIN BHARTIARTL KOTAKBANK LT AXISBANK ASIANPAINT MARUTI
SUNPHARMA TITAN BAJFINANCE HCLTECH ULTRACEMCO WIPRO NESTLEIND ONGC NTPC POWERGRID M&M TATAMOTORS TATASTEEL JSWSTEEL ADANIENT
ADANIPORTS COALINDIA BAJAJFINSV TECHM INDUSINDBK HINDALCO GRASIM DRREDDY CIPLA EICHERMOT APOLLOHOSP BRITANNIA DIVISLAB HEROMOTOCO
BPCL SBILIFE HDFCLIFE TATACONSUM SHRIRAMFIN BAJAJ-AUTO TRENT BEL HAL IRCTC DLF PNB BANKBARODA CANBK UNIONBANK IDFCFIRSTB FEDERALBNK
AUBANK BANDHANBNK YESBANK RECLTD PFC IRFC NHPC SJVN TATAPOWER ADANIGREEN ADANIPOWER JINDALSTEL SAIL NMDC VEDL NATIONALUM
GAIL IOC HINDPETRO OIL PETRONET MGL IGL GUJGASLTD CHOLAFIN MUTHOOTFIN MANAPPURAM LICHSGFIN PIIND UPL SRF DEEPAKNTR PIDILITIND
BERGEPAINT HAVELLS POLYCAB VOLTAS BLUESTARCO CROMPTON DIXON KAYNES AMBUJACEM ACC SHREECEM DALBHARAT RAMCOCEM JKCEMENT
ZOMATO NYKAA PAYTM POLICYBZR DELHIVERY INDHOTEL JUBLFOOD DMART PAGEIND COLPAL DABUR MARICO GODREJCP UBL MCDOWELL-N VBL
LUPIN AUROPHARMA TORNTPHARM ZYDUSLIFE ALKEM BIOCON GLENMARK LAURUSLABS MAXHEALTH FORTIS LALPATHLAB
MPHASIS COFORGE PERSISTENT LTIM LTTS OFSS TATAELXSI KPITTECH CYIENT
ASHOKLEY TVSMOTOR BAJAJHLDNG BOSCHLTD MOTHERSON BHARATFORG BALKRISIND APOLLOTYRE MRF CEATLTD EXIDEIND
INDIGO IDEA TATACOMM CUMMINSIND SIEMENS ABB BHEL HONAUT THERMAX CGPOWER SUZLON RVNL IRB NBCC
GMRAIRPORT CONCOR MAZDOCK COCHINSHIP BDL SOLARINDS OBEROIRLTY GODREJPROP PRESTIGE LODHA PHOENIXLTD""".split()

_STATE = dict(running=False, done=0, total=0, started=0, finished=0, error="", passed=0, scanned=0, top=[], msg="")
_CHARTS = {}               # symbol -> candle list (last scan)
_LOCK = threading.RLock()
_SUFFIX = [None]           # remembers whether Samco wants "-EQ"


# ============================ DATA ============================
def universe():
    # 1) NSE's own Nifty 500 file (download "Nifty 500" CSV from niftyindices.com, keep its name ind_nifty500list.csv)
    f500 = os.path.join(HERE, "ind_nifty500list.csv")
    if os.path.exists(f500):
        try:
            d = pd.read_csv(f500)
            col = next(c for c in d.columns if c.strip().lower() == "symbol")
            s = [str(x).strip().upper() for x in d[col].dropna() if str(x).strip()]
            if s:
                return list(dict.fromkeys(s))
        except Exception:
            pass
    if os.path.exists(SYMBOLS_FILE):
        try:
            s = [x.strip().upper() for x in open(SYMBOLS_FILE, encoding="utf-8").read().replace(",", "\n").split() if x.strip()]
            if s:
                return list(dict.fromkeys(s))
        except Exception:
            pass
    return list(dict.fromkeys(DEFAULT_SYMBOLS))


def _parse_candles(d):
    rows = None
    for k, v in (d or {}).items():
        if isinstance(v, list) and v and isinstance(v[0], dict):
            rows = v
            break
    if not rows:
        return None
    df = pd.DataFrame(rows)
    tcol = next((c for c in ("date", "dateTime", "datetime", "time") if c in df.columns), None)
    if tcol is None:
        return None
    df["t"] = pd.to_datetime(df[tcol], errors="coerce")
    for c in ("open", "high", "low", "close", "volume"):
        if c not in df.columns:
            return None
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["t", "close"]).set_index("t").sort_index()
    df = df[~df.index.duplicated()]
    df.index = df.index.normalize()
    return df[["open", "high", "low", "close", "volume"]].dropna()


def fetch_daily(api, sym):
    """Daily candles of one NSE stock from Samco (/history/candleData)."""
    now = dt.datetime.now()
    prm = {"fromDate": (now - dt.timedelta(days=HIST_DAYS)).strftime("%Y-%m-%d"), "toDate": now.strftime("%Y-%m-%d"), "exchange": "NSE"}
    forms = [sym + "-EQ", sym] if _SUFFIX[0] in (None, True) else [sym, sym + "-EQ"]
    last = None
    for i, name in enumerate(forms):
        try:
            d = api._req("GET", "/history/candleData", params=dict(prm, symbolName=name))
            df = _parse_candles(d)
            if df is not None and len(df):
                _SUFFIX[0] = name.endswith("-EQ")
                return df
        except Exception as e:      # wrong symbol form / no data -> try the other form
            last = e
    raise RuntimeError(f"{sym}: {last or 'no data'}")


# ============================ THE 4 BREAKOUT FILTERS ============================
def evaluate(df):
    """Returns dict of metrics + filter results, or None if not enough history."""
    if df is None or len(df) < MIN_BARS:
        return None
    c, h, v = df["close"], df["high"], df["volume"]
    close, vol = float(c.iloc[-1]), float(v.iloc[-1])
    max200 = float(h.rolling(200).max().iloc[-1])
    max30 = float(h.rolling(30).max().iloc[-1])
    ref8 = float(h.rolling(8).max().shift(30).iloc[-1])           # "30 days ago Max(8, High)"
    sma50v = float(v.rolling(50).mean().iloc[-1])
    f1, f2 = close * 1.05 > max200, max30 <= ref8
    f3, f4 = vol > sma50v, close > 90
    prior200 = float(h.iloc[-201:-1].max())                        # the 200-day high BEFORE today = breakout trigger
    turnover_cr = sma50v * close / 1e7
    return dict(close=close, vol=vol, sma50v=sma50v, vol_x=vol / sma50v if sma50v else 0, max200=max200, max30=max30, ref8=ref8,
                trigger=prior200, dist=(prior200 / close - 1) * 100, turnover_cr=turnover_cr,
                f1=bool(f1), f2=bool(f2), f3=bool(f3), f4=bool(f4), ok=bool(f1 and f2 and f3 and f4),
                chg=(close / float(c.iloc[-2]) - 1) * 100 if len(c) > 1 else 0.0)


def score(m):
    """0-100.  LIQUIDITY 40  +  VOLUME 30  +  PRICE position 20  +  BASE tightness 10."""
    liq = min(1.0, max(0.0, np.log10(max(m["turnover_cr"], 1e-3) / MIN_TURNOVER_CR) / np.log10(20)))    # 10 cr -> 0, 200 cr+ -> 1
    volp = min(1.0, max(0.0, (m["vol_x"] - 1.0) / 2.0))                                                  # 1x -> 0, 3x+ -> 1
    pricep = 1.0 if m["close"] > m["trigger"] else max(0.0, 1 - max(m["dist"], 0) / 5.0)                 # at / above trigger -> 1, 5% below -> 0
    slack = (m["ref8"] - m["max30"]) / m["ref8"] * 100 if m["ref8"] else 0
    base = min(1.0, max(0.0, 1 - slack / 10.0))                                                          # barely under the old high = tight
    return round(40 * liq + 30 * volp + 20 * pricep + 10 * base, 1)


def status_of(m):
    if m["close"] > m["trigger"]:
        return "BREAKOUT"          # closed above the previous 200-day high = breakout INITIATED
    if m["dist"] <= 1.5:
        return "AT TRIGGER"        # within 1.5% below it
    return "WATCH"


def candles_out(df):
    d = df.tail(260)
    h200 = df["high"].rolling(200).max().shift(1).reindex(d.index)
    sv = df["volume"].rolling(50).mean().reindex(d.index)
    out = []
    for ts, r in d.iterrows():
        out.append(dict(t=ts.strftime("%Y-%m-%d"), o=round(float(r.open), 2), h=round(float(r.high), 2), l=round(float(r.low), 2),
                        c=round(float(r.close), 2), v=int(r.volume), h200=None if pd.isna(h200[ts]) else round(float(h200[ts]), 2),
                        sv=None if pd.isna(sv[ts]) else int(sv[ts])))
    return out


# ============================ SCAN ============================
def scan(get_api, log=print):
    with _LOCK:
        if _STATE["running"]:
            return
        syms = universe()
        _STATE.update(running=True, done=0, total=len(syms), started=time.time(), error="", msg="Scanning…")
    found, charts, n_ok = [], {}, 0
    try:
        api = get_api()
        for i, s in enumerate(syms, 1):
            try:
                df = fetch_daily(api, s)
                m = evaluate(df)
                if m:
                    n_ok += 1
                    if m["ok"] and m["turnover_cr"] >= MIN_TURNOVER_CR and m["sma50v"] >= MIN_AVG_VOL:
                        m.update(symbol=s, score=score(m), status=status_of(m))
                        found.append(m)
                        charts[s] = candles_out(df)
            except Exception as e:
                log(f"[equity] {e}")
            with _LOCK:
                _STATE["done"] = i
        found.sort(key=lambda x: (x["score"], x["turnover_cr"]), reverse=True)
        top = found[:TOP_N]
        res = dict(updated=dt.datetime.now().strftime("%d-%b %H:%M"), scanned=n_ok, passed=len(found), top=[_row(x) for x in top])
        with _LOCK:
            _CHARTS.clear()
            _CHARTS.update({x["symbol"]: charts[x["symbol"]] for x in top})
            _STATE.update(finished=time.time(), scanned=n_ok, passed=len(found), top=res["top"], msg=f"Updated {res['updated']}")
        try:
            json.dump(dict(res, charts=_CHARTS), open(CACHE_FILE, "w", encoding="utf-8"))
        except Exception:
            pass
        if n_ok == 0:
            raise RuntimeError("No stock data came back from Samco (check symbol format / login / market-data permission).")
    except Exception as e:
        with _LOCK:
            _STATE["error"] = str(e)
        log(f"[equity] scan failed: {e}")
    finally:
        with _LOCK:
            _STATE["running"] = False


def _row(x):
    r = {k: (round(x[k], 2) if isinstance(x[k], float) else x[k]) for k in
         ("symbol", "close", "chg", "vol", "vol_x", "turnover_cr", "trigger", "dist", "max200", "score", "status")}
    r["vol"] = int(x["vol"])
    return r


def load_cache():
    try:
        d = json.load(open(CACHE_FILE, encoding="utf-8"))
        with _LOCK:
            _CHARTS.update(d.get("charts", {}))
            _STATE.update(top=d.get("top", []), scanned=d.get("scanned", 0), passed=d.get("passed", 0), msg="Cached " + d.get("updated", ""))
    except Exception:
        pass


def install(app, get_api, log=print):
    load_cache()

    @app.route("/api/cx/state")
    def cx_state():
        with _LOCK:
            return jsonify(dict(_STATE, now=time.time(), min_turnover=MIN_TURNOVER_CR))

    @app.route("/api/cx/scan", methods=["POST"])
    def cx_scan():
        with _LOCK:                                                # manual re-scan at most once per 10 minutes (protects the API)
            if _STATE["running"] or (time.time() - _STATE["finished"]) < 600:
                return jsonify(ok=False, msg="Scan ran recently - please wait.")
        threading.Thread(target=scan, args=(get_api, log), daemon=True).start()
        return jsonify(ok=True)

    @app.route("/api/cx/chart")
    def cx_chart():
        with _LOCK:
            return jsonify(dict(symbol=request.args.get("sym", ""), candles=_CHARTS.get(request.args.get("sym", ""), [])))

    def _auto():
        time.sleep(8)
        while True:
            with _LOCK:
                stale = (time.time() - _STATE["finished"]) > AUTO_RESCAN_MIN * 60 if AUTO_RESCAN_MIN else not _STATE["finished"]
            if stale and not _STATE["running"]:
                try:
                    scan(get_api, log)
                except Exception:
                    pass
            time.sleep(30)

    threading.Thread(target=_auto, daemon=True).start()


# ============================ FRONT-END (injected into the dashboard PAGE) ============================
CSS = r"""
#cx{display:none;padding:12px}.cxg{display:grid;grid-template-columns:minmax(0,.95fr) minmax(0,1.25fr);gap:12px}@media(max-width:1000px){.cxg{grid-template-columns:1fr}}
.cxt{width:100%;font-size:12.5px}.cxt th{text-align:left;color:var(--mut);font-weight:600;padding:6px 6px;border-bottom:1px solid var(--line);white-space:nowrap}
.cxt td{padding:7px 6px;border-bottom:1px solid var(--line);text-align:left;font-weight:500;white-space:nowrap}.cxt td:last-child{text-align:left}
.cxt tr.cr{cursor:pointer}.cxt tr.cr:hover{background:var(--chip)}.cxt tr.sel{background:var(--wbg)}
.st{font-size:11px;font-weight:700;padding:2px 7px;border-radius:5px}.st.BREAKOUT{background:var(--gbg);color:var(--g)}.st.ATTRIGGER{background:var(--wbg);color:var(--y)}.st.WATCH{background:var(--chip);color:var(--mut)}
#cxchart{width:100%;height:420px}.cxf{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 10px}
"""

HTML = r"""<div id="cx">
<div class="card" style="margin-bottom:12px"><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap"><h3 style="margin:0;margin-right:auto">📊 Equity Breakout Scanner – NSE cash stocks (daily)</h3>
<span id="cxmsg" class="pill">--</span><button id="cxscan">🔄 Scan now</button></div>
<div class="cxf"><span class="chip ok">① Close × 1.05 &gt; 200-day High</span><span class="chip ok">② 30-day High ≤ High of 30 days ago (8-day max)</span><span class="chip ok">③ Volume &gt; 50-day avg volume</span><span class="chip ok">④ Close &gt; 90</span>
<span class="chip">Ranking: Liquidity 40 • Volume 30 • Price 20 • Base 10</span></div><div id="cxbar" style="display:none;height:6px;background:var(--trk);border-radius:4px"><i id="cxbari" style="display:block;height:6px;width:0;background:var(--g);border-radius:4px"></i></div></div>
<div class="cxg"><div class="card"><h3 id="cxh">Top 10 potential breakouts</h3><div class="wrap" style="max-height:560px"><table class="cxt" id="cxt"></table></div>
<div style="font-size:11px;color:var(--mut);margin-top:8px">BREAKOUT = today's close is above the previous 200-day high (initiated) • AT TRIGGER = within 1.5% below it • WATCH = 1.5–5% below. Only stocks with enough turnover (liquidity floor) are listed.</div></div>
<div class="card"><div class="legend" style="display:flex;flex-wrap:wrap;gap:2px 12px;align-items:center"><b id="cxname">Select a stock</b><b style="color:var(--c-rs)">┄ 200-day high (trigger)</b><b style="color:var(--c-bb)">▮ Volume</b><b style="color:var(--c-ema)">— 50-day avg volume</b><span id="cxohlc" style="margin-left:auto;font-size:12px"></span></div><div id="cxchart"></div></div></div></div>"""

JS = r"""
let cxOn=false,cxSel='',cxChart=null,cxC,cxH,cxV,cxS,cxTop=[],cxLoaded='';
function cxMake(){if(cxChart||!window.LightweightCharts)return;const el=$('cxchart');
 cxChart=LightweightCharts.createChart(el,{width:el.clientWidth,height:el.clientHeight,layout:{background:{color:css('--card')},textColor:css('--ax')},grid:{vertLines:{color:css('--grid')},horzLines:{color:css('--grid')}},timeScale:{borderColor:css('--line')},rightPriceScale:{borderColor:css('--line')}});
 cxC=cxChart.addCandlestickSeries({upColor:css('--g'),downColor:css('--r'),borderVisible:false,wickUpColor:css('--g'),wickDownColor:css('--r')});
 cxH=cxChart.addLineSeries({color:css('--c-rs'),lineWidth:2,lineStyle:2,priceLineVisible:false,lastValueVisible:true,title:'200D High'});
 cxV=cxChart.addHistogramSeries({priceFormat:{type:'volume'},priceScaleId:'vol',color:css('--c-bb')});cxChart.priceScale('vol').applyOptions({scaleMargins:{top:.8,bottom:0}});
 cxS=cxChart.addLineSeries({color:css('--c-ema'),lineWidth:1,priceScaleId:'vol',priceLineVisible:false,lastValueVisible:false});
 new ResizeObserver(()=>cxChart.applyOptions({width:el.clientWidth,height:el.clientHeight})).observe(el);
 cxChart.subscribeCrosshairMove(p=>{const d=p.time&&p.seriesData?p.seriesData.get(cxC):null;$('cxohlc').textContent=d?`${p.time}  O ${d.open}  H ${d.high}  L ${d.low}  C ${d.close}`:''})}
async function cxLoadChart(sym){cxSel=sym;cxRows();cxMake();$('cxname').textContent=sym+' – daily';
 let d;try{d=await (await fetch('/api/cx/chart?sym='+encodeURIComponent(sym))).json()}catch(e){return}
 if(cxSel!==sym||!d.candles||!d.candles.length||!cxChart)return;const C=d.candles,up=css('--g'),dn=css('--r');
 cxC.setData(C.map(x=>({time:x.t,open:x.o,high:x.h,low:x.l,close:x.c})));
 cxH.setData(C.filter(x=>x.h200!=null).map(x=>({time:x.t,value:x.h200})));
 cxV.setData(C.map(x=>({time:x.t,value:x.v,color:(x.c>=x.o?up:dn)+'88'})));
 cxS.setData(C.filter(x=>x.sv!=null).map(x=>({time:x.t,value:x.sv})));cxChart.timeScale().fitContent();cxLoaded=sym}
const cxN=(v,d=2)=>v==null?'--':Number(v).toLocaleString('en-IN',{minimumFractionDigits:d,maximumFractionDigits:d});
function cxRows(){const T=cxTop;$('cxt').innerHTML=T.length?'<tr><th>#</th><th>Stock</th><th>Status</th><th>Score</th><th>Close</th><th>Chg%</th><th>Vol ×avg</th><th>Turnover ₹Cr</th><th>Trigger</th><th>To trigger</th></tr>'+
 T.map((r,i)=>`<tr class="cr ${r.symbol===cxSel?'sel':''}" data-s="${r.symbol}"><td>${i+1}</td><td><b>${r.symbol}</b></td><td><span class="st ${r.status.replace(' ','')}">${r.status}</span></td><td><b>${r.score}</b></td><td>${cxN(r.close)}</td><td style="color:${r.chg>=0?'var(--g)':'var(--r)'}">${r.chg>=0?'+':''}${cxN(r.chg)}</td><td>${cxN(r.vol_x,1)}×</td><td>${cxN(r.turnover_cr,1)}</td><td>${cxN(r.trigger)}</td><td>${r.dist<=0?'above':cxN(r.dist,1)+'%'}</td></tr>`).join(''):'<tr><td style="color:var(--mut);padding:14px 4px">No stock passes all filters yet — press “Scan now” (first scan takes ~1 minute).</td></tr>'}
$('cxt').onclick=e=>{const tr=e.target.closest?e.target.closest('tr.cr'):null;if(tr)cxLoadChart(tr.dataset.s)};
async function cxTick(){if(!cxOn)return;let s;try{s=await (await fetch('/api/cx/state')).json()}catch(e){return}
 const same=JSON.stringify(s.top)===JSON.stringify(cxTop);cxTop=s.top||[];if(!same)cxRows();
 const run=s.running;$('cxbar').style.display=run?'block':'none';if(run)$('cxbari').style.width=(s.total?100*s.done/s.total:0)+'%';
 $('cxmsg').textContent=s.error?('⚠ '+s.error):run?`Scanning ${s.done}/${s.total}…`:`${s.msg||'--'} • scanned ${s.scanned} • passed all filters ${s.passed}`;$('cxmsg').className='pill '+(s.error?'closed':run?'':'open');
 $('cxscan').disabled=run;$('cxh').textContent='Top '+cxTop.length+' potential breakouts (liquidity ≥ ₹'+s.min_turnover+' Cr/day)';
 if(cxTop.length&&(!cxSel||!cxTop.some(r=>r.symbol===cxSel)))cxLoadChart(cxTop[0].symbol)}
$('cxscan').onclick=()=>{fetch('/api/cx/scan',{method:'POST'});setTimeout(cxTick,400)};
function showCX(on){cxOn=on;$('cx').style.display=on?'block':'none';document.querySelectorAll('section.top,main').forEach(e=>e.style.display=on?'none':'');
 if(on){cxMake();cxTick();if(cxChart)setTimeout(()=>cxChart.applyOptions({width:$('cxchart').clientWidth}),50)}renderTabs(lastS||{tabs:lastTabs})}
let lastS=null;
function renderTabs(s){lastS=s;renderTabs0(s);const tb=$('tabs');if(cxOn)tb.querySelectorAll('.tab.on').forEach(x=>x.classList.remove('on'));
 tb.insertAdjacentHTML('beforeend',`<div class="tab ${cxOn?'on':''}" data-k="CX">📊 EQUITY</div>`)}
$('tabs').onclick=e=>{const b=e.target.closest?e.target.closest('[data-k]'):null;if(!b)return;if(b.dataset.k==='CX'){showCX(true);return}
 if(cxOn)showCX(false);switchIdx(b.dataset.k)};
setInterval(cxTick,2000);
"""
