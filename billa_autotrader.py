"""
BILLA MONEY AUTO-TRADER  v2  (browser automation - NO API, MULTI-USER)
=====================================================================
Takes the CE / PE signals of nifty_dashboard.py and places the orders in the Billa Money web app
(https://trade.billamoney.com) by driving a real Chrome window (Playwright).

WHO TRADES
  * Owner panel (auth_proxy)  : tick "Allow" for a user  -> that user may use auto-trade.
  * The user's own dashboard  : "Auto-trade" button -> Enable / Disable + lots for NIFTY / BANKNIFTY / SENSEX.
  * Settings live in autotrade_users.json (written by the proxy, re-read here every 3 s - no restart needed).
  * Every user has his OWN Chrome profile (billa_profile/<USER>) = his own Billa Money login on THIS PC.

WHAT IT DOES (per enabled user, per signal)
  ENTRY -> BUY the CE / PE, exactly the lots that user chose for that index (0 = off),
           LIMIT = signal entry price + BUY_OFFSET (Rs 1).  Existing open position / pending order -> skipped.
  EXIT  -> (SL / target 2 / reverse signal / 3 PM) the Positions page is checked FIRST.
           Open qty > 0 only -> SELL that qty, LIMIT = exit price - 0.50; not filled in 20 s -> cancel,
           re-place at -1, -2, -3.  Still open -> loud alert "EXIT MANUALLY".  No position -> NO sell order.
  A user who switches OFF while holding a position is still exited (only NEW entries stop).

SAFETY: DRY_RUN by default (never clicks the final Submit), STOP_AUTOTRADE file = kill switch, lots cap, daily order cap,
        market-hours check.  Passwords / OTP are never stored: each user logs in himself in his Chrome window.

SETUP
  pip install playwright        &&   python -m playwright install chromium
  python billa_autotrader.py --learn                 # click-guided: you CLICK the buttons, selectors are saved
  python billa_autotrader.py --login SAKTHI          # (optional) open a user's profile just to log in
  python billa_autotrader.py --selftest --user SAKTHI   # dry-run: reads positions + fills a BUY ticket
  python nifty_dashboard.py --autotrade                 # DRY RUN with the dashboard
  python nifty_dashboard.py --autotrade --live-orders   # REAL orders
"""
import argparse
import csv
import datetime as dt
import json
import os
import queue
import re
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# =============================== SETTINGS ===============================
LOGIN_URL          = "https://trade.billamoney.com/investor-entry-level/login"
HOME_URL           = "https://trade.billamoney.com/investor-auth/dashboard"   # where a logged-in user lands
PROFILE_ROOT       = os.path.join(HERE, "billa_profile")          # billa_profile/<USER>
SHOT_DIR           = os.path.join(HERE, "billa_shots")
JOURNAL_FILE       = os.path.join(HERE, "billa_orders.csv")
KILL_FILE          = os.path.join(HERE, "STOP_AUTOTRADE")
_PROXY_DIR         = os.path.join(HERE, "Auth Proxy")             # auth_proxy.py lives in this sub-folder -> it writes / reads the two files below
_SHARED            = _PROXY_DIR if os.path.isdir(_PROXY_DIR) else HERE
USERS_FILE         = os.path.join(_SHARED, "autotrade_users.json")   # written by auth_proxy.py
STATUS_FILE        = os.path.join(_SHARED, "autotrade_status.json")  # read by auth_proxy.py
STATE_FILE         = os.path.join(HERE, "billa_state.json")       # what the bot bought, per user
SELECTORS_FILE     = os.path.join(HERE, "billa_selectors.json")   # written by --learn

DEBUG              = True       # extra log lines (positions rows read etc.)
DRY_RUN            = True       # True = never click the final Submit.  (--live-orders switches it off)
MAX_LOTS_CAP       = 5          # hard cap per index, whatever the settings file says (keep equal to AT_MAX_LOTS in auth_proxy.py)
QTY_IN_LOTS        = False      # False: order form wants UNITS (lots x lot size); True: wants number of lots
MAX_ORDERS_PER_DAY = 12         # per user, BUY + SELL together
BUY_OFFSET         = 1.00       # BUY limit  = signal entry price + 1.00
SELL_OFFSETS       = [0.50, 1.00, 2.00, 3.00]   # SELL limit = exit price - offset; every retry uses the next one
FILL_WAIT_SEC      = 20
MAX_SIGNAL_AGE_SEC = 90         # a queued BUY older than this (e.g. waited for a login) is SKIPPED - never chase a stale signal
TICK               = 0.05
TRADE_FROM         = dt.time(9, 15)
TRADE_UNTIL        = dt.time(15, 29)
KEEPALIVE_SEC      = 240
LOGIN_WAIT_MIN     = 10
# typed into the search box, in this order, until a matching result appears.  Fields: und strike typ(CE/PE) cp(C/P) dd mon yy mc(month code)
SEARCH_TEMPLATES   = ["{und}{dd}{mon}{yy}{cp}{strike}",      # NIFTY08DEC26C25700   (Billa Money NFO style)
                      "{und}{yy}{mc}{dd}{strike}{typ}",      # SENSEX26D0384000CE   (weekly BSE style)
                      "{und}{yy}{mon}{strike}{typ}",         # SENSEX26DEC84000CE   (monthly BSE style)
                      "{und} {strike} {typ}", "{und}{strike}{typ}", "{strike} {typ}"]
MATCH_EXPIRY_IN_POSITIONS = False
PENDING_WORDS      = ("PENDING", "OPEN", "TRIGGER", "PLACED", "VALIDATION")
CONFIRM_WORDS      = ("CONFIRM", "YES", "PROCEED", "OK", "PLACE ORDER", "SUBMIT", "BUY", "SELL", "CONFIRM ORDER")
CANCEL_CONFIRM_WORDS = ("YES", "CONFIRM", "OK", "PROCEED", "CANCEL ORDER", "YES, CANCEL", "YES CANCEL")

ALERT_TG_TOKEN     = os.getenv("BILLA_TG_TOKEN", "")      # OWNER-only alerts (never the client list)
ALERT_TG_CHAT      = os.getenv("BILLA_TG_CHAT", "")

# ============================ SELECTORS ============================
# Filled automatically by:  python billa_autotrader.py --learn      (stored in billa_selectors.json)
SEL = {k: "" for k in (
    "logged_in_marker", "home_nav", "search_open", "search_box", "search_result", "buy_btn", "sell_btn", "qty_input", "limit_order_type",
    "price_input", "product_intraday", "submit_btn", "confirm_btn", "ticket_close", "positions_nav", "pos_row",
    "pos_qty", "orders_nav", "order_row", "order_cancel", "cancel_confirm")}
OPTIONAL = {"product_intraday", "confirm_btn", "ticket_close", "cancel_confirm", "home_nav", "search_open"}
POSITIONS_URL = ""
ORDERS_URL = ""


def load_selectors():
    try:
        with open(SELECTORS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        for k, v in d.items():
            if k in SEL:
                SEL[k] = v
            elif k in ("POSITIONS_URL", "ORDERS_URL"):
                globals()[k] = v
    except (OSError, ValueError):
        pass


load_selectors()


def missing_selectors():
    """order_cancel is only needed for LIVE orders (cancel a stale BUY / retry a SELL); the dry run never cancels."""
    skip = OPTIONAL | ({"order_cancel"} if DRY_RUN else set())
    return [k for k, v in SEL.items() if not v and k not in skip]


# ============================== HELPERS ==============================
_FILE_LOCK = threading.RLock()
_WORKERS = {}                   # user -> UserWorker
_STARTED = [False]


def log(msg):
    print(f"[{dt.datetime.now():%H:%M:%S}] [BILLA] {msg}", flush=True)


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, data):
    with _FILE_LOCK:
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            for _ in range(10):                       # auth_proxy may be reading the file right now (Windows)
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    time.sleep(0.1)
        except OSError:
            pass


def set_status(user, **kw):
    with _FILE_LOCK:
        d = _read_json(STATUS_FILE, {})
        rec = d.get(user, {})
        rec.update(kw, ts=time.time(), dry_run=DRY_RUN)
        d[user] = rec
        _write_json(STATUS_FILE, d)


def alert(text, user=""):
    """Owner-only alert: console + (optional) private Telegram. Never raises."""
    msg = f"[{user}] {text}" if user else text
    log(f"ALERT: {msg}")
    if user:
        set_status(user, msg=text[:200])
    try:
        import nifty_signal_bot_samco as bot
        bot.speak("Billa money alert")
    except Exception:
        pass
    if ALERT_TG_TOKEN and ALERT_TG_CHAT:
        def _s():
            try:
                import requests
                requests.post(f"https://api.telegram.org/bot{ALERT_TG_TOKEN}/sendMessage",
                              json=dict(chat_id=ALERT_TG_CHAT, text=f"BILLA AUTOTRADER\n{msg}"), timeout=10)
            except Exception:
                pass
        threading.Thread(target=_s, daemon=True).start()


def tick_round(x, tick=TICK):
    return round(round(x / tick) * tick, 2)


def journal(user, action, job, qty, price, status, note=""):
    with _FILE_LOCK:
        new = not os.path.exists(JOURNAL_FILE)
        try:
            with open(JOURNAL_FILE, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["time", "user", "action", "symbol", "qty", "price", "dry_run", "status", "note"])
                w.writerow([f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}", user, action, job.get("symbol"), qty, price, DRY_RUN, status, note])
        except OSError:
            pass
    set_status(user, last=f"{dt.datetime.now():%H:%M:%S} {action} {job.get('symbol')} {status}")


def _qty_num(s):
    m = re.search(r"-?\d[\d,]*", str(s or ""))
    return int(m.group(0).replace(",", "")) if m else 0


def _norm(s):
    return re.sub(r"\s+", " ", str(s or "").upper())


def expiry_variants(d):
    out = []
    for dd in {f"{d.day:02d}", str(d.day)}:
        out += [f"{dd} {d:%b}", f"{dd}-{d:%b}", f"{dd}{d:%b}", f"{dd} {d:%B}", f"{d:%b} {dd}", f"{dd}/{d:%m}", f"{dd}-{d:%m}-{d:%Y}"]
    out.append(f"{d:%Y-%m-%d}")
    mc = "123456789OND"[d.month - 1]                          # weekly codes: yy + month(1-9,O,N,D) + dd  e.g. 26D03 / 261222
    out += [f"{d:%y}{mc}{d.day:02d}"]
    return [_norm(x) for x in out]


def text_matches(text, job, need_expiry=False):
    """Does a table row / search result describe THIS option?  (underlying + strike + CE/PE [+ expiry])"""
    t = _norm(text)
    compact = t.replace(" ", "")
    strike = str(int(round(job["strike"])))
    typ = job["typ"]
    if not re.search(rf"(?<![A-Z]){re.escape(job['index'].upper())}(?![A-Z])", t):      # BANKNIFTY must not match NIFTY
        return False
    strike_ok = re.search(rf"(?<!\d){strike}(?!\d)", t) or (strike + typ) in compact     # 'NIFTY2612225000CE' style too
    if not strike_ok:
        return False
    typ_ok = re.search(rf"(?<![A-Z]){typ}(?![A-Z])", t) or (typ[0] + strike) in compact     # '...CE' or '...C25700'
    if not typ_ok:
        return False
    if need_expiry and job.get("expiry"):
        return any(v in t for v in expiry_variants(job["expiry"]))
    return True


def _to_date(x):
    if isinstance(x, dt.datetime):
        return x.date()
    if isinstance(x, dt.date):
        return x
    try:
        return dt.datetime.strptime(str(x)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _safe_text(loc):
    try:
        return loc.inner_text()
    except Exception:
        return ""


# ------------------------------ users / state ------------------------------
def load_users():
    """-> {USER: dict(allowed, enabled, lots={NIFTY:n, BANKNIFTY:n, SENSEX:n})}"""
    raw = _read_json(USERS_FILE, {})
    out = {}
    for u, rec in raw.items():
        if not isinstance(rec, dict):
            continue
        lots = rec.get("lots") or {}
        out[str(u).upper()] = dict(
            allowed=bool(rec.get("allowed")), enabled=bool(rec.get("enabled")),
            lots={i: max(0, min(int(lots.get(i, 0) or 0), MAX_LOTS_CAP)) for i in ("NIFTY", "BANKNIFTY", "SENSEX")})
    return out


def state_get(user):
    return _read_json(STATE_FILE, {}).get(user, {})


def state_put(user, symbol, rec):
    with _FILE_LOCK:
        d = _read_json(STATE_FILE, {})
        if rec is None:
            d.get(user, {}).pop(symbol, None)
        else:
            d.setdefault(user, {})[symbol] = rec
        _write_json(STATE_FILE, d)


# ============================== BROKER (Playwright) ==============================
class Broker:
    def __init__(self, page, user):
        self.page, self.user = page, user

    def shot(self, name):
        try:
            os.makedirs(SHOT_DIR, exist_ok=True)
            p = os.path.join(SHOT_DIR, f"{dt.datetime.now():%Y%m%d_%H%M%S}_{self.user}_{name}.png")
            self.page.screenshot(path=p)
            return p
        except Exception:
            return ""

    def visible(self, key, timeout=3000):
        try:
            self.page.locator(SEL[key]).first.wait_for(state="visible", timeout=timeout)
            return True
        except Exception:
            return False

    def confirm_popup(self, explicit_key, words, timeout=2500):
        """Click the confirmation pop-up: the learned selector, else a visible dialog button whose text is a confirm word."""
        pg = self.page
        if SEL.get(explicit_key):
            if self.visible(explicit_key, timeout):
                pg.locator(SEL[explicit_key]).first.click()
                return True
            return False
        cands = pg.locator("[role=dialog] button, .modal button, .modal-dialog button, .swal2-confirm, .ant-modal button, .MuiDialog-root button")
        end = time.time() + timeout / 1000
        while time.time() < end:
            try:
                for btn in cands.all():
                    if btn.is_visible() and _norm(btn.inner_text()).strip() in words:
                        btn.click()
                        return True
            except Exception:
                pass
            pg.wait_for_timeout(300)
        return False

    # ---------- login ----------
    def go_home(self):
        """Open the dashboard (a logged-in session stays there, otherwise the site bounces us to the login page)."""
        if "investor-auth/dashboard" not in self.page.url:
            try:
                self.page.goto(HOME_URL, wait_until="domcontentloaded")
            except Exception as e:
                log(f"{self.user}: open dashboard failed: {e}")
            self.page.wait_for_timeout(2000)

    def adopt_tab(self):
        """Login sometimes opens the dashboard in a NEW tab: switch to whichever tab is inside the logged-in area."""
        try:
            for pg in self.page.context.pages:
                if "investor-auth" in pg.url.lower():
                    if pg is not self.page:
                        log(f"{self.user}: switched to the logged-in tab {pg.url[:70]}")
                        self.page = pg
                    return True
        except Exception:
            pass
        return False

    def on_login_page(self):
        return "entry-level/login" in self.page.url.lower()

    def logged_in(self, timeout=4000):
        """Logged in = we are inside the authenticated area (/investor-auth/...) OR the learned marker is visible off the login page."""
        if self.adopt_tab():
            return True
        return (not self.on_login_page()) and self.visible("logged_in_marker", timeout)

    def ensure_login(self):
        self.go_home()
        if self.logged_in(6000):
            set_status(self.user, logged_in=True)
            return True
        set_status(self.user, logged_in=False)
        if not self.on_login_page():
            try:
                self.page.goto(LOGIN_URL, wait_until="domcontentloaded")
            except Exception:
                pass
        try:
            self.page.bring_to_front()                                 # show the automation window (the one with the 'controlled by automated test software' bar)
        except Exception:
            pass
        alert(f"Billa Money is NOT logged in - log in in this user's Chrome window (waiting {LOGIN_WAIT_MIN} min).", self.user)
        end = time.time() + LOGIN_WAIT_MIN * 60
        last_note = 0
        while time.time() < end:
            if self.logged_in(2000):
                log(f"{self.user}: login detected")
                set_status(self.user, logged_in=True, msg="logged in")
                self.go_home()
                return True
            if time.time() - last_note > 10:
                last_note = time.time()
                try:
                    tabs = " | ".join(pg.url[-45:] for pg in self.page.context.pages)
                except Exception:
                    tabs = "?"
                log(f"{self.user}: waiting for login ... tabs open: {tabs}")
            time.sleep(3)
        alert("Login wait expired - orders are skipped until logged in.", self.user)
        return False

    # ---------- pages ----------
    def _open(self, nav_key, url):
        if url:
            self.page.goto(url, wait_until="domcontentloaded")
        else:
            self.go_home()
            self.page.keyboard.press("Escape")                       # close a leftover ticket / pop-up that may cover the menu
            self._step(f"open {nav_key}", nav_key, lambda: self.page.locator(SEL[nav_key] + " >> visible=true").first.click(timeout=15000))
        self.page.wait_for_timeout(1200)

    def read_positions(self):
        """-> [(row_text, net_qty)] of the VISIBLE, non-empty rows.  Raises if rows exist but cannot be read."""
        self._open("positions_nav", POSITIONS_URL)
        rows = self.page.locator(SEL["pos_row"] + " >> visible=true")
        try:
            rows.first.wait_for(state="attached", timeout=8000)      # grids can take a few seconds to draw
        except Exception:
            log(f"{self.user}: positions page shows NO rows (url {self.page.url})")
            return []
        self.page.wait_for_timeout(500)
        out, bad = [], 0
        for r in rows.all():
            try:
                txt = r.inner_text(timeout=1000)
            except Exception:
                continue
            if not txt.strip():
                continue                                             # empty / virtual grid rows
            try:
                out.append((txt, _qty_num(r.locator(SEL["pos_qty"]).first.inner_text(timeout=1500))))
            except Exception:
                bad += 1
        if DEBUG:
            log(f"{self.user}: positions read={len(out)} unreadable={bad} -> " +
                " || ".join(f"{_norm(t).replace(chr(10), ' ')[:34]} [qty {q}]" for t, q in out[:8]))
        if bad and not out:
            raise RuntimeError(f"positions rows found ({bad}) but the qty cell '{SEL['pos_qty']}' could not be read - run --learn --keys pos_qty")
        return out

    def open_qty(self, job):
        return sum(q for t, q in self.read_positions() if q > 0 and text_matches(t, job, MATCH_EXPIRY_IN_POSITIONS))

    def pending_orders(self, job, side=None):
        self._open("orders_nav", ORDERS_URL)
        rows = self.page.locator(SEL["order_row"] + " >> visible=true")
        try:
            rows.first.wait_for(state="attached", timeout=8000)
        except Exception:
            if DEBUG:
                log(f"{self.user}: order book shows NO rows (url {self.page.url})")
            return []
        out, seen = [], []
        for r in rows.all():
            try:
                t = _norm(r.inner_text(timeout=1000))
            except Exception:
                continue
            if not t.strip():
                continue
            seen.append(t.replace(chr(10), " ")[:75])
            if text_matches(t, job) and any(w in t for w in PENDING_WORDS) and (side is None or side in t):
                out.append(r)
        if DEBUG:
            log(f"{self.user}: order book rows={len(seen)} pending-for-this-option={len(out)} -> " + " || ".join(seen[:5]))
        return out

    def cancel_pending(self, job, side):
        n = 0
        for _ in range(3):
            rows = self.pending_orders(job, side)
            if not rows:
                break
            try:
                try:                                                  # the action icons (Modify / Cancel) exist only while the mouse is ON the row
                    rows[0].scroll_into_view_if_needed(timeout=2000)
                    rows[0].hover(timeout=3000)
                except Exception:
                    pass
                self.page.wait_for_timeout(500)
                self.rclick(rows[0].locator(SEL["order_cancel"]).first)
                self.confirm_popup("cancel_confirm", CANCEL_CONFIRM_WORDS)
                n += 1
                self.page.wait_for_timeout(1000)
            except Exception as e:
                log(f"{self.user}: cancel failed: {e}")
                break
        return n

    # ---------- order ticket ----------
    def L(self, key):
        """First VISIBLE element of a learned selector (the same text often exists in hidden copies)."""
        return self.page.locator(SEL[key] + " >> visible=true").first

    def rclick(self, loc):
        """Normal click; if something blocks it: force click; last resort: DOM click."""
        try:
            loc.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass
        try:
            return loc.click(timeout=3000)
        except Exception:
            pass
        try:
            return loc.click(force=True, timeout=2000)
        except Exception:
            pass
        loc.evaluate("e => e.click()")

    def _step(self, label, key, fn):
        try:
            return fn()
        except Exception as e:
            self.shot(f"fail_{label.replace(' ', '_')}")
            lines = [x.strip() for x in str(e).strip().splitlines() if x.strip()]
            msg = (lines[0][:120] + (" | " + " | ".join(x[:110] for x in lines[-3:]) if len(lines) > 3 else "")) if lines else type(e).__name__
            raise RuntimeError(f"step '{label}' failed (selector {SEL.get(key)!r}): {msg}") from None

    SEARCH_OPEN_GUESSES = ['[class*="magnify" i]', '[class*="search" i]:not(input):not([class*="result" i]):not([class*="list" i])',
                           '[id*="search" i]:not(input)', '[aria-label*="search" i]', '[data-testid*="search" i]',
                           'img[alt*="search" i]', 'svg[class*="search" i]']

    def _show_search_box(self):
        """After the Positions / Orders pages the search box is hidden: go back to its page and open it if needed."""
        pg = self.page
        if self.visible("search_box", 1200):
            return
        pg.keyboard.press("Escape")
        self.go_home()
        if SEL.get("home_nav"):
            self._step("open search page", "home_nav", lambda: self.L("home_nav").click())
            pg.wait_for_timeout(1000)
        if self.visible("search_box", 1200):
            return
        so = SEL.get("search_open")
        if so and so != SEL["search_box"]:                           # the learned magnifier icon
            try:
                self.L("search_open").click(timeout=4000)
                pg.wait_for_timeout(600)
            except Exception as e:
                log(f"{self.user}: learned search_open could not be clicked ({str(e).splitlines()[0][:80]})")
            if self.visible("search_box", 1500):
                return
        for g in self.SEARCH_OPEN_GUESSES:                           # automatic: try icon-like elements until the box opens
            try:
                loc = pg.locator(g + " >> visible=true").first
                loc.click(timeout=1500)
                pg.wait_for_timeout(500)
                if self.visible("search_box", 1000):
                    log(f"{self.user}: search box opened via {g}")
                    return
            except Exception:
                continue
        self.shot("search_box_hidden")
        raise RuntimeError("step 'open search' failed: the search box stays hidden - run: python billa_autotrader.py --learn --keys search_open")

    @staticmethod
    def _query_for(tpl, job):
        d = job.get("expiry")
        if d is None and any(k in tpl for k in ("{dd}", "{mon}", "{yy}", "{mc}")):
            return None                                              # date-based pattern but no expiry known
        extra = dict(dd=f"{d.day:02d}" if d else "", mon=f"{d:%b}".upper() if d else "", yy=f"{d:%y}" if d else "",
                     mc="123456789OND"[d.month - 1] if d else "", cp=job["typ"][0])
        return tpl.format(und=job["index"].upper(), strike=int(round(job["strike"])), typ=job["typ"], **extra)

    def _refine(self, item, job):
        """The 'result' element is sometimes the WHOLE result panel: find the one small row inside it that is our option."""
        sel = "li, tr, [role=row], [role=option], a, div, span, td"
        try:
            data = item.evaluate("(el, q) => [...el.querySelectorAll(q)].map((e, i) => [i, (e.innerText || '').trim()])", sel)
        except Exception:
            return None
        for need_exp in (True, False):
            best = None
            for i, t in data:
                if t and len(t) <= 160 and text_matches(t, job, need_expiry=need_exp):
                    if best is None or len(t) < best[1]:
                        best = (i, len(t), t)
            if best:
                if DEBUG:
                    log(f"{self.user}: picked inside the result panel: {_norm(best[2]).replace(chr(10), ' ')[:60]}")
                return item.locator(sel).nth(best[0])
        return None

    def _search(self, job):
        pg = self.page
        self._show_search_box()
        tried = []
        for tpl in SEARCH_TEMPLATES:
            text = self._query_for(tpl, job)
            if not text or text in tried:
                continue
            tried.append(text)

            def type_it(text=text):
                self.L("search_box").click()
                pg.wait_for_timeout(300)
                tag = pg.evaluate("((document.activeElement||{}).tagName||'')")
                if tag not in ("INPUT", "TEXTAREA"):                 # an icon was clicked: find the box it opened
                    pg.locator("input[type=search], input[placeholder*='earch' i], input[placeholder*='crip' i] >> visible=true").first.click()
                pg.keyboard.press("Control+A")
                pg.keyboard.press("Backspace")
                pg.keyboard.type(text, delay=40)
            self._step("search box", "search_box", type_it)
            pg.wait_for_timeout(1800)
            items = pg.locator(SEL["search_result"] + " >> visible=true").all()
            if DEBUG:
                log(f"{self.user}: search '{text}' -> {len(items)} visible item(s): " +
                    " | ".join(_norm(_safe_text(r)).replace(chr(10), ' ')[:40] for r in items[:4]))
            pick = None
            for need_exp in (True, False):
                hits = [r for r in items if text_matches(_safe_text(r), job, need_expiry=need_exp)]
                if hits:
                    pick = hits[0] if (need_exp or len(hits) == 1) else None
                    break
            if pick is not None:
                inner = self._refine(pick, job)                      # the learned 'result' may be the whole panel: click only our row
                return text, (inner if inner is not None else pick)
        self.shot("search_fail")
        raise RuntimeError(f"scrip {job['index']} {int(job['strike'])} {job['typ']} (expiry {job.get('expiry')}) not found in the search results (typed: {', '.join(tried)})")

    def place_order(self, side, job, qty, price):
        pg = self.page
        text, pick = self._search(job)
        if DEBUG:
            try:
                info = pick.evaluate("e => e.tagName + '.' + (e.className || '') + ' text=' + (e.innerText || '').slice(0, 30)")
                log(f"{self.user}: clicking result <{info}> visible={pick.is_visible()} box={pick.bounding_box()}")
            except Exception:
                pass
        self._step("select search result", "search_result", lambda: self.rclick(pick))
        pg.wait_for_timeout(600)
        bkey = "buy_btn" if side == "BUY" else "sell_btn"
        self._step(f"{side} button", bkey, lambda: self.rclick(self.L(bkey)))
        pg.wait_for_timeout(600)
        self._step("limit order type", "limit_order_type", lambda: self.rclick(self.L("limit_order_type")))
        if SEL.get("product_intraday"):
            self._step("intraday product", "product_intraday", lambda: self.rclick(self.L("product_intraday")))
        q = qty // job["lot_size"] if QTY_IN_LOTS else qty
        self._step("quantity", "qty_input", lambda: self.L("qty_input").fill(str(q)))
        self._step("price", "price_input", lambda: self.L("price_input").fill(f"{price:.2f}"))
        shot = self.shot(f"{side}_ticket")
        if DRY_RUN:
            log(f"{self.user}: DRY RUN {side} {text} qty {qty} limit {price:.2f} - NOT submitted ({shot})")
            if SEL.get("ticket_close") and self.visible("ticket_close", 1500):
                try:
                    self.L("ticket_close").click(timeout=3000)
                except Exception:
                    pass
            return "DRY"
        sub = SEL["submit_btn"]
        if side == "SELL":                                           # the selector was learned on the BUY ticket (text "Buy"): the SELL ticket's button says "Sell"
            sub = re.sub(r"(?i)buy", "Sell", sub)
        self._step("submit button", "submit_btn", lambda: self.rclick(self.page.locator(sub + " >> visible=true").first))
        self.confirm_popup("confirm_btn", CONFIRM_WORDS)
        pg.wait_for_timeout(800)
        self.shot(f"{side}_submitted")
        return "SUBMITTED"

    def wait_state(self, job, want_open, target_qty, timeout):
        end = time.time() + timeout
        q = None
        while time.time() < end:
            time.sleep(2)
            q = self.open_qty(job)
            if want_open and q >= target_qty:
                return True, q
            if not want_open and q == 0:
                return True, q
        return False, q


# ============================== JOB HANDLERS ==============================
_ORDER_COUNT = {}               # user -> {"day": date, "n": int}


def _guards(user):
    if os.path.exists(KILL_FILE):
        return "kill switch file STOP_AUTOTRADE present"
    now = dt.datetime.now()
    if now.weekday() > 4 or not (TRADE_FROM <= now.time() <= TRADE_UNTIL):
        return "outside trading hours"
    c = _ORDER_COUNT.setdefault(user, {"day": None, "n": 0})
    if c["day"] != now.date():
        c.update(day=now.date(), n=0)
    if c["n"] >= MAX_ORDERS_PER_DAY:
        return f"daily order limit {MAX_ORDERS_PER_DAY} reached"
    return None


def _count(user):
    _ORDER_COUNT.setdefault(user, {"day": dt.date.today(), "n": 0})["n"] += 1


def handle_buy(b, job):
    u = b.user
    cfg = load_users().get(u)
    if not cfg or not cfg["allowed"] or not cfg["enabled"]:
        return log(f"{u}: BUY skipped - auto-trade is OFF for this user")
    lots = cfg["lots"].get(job["index"].upper(), 0)               # latest setting, read now
    if lots <= 0:
        return log(f"{u}: BUY skipped - lots for {job['index']} = 0 (Off)")
    why = _guards(u)
    if why:
        journal(u, "BUY", job, 0, 0, "SKIPPED", why)
        return log(f"{u}: BUY skipped: {why}")
    try:
        lot_size = int(float(job["lot"]))
    except (TypeError, ValueError):
        journal(u, "BUY", job, 0, 0, "SKIPPED", "lot size unknown")
        return alert(f"BUY {job['symbol']} skipped - lot size unknown", u)
    job["lot_size"] = lot_size
    qty = lots * lot_size                                          # EXACTLY the lots the user chose
    price = tick_round(job["signal_px"] + BUY_OFFSET)
    def _stale():
        return time.time() - job.get("ts", time.time()) > MAX_SIGNAL_AGE_SEC
    if _stale():
        journal(u, "BUY", job, qty, price, "SKIPPED", "stale signal")
        return alert(f"BUY {job['symbol']} skipped - signal older than {MAX_SIGNAL_AGE_SEC}s", u)
    if not b.ensure_login():
        journal(u, "BUY", job, qty, price, "SKIPPED", "not logged in")
        return alert(f"BUY {job['symbol']} NOT placed - not logged in", u)
    if _stale():                                                   # the login wait / page reads took too long
        journal(u, "BUY", job, qty, price, "SKIPPED", "stale signal")
        return alert(f"BUY {job['symbol']} skipped - signal went stale while preparing", u)
    if b.open_qty(job) > 0:
        journal(u, "BUY", job, qty, price, "SKIPPED", "position already open")
        return log(f"{u}: BUY skipped: {job['symbol']} already open")
    if b.pending_orders(job, "BUY"):
        journal(u, "BUY", job, qty, price, "SKIPPED", "buy order already pending")
        return log(f"{u}: BUY skipped: pending BUY exists for {job['symbol']}")
    if _stale():
        journal(u, "BUY", job, qty, price, "SKIPPED", "stale signal")
        return alert(f"BUY {job['symbol']} skipped - signal went stale while checking positions", u)
    log(f"{u}: BUY {job['symbol']} {lots} lot(s) = qty {qty}  limit {price:.2f} (signal {job['signal_px']:.2f} + {BUY_OFFSET})")
    res = b.place_order("BUY", job, qty, price)
    _count(u)
    if res == "DRY":
        return journal(u, "BUY", job, qty, price, "DRY_RUN")
    ok, q = b.wait_state(job, True, qty, FILL_WAIT_SEC)
    if ok:
        state_put(u, job["symbol"], dict(qty=q, ts=time.time(), index=job["index"], strike=job["strike"], typ=job["typ"],
                                         expiry=str(job.get("expiry")), lot=lot_size))
        journal(u, "BUY", job, qty, price, "FILLED", f"open qty {q}")
        return log(f"{u}: BUY FILLED {job['symbol']} qty {q}")
    b.cancel_pending(job, "BUY")                                   # signal is stale - do NOT chase
    q = b.open_qty(job)
    if q > 0:
        state_put(u, job["symbol"], dict(qty=q, ts=time.time(), index=job["index"], strike=job["strike"], typ=job["typ"],
                                         expiry=str(job.get("expiry")), lot=lot_size))
    journal(u, "BUY", job, qty, price, "NOT FILLED - CANCELLED" if q == 0 else "PARTIAL", f"open qty {q}")
    alert(f"BUY {job['symbol']} limit {price:.2f} not filled in {FILL_WAIT_SEC}s -> cancelled (open qty {q}).", u)


def handle_sell(b, job):
    u = b.user
    if not b.ensure_login():
        journal(u, "SELL", job, 0, 0, "FAILED", "not logged in")
        return alert(f"EXIT {job['symbol']}: not logged in - EXIT MANUALLY NOW", u)
    try:
        job["lot_size"] = int(float(job.get("lot") or 1))
        qty = b.open_qty(job)                                     # the REAL open position on the broker page
    except Exception as e:
        b.shot("positions_read_fail")
        journal(u, "SELL", job, 0, 0, "FAILED", f"cannot read positions: {e}")
        return alert(f"EXIT {job['symbol']}: cannot read the positions page ({e}). NOT selling blindly - CHECK MANUALLY", u)
    if qty <= 0 and job["symbol"] in state_get(u):                # we bought it, the page shows nothing: slow grid? read again first
        for _ in range(3):
            time.sleep(2)
            qty = b.open_qty(job)
            if qty > 0:
                break
        if qty <= 0:
            journal(u, "SELL", job, 0, 0, "CHECK", "bot bought it but no open position is visible")
            return alert(f"EXIT {job['symbol']}: the bot bought it earlier but Billa Money shows NO open position now "
                         f"(closed by you / already exited / page not loaded). No sell order placed - CHECK MANUALLY", u)
    if qty <= 0:
        state_put(u, job["symbol"], None)
        journal(u, "SELL", job, 0, 0, "SKIPPED", "no open position")
        return log(f"{u}: EXIT {job['symbol']}: no open position -> no sell order")
    if b.pending_orders(job, "SELL"):
        b.cancel_pending(job, "SELL")
    for i, off in enumerate(SELL_OFFSETS):
        qty = b.open_qty(job)
        if qty <= 0:
            state_put(u, job["symbol"], None)
            return log(f"{u}: EXIT {job['symbol']}: position closed")
        price = max(TICK, tick_round(job["exit_px"] - off))
        log(f"{u}: SELL attempt {i + 1}: {job['symbol']} qty {qty} limit {price:.2f} (exit {job['exit_px']:.2f} - {off}) [{job.get('reason', '')}]")
        res = b.place_order("SELL", job, qty, price)
        _count(u)
        if res == "DRY":
            return journal(u, "SELL", job, qty, price, "DRY_RUN", job.get("reason", ""))
        ok, q = b.wait_state(job, False, 0, FILL_WAIT_SEC)
        if ok:
            state_put(u, job["symbol"], None)
            journal(u, "SELL", job, qty, price, "FILLED", f"attempt {i + 1}; {job.get('reason', '')}")
            return log(f"{u}: SELL FILLED {job['symbol']} ~{price:.2f}")
        b.cancel_pending(job, "SELL")
        journal(u, "SELL", job, qty, price, "NOT FILLED - RETRY", f"attempt {i + 1}; open qty {q}")
    alert(f"EXIT {job['symbol']} NOT FILLED after {len(SELL_OFFSETS)} attempts - EXIT MANUALLY NOW", u)


def _dispatch(b, job):
    try:
        (handle_buy if job["kind"] == "BUY" else handle_sell)(b, job)
    except Exception as e:
        b.shot(f"{job['kind']}_error")
        journal(b.user, job["kind"], job, 0, 0, "ERROR", str(e))
        alert(f"{job['kind']} {job.get('symbol')} FAILED: {e}" + ("  - EXIT MANUALLY" if job["kind"] == "SELL" else ""), b.user)


# ============================== WORKERS (one Chrome per user) ==============================
def _launch(p, user):
    d = os.path.join(PROFILE_ROOT, user)
    os.makedirs(d, exist_ok=True)
    ctx = p.chromium.launch_persistent_context(d, headless=False, viewport=None, args=["--start-maximized"])
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    ctx.set_default_timeout(8000)                 # fail in 8 s with a clear message instead of retrying for 30 s
    return ctx, page


class UserWorker(threading.Thread):
    def __init__(self, user):
        super().__init__(daemon=True, name=f"billa-{user}")
        self.user, self.q = user, queue.Queue()

    def run(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return alert("playwright is not installed:  pip install playwright  &&  python -m playwright install chromium", self.user)
        with sync_playwright() as p:
            ctx, page = _launch(p, self.user)
            b = Broker(page, self.user)
            try:
                page.goto(LOGIN_URL, wait_until="domcontentloaded")
            except Exception:
                pass
            b.ensure_login()
            log(f"{self.user}: worker ready (DRY_RUN={DRY_RUN})")
            set_status(self.user, worker=True)
            while True:
                try:
                    job = self.q.get(timeout=KEEPALIVE_SEC)
                except queue.Empty:
                    if not b.logged_in(3000):
                        log(f"{self.user}: session check failed - re-login")
                        b.ensure_login()
                    continue
                _dispatch(b, job)


def _ensure_worker(user):
    with _FILE_LOCK:
        w = _WORKERS.get(user)
        if w is None or not w.is_alive():
            w = _WORKERS[user] = UserWorker(user)
            w.start()
        return w


def _manager():
    """Every 3 s: start a Chrome worker for every user who is allowed + enabled (or still holds a bot position)."""
    while True:
        try:
            users = load_users()
            for u, c in users.items():
                if (c["allowed"] and c["enabled"]) or state_get(u):
                    _ensure_worker(u)
            for u in list(_WORKERS):
                if u not in users or (not users[u]["enabled"] and not state_get(u)):
                    set_status(u, enabled=False)
                else:
                    set_status(u, enabled=users[u]["enabled"])
        except Exception as e:
            log(f"manager error: {e}")
        time.sleep(3)


def start(dry_run=True):
    """Called once by the dashboard."""
    global DRY_RUN
    DRY_RUN = bool(dry_run)
    load_selectors()
    miss = missing_selectors()
    if miss:
        alert("selectors not learned yet -> run:  python billa_autotrader.py --learn   (missing: " + ", ".join(miss) + ")")
        return False
    if _STARTED[0]:
        return True
    _STARTED[0] = True
    threading.Thread(target=_manager, daemon=True, name="billa-manager").start()
    if DRY_RUN and not SEL.get("order_cancel"):
        log("note: order_cancel not learned yet - fine for the dry run; learn it before --live-orders "
            "(python billa_autotrader.py --learn --keys order_cancel, while an order is pending)")
    log(f"auto-trader started - {'DRY RUN (no real orders)' if DRY_RUN else 'LIVE ORDERS'}")
    return True


# ---- hooks used by nifty_dashboard.py (only queue jobs - never block, never raise) ----
def on_entry(index_key, meta, trade):
    if not _STARTED[0]:
        return
    try:
        idx = str(index_key).upper()
        for u, c in load_users().items():
            if c["allowed"] and c["enabled"] and c["lots"].get(idx, 0) > 0:
                _ensure_worker(u).q.put(dict(
                    kind="BUY", user=u, index=idx, symbol=meta.get("symbol") or trade.symbol, strike=float(meta["strike"]),
                    typ=meta["type"], expiry=_to_date(meta.get("expiry")), lot=meta.get("lot"), signal_px=float(trade.entry), ts=time.time()))
    except Exception as e:
        alert(f"on_entry failed: {e}")


def on_exit(rec, tr, ev):
    if not _STARTED[0] or ev.get("kind") != "EXIT":
        return
    try:
        idx, sym = str(rec.get("index")).upper(), rec.get("symbol")
        users = load_users()
        targets = {u for u, c in users.items() if sym in state_get(u)}                       # users who hold it (even if switched OFF now)
        targets |= {u for u, c in users.items() if c["allowed"] and c["enabled"] and c["lots"].get(idx, 0) > 0}
        for u in targets:                                                                    # the broker page decides whether a position exists
            _ensure_worker(u).q.put(dict(
                kind="SELL", user=u, index=idx, symbol=sym, strike=float(rec["strike"]), typ=rec["type"],
                expiry=_to_date(rec.get("expiry")), lot=rec.get("lot"), exit_px=float(ev["price"]), reason=tr.exit_reason or ""))
    except Exception as e:
        alert(f"on_exit failed: {e} - CHECK POSITIONS MANUALLY")


# ============================== LEARN WIZARD (you CLICK, it records) ==============================
LEARN_JS = r"""
(() => {
 if (window.__pgInstalled) return; window.__pgInstalled = true;
 window.__pgArmed = false; window.__pgMode = 'abs';
 const esc = s => (window.CSS && CSS.escape) ? CSS.escape(s) : s.replace(/([^\w-])/g, '\\$1');
 const goodCls = el => [...(el.classList||[])].filter(c => /^[A-Za-z][\w-]{1,30}$/.test(c) && !/\d{2,}/.test(c) && !/^(css|sc|jsx|ng|ember|svelte|ripple)/i.test(c)).slice(0,2);
 const q = s => s.replace(/"/g, '\\"');
 const tag = e => e.tagName.toLowerCase();
 const INTER = 'button,a,input,select,textarea,[role=button],[role=option],[role=menuitem],[role=tab],[role=radio],label,li';
 const ROW = 'tr,[role=row],li,[class*=row],[class*=Row]';
 function absCands(el){
   let t = el.closest(INTER) || el; const out = [];
   if (t === el) { let c = el, k = 0; while (c && c !== document.body && k < 4) { if (getComputedStyle(c).cursor === 'pointer') { t = c; break; } c = c.parentElement; k++; } }
   if (t.id && !/\d{3,}/.test(t.id)) out.push('#' + esc(t.id));
   for (const a of ['data-testid','data-test','data-qa','name','aria-label','placeholder','title']) {
     const v = t.getAttribute && t.getAttribute(a); if (v) out.push(`${tag(t)}[${a}="${q(v)}"]`);
   }
   const txt = (t.innerText||'').trim().replace(/\s+/g,' ');
   if (txt && txt.length <= 25) out.push(`${tag(t)}:has-text("${q(txt)}")`);
   const cl = goodCls(t); if (cl.length) out.push(tag(t) + '.' + cl.map(esc).join('.'));
   let c2 = el, k2 = 0;                                          // icons: the NAME is usually a class of a wrapper (magnify-icon, search-icon ...)
   while (c2 && c2 !== document.body && k2 < 5) {
     [...(c2.classList||[])].filter(x => /search|magnif/i.test(x) && /^[A-Za-z][\w-]{1,40}$/.test(x)).forEach(x => out.push(tag(c2) + '.' + esc(x)));
     c2 = c2.parentElement; k2++;
   }
   const parts = []; let cur = t;
   while (cur && cur !== document.body && parts.length < 6) {
     const p = cur.parentElement, i = p ? [...p.children].indexOf(cur) + 1 : 1;
     parts.unshift(`${tag(cur)}:nth-child(${i})`);
     if (cur.id && !/\d{3,}/.test(cur.id)) { parts.unshift('#' + esc(cur.id)); break; }
     cur = p;
   }
   out.push(parts.join(' > ')); return out;
 }
 function rowOf(el){
   const r = el.closest(ROW);
   if (r && r !== document.body && r !== document.documentElement) return r;
   let cur = el, best = null;                                   // div-lists: the repeating item around the click
   for (let i = 0; i < 6 && cur && cur.parentElement && cur !== document.body; i++, cur = cur.parentElement) {
     const par = cur.parentElement;
     const same = [...par.children].filter(c => c.tagName === cur.tagName).length;
     if (same >= 3 && (cur.innerText || '').length < 400) best = cur;
   }
   return best || el;
 }
 function rowCands(row){
   const out = [], cl = goodCls(row);
   if (row.getAttribute('role') === 'row') out.push('[role=row]:not(:has([role=columnheader]))');
   if (cl.length) out.push(tag(row) + '.' + cl.map(esc).join('.'));
   if (tag(row) === 'tr') { out.push('tbody tr'); out.push('tr'); } else out.push(tag(row));
   return out;
 }
 function relCands(el, row, cell){
   const t = cell ? (el.closest('td,[role=cell],[role=gridcell]') || el) : (el.closest('button,a,[role=button],svg,i,span') || el);
   const out = [], cl = goodCls(t);
   for (const a of ['title','aria-label','data-testid','name']) { const v = t.getAttribute && t.getAttribute(a); if (v) out.push(`${tag(t)}[${a}="${q(v)}"]`); }
   const txt = (t.innerText||'').trim().replace(/\s+/g,' ');
   if (!cell && txt && txt.length <= 20) out.push(`${tag(t)}:has-text("${q(txt)}")`);
   if (cl.length) out.push(tag(t) + '.' + cl.map(esc).join('.'));
   const parts = []; let cur = t;
   while (cur && cur !== row) { const p = cur.parentElement, i = p ? [...p.children].indexOf(cur) + 1 : 1; parts.unshift(`${tag(cur)}:nth-child(${i})`); cur = p; }
   out.push(parts.join(' > ')); return out;
 }
 const block = e => { if (window.__pgArmed) { e.preventDefault(); e.stopImmediatePropagation(); } };
 ['pointerdown','mousedown','mouseup','touchstart','touchend','dblclick'].forEach(n => document.addEventListener(n, block, true));
 document.addEventListener('click', e => {
   if (!window.__pgArmed) return;
   e.preventDefault(); e.stopImmediatePropagation();
   window.__pgArmed = false;
   const el = e.target, m = window.__pgMode, row = (m === 'abs') ? null : rowOf(el);
   document.querySelectorAll('[data-pg-row]').forEach(x => x.removeAttribute('data-pg-row'));
   if (row) row.setAttribute('data-pg-row', '1');
   const hl = el.closest(INTER) || el; const old = hl.style.outline; hl.style.outline = '3px solid #ff2d55'; setTimeout(() => hl.style.outline = old, 1200);
   const res = { mode: m, text: (el.innerText||'').trim().slice(0,60) };
   if (m === 'abs') res.abs = absCands(el);
   else if (m === 'row') { res.row = row ? rowCands(row) : []; }
   else if (row) { res.row = rowCands(row); res.rel = relCands(el, row, m === 'relcell'); }
   window.__pgDone(res);
 }, true);
})();
"""

# key, group, mode, instruction, optional, what-to-do-next (after the click is captured)
LEARN_STEPS = [
    ("logged_in_marker", "login", "abs", "Click something visible ONLY after login (your name / profile icon / Logout).", False, None),
    ("home_nav", "order", "abs", "Click the menu / tab of the page that HAS the scrip search box (Watchlist / Dashboard / Home).", True,
     "Now click it NORMALLY so that page opens."),
    ("search_open", "order", "abs", "Press F5 in Chrome FIRST so the search box is CLOSED (you only see the magnifier icon at the top). "
     "Then press Enter here and click that magnifier ICON.  (If the typing box is always visible, type s to skip.)", True,
     "Now click the icon NORMALLY so the typing box opens."),
    ("search_box", "order", "abs", "First open the search NORMALLY (if there is a search icon, click it now so the typing box is visible). "
     "Then press Enter here and click INSIDE the box where you type the scrip name.", False,
     "Now click the search box NORMALLY, type  NIFTY 25000 CE  (any option), wait until the result list shows."),
    ("search_result", "order", "row", "Click ONE item of the search-result list.", False,
     "Now click that result NORMALLY so the scrip is selected and its Buy / Sell buttons appear."),
    ("buy_btn", "order", "abs", "Click the BUY button.", False, None),
    ("sell_btn", "order", "abs", "Click the SELL button (next to Buy).", False,
     "Now click BUY NORMALLY so the BUY order ticket opens."),
    ("qty_input", "order", "abs", "In the ticket click the QUANTITY box.", False, None),
    ("limit_order_type", "order", "abs", "Click the LIMIT order type.", False,
     "Now click LIMIT NORMALLY so the Price box becomes active."),
    ("price_input", "order", "abs", "Click the PRICE box.", False, None),
    ("product_intraday", "order", "abs", "Click the INTRADAY / MIS product option.", True, None),
    ("submit_btn", "order", "abs", "Click the final BUY / PLACE ORDER button.  (SAFE: the click is blocked - NO order is placed.)", False, None),
    ("ticket_close", "order", "abs", "Click the X / Close of the ticket.", True, "Close the ticket NORMALLY (do not place the order)."),
    ("positions_nav", "positions", "abs", "Click the POSITIONS menu item.", False,
     "Now click POSITIONS NORMALLY. It must show at least one row (hold 1 lot manually for a minute if it is empty)."),
    ("pos_row", "positions", "row", "Click ANY ROW of the positions table.", False, None),
    ("pos_qty", "positions", "relcell", "Click the NET QTY cell of a row.", False, None),
    ("orders_nav", "orders", "abs", "Click the ORDERS / ORDER BOOK menu item.", False,
     "Now click it NORMALLY. It needs at least one row (place a far-away limit order and leave it pending)."),
    ("order_row", "orders", "row", "Click ANY ROW of the order-book table.", False, None),
    ("order_cancel", "orders", "relbtn", "Click the CANCEL button / icon of an order row.  (SAFE: blocked - nothing is cancelled.)", False, None),
]


def _learn(args):
    from playwright.sync_api import sync_playwright
    groups = {g.strip() for g in args.groups.split(",") if g.strip()}
    keys = {k.strip() for k in (args.keys or "").split(",") if k.strip()}
    steps = [s for s in LEARN_STEPS if (s[0] in keys if keys else s[1] in groups)]
    saved = _read_json(SELECTORS_FILE, {})
    got = {}
    with sync_playwright() as p:
        ctx, page = _launch(p, args.user)

        def _done(_src, res=None):                       # called from the page
            got["r"] = res if res is not None else _src
        ctx.expose_function("__pgDone", _done)
        ctx.add_init_script(LEARN_JS)
        page.goto(LOGIN_URL, wait_until="domcontentloaded")
        page.evaluate(LEARN_JS)
        print("\n=== LEARN MODE ===  Log in to Billa Money in the Chrome window first, then press Enter here.")
        input("Logged in? Press Enter... ")
        for n, (key, grp, mode, ins, optional, after) in enumerate(steps, 1):
            print(f"\n[{n}/{len(steps)}] {key}\n  -> {ins}")
            if optional:
                if input("  Optional. Press Enter to capture, or type s + Enter to skip: ").strip().lower() == "s":
                    continue
            else:
                input("  Get the page ready, then press Enter here and CLICK it in Chrome... ")
            chosen, r = "", {}
            for attempt in range(3):
                got.clear()
                _arm(page, mode)
                t0 = time.time()
                while "r" not in got and time.time() - t0 < 180:
                    page.wait_for_timeout(250)
                if "r" not in got:
                    print("  (timeout - skipped)")
                    break
                r = got["r"]
                chosen = _pick_selector(page, mode, r)
                try:
                    page.evaluate("document.querySelectorAll('[data-pg-row]').forEach(x=>x.removeAttribute('data-pg-row'))")
                except Exception:
                    pass
                if chosen and key == "search_open" and (chosen == saved.get("search_box") or _is_input(page, chosen)):
                    print("  That is the typing box itself, not the icon. Press F5 in Chrome so the box closes,")
                    input("  then press Enter here and click the magnifier ICON... ")
                    chosen = ""
                    continue
                if chosen and key in ("search_box", "qty_input", "price_input") and not _is_input(page, chosen):
                    if _is_input(page, chosen + " input"):
                        chosen = chosen + " input"
                    else:
                        print(f"  That was not a TEXT BOX (it was '{r.get('text', '') or 'an icon'}'). Click INSIDE the box where you type. Try again:")
                        chosen = ""
                        continue
                break
            if chosen:
                saved[key] = chosen
                _write_json(SELECTORS_FILE, saved)
                print(f"  saved {key} = {chosen}   (clicked text: '{r.get('text', '')}')")
            else:
                print("  could not build a selector - try again later with --learn --keys " + key)
                for c in (r.get("abs") or r.get("rel") or r.get("row") or []):
                    try:
                        n_ = page.locator(c).count()
                    except Exception:
                        n_ = "invalid"
                    print(f"    tried: {c}  -> matches {n_}")
            if after:
                print("  " + after)
                input("  Press Enter when done... ")
        print(f"\nDone. Selectors saved in {SELECTORS_FILE}")
        print("Optional pop-ups (confirm order / confirm cancel) are detected automatically by their button text.")
        ctx.close()


def _arm(page, mode):
    """Arm the click recorder. Survives a page reload (F5) that is still in progress."""
    last = None
    for _ in range(20):
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5000)
            page.evaluate(LEARN_JS)                                   # idempotent: installs the recorder if the reload removed it
            page.evaluate(f"window.__pgMode='{mode}'; window.__pgArmed=true;")
            return
        except Exception as e:                                        # 'Execution context was destroyed' while the page reloads
            last = e
            page.wait_for_timeout(500)
    raise RuntimeError(f"could not arm the click recorder: {last}")


def _is_input(page, sel):
    try:
        return bool(page.locator(sel).first.evaluate("e => /^(INPUT|TEXTAREA)$/.test(e.tagName) || e.isContentEditable"))
    except Exception:
        return False


def _pick_selector(page, mode, r):
    """Choose the best candidate by counting its matches on the live page."""
    def cnt(s, within=None):
        try:
            return (within.locator(s) if within else page.locator(s)).count()
        except Exception:
            return 0
    if mode == "abs":
        cands = r.get("abs") or []
        for c in cands:
            if cnt(c) == 1:
                return c
        ok = [(cnt(c), c) for c in cands if cnt(c) > 0]
        if ok:
            ok.sort()
            print(f"  note: '{ok[0][1]}' matches {ok[0][0]} elements (the first one is used)")
            return ok[0][1]
        return ""
    rows = r.get("row") or []
    rowsel = next((c for c in rows if cnt(c) >= 1), "")
    if not rowsel:
        print("  (no table row / list item was found around the click)")
    if mode == "row":
        return rowsel
    if not rowsel:
        return ""
    rowloc = page.locator('[data-pg-row="1"]').first          # the exact row the user clicked (not the header row)
    for c in (r.get("rel") or []):
        if cnt(c, rowloc) == 1:
            return c
    ok = [c for c in (r.get("rel") or []) if cnt(c, rowloc) > 0]
    return ok[0] if ok else ""


# ============================== COMMAND LINE ==============================
def _cli():
    global DRY_RUN
    ap = argparse.ArgumentParser(description="Billa Money auto-trader tools")
    ap.add_argument("--learn", action="store_true", help="click-guided selector recorder")
    ap.add_argument("--groups", default="login,order,positions,orders", help="with --learn: which parts (login,order,positions,orders)")
    ap.add_argument("--keys", default="", help="with --learn: re-learn only these keys, e.g. search_result,pos_qty,order_cancel")
    ap.add_argument("--login", metavar="USER", help="open that user's Chrome profile to log in")
    ap.add_argument("--selftest", action="store_true", help="dry-run: read positions + fill a BUY ticket (never submits)")
    ap.add_argument("--user", default="OWNER")
    ap.add_argument("--side", default="BUY", choices=["BUY", "SELL"], help="with --selftest: which ticket to fill (dry run)")
    ap.add_argument("--index", default="NIFTY")
    ap.add_argument("--strike", type=float, default=25000)
    ap.add_argument("--type", default="CE", choices=["CE", "PE"])
    ap.add_argument("--expiry", default="")
    ap.add_argument("--lot", type=int, default=75)
    ap.add_argument("--price", type=float, default=80.0)
    a = ap.parse_args()
    a.user = a.user.upper()
    from playwright.sync_api import sync_playwright
    if a.learn:
        return _learn(a)
    if a.login:
        with sync_playwright() as p:
            ctx, page = _launch(p, a.login.upper())
            page.goto(LOGIN_URL, wait_until="domcontentloaded")
            input("Log in in the Chrome window, then press Enter here to close (the session is kept)... ")
            ctx.close()
        return
    if a.selftest:
        DRY_RUN = True
        miss = missing_selectors()
        if miss:
            return print("Run --learn first. Missing:", ", ".join(miss))
        with sync_playwright() as p:
            ctx, page = _launch(p, a.user)
            page.goto(LOGIN_URL, wait_until="domcontentloaded")
            b = Broker(page, a.user)
            print("login:", b.ensure_login())
            job = dict(kind="BUY", index=a.index, symbol="TEST", strike=a.strike, typ=a.type, expiry=_to_date(a.expiry),
                       lot=a.lot, lot_size=a.lot, signal_px=a.price)
            try:
                print("positions:", b.read_positions())
                print("open qty for the test option:", b.open_qty(job))
            except Exception as e:
                print("POSITIONS FAILED:", e)
                print("screenshot:", b.shot("selftest_positions_fail"))
            print(f"filling the {a.side} ticket (dry run, nothing is submitted) ...")
            try:
                px = tick_round(a.price + BUY_OFFSET) if a.side == "BUY" else max(TICK, tick_round(a.price - SELL_OFFSETS[0]))
                print("ticket:", b.place_order(a.side, job, a.lot, px))
            except Exception as e:
                print("TICKET FAILED:", e)
                print("screenshot:", b.shot("selftest_fail"))
            ctx.close()
        return
    ap.print_help()


if __name__ == "__main__":
    _cli()
