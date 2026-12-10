"""
auth_proxy.py - login wall + one-device-per-ID + OWNER PANEL.

How it works
  Browser / tunnel  ->  auth_proxy (port 8011)  ->  your dashboard (127.0.0.1:8010)

  * Visitors must log in with a user ID and password.
  * Each ID can be signed in on ONE device at a time.
  * OWNER PANEL (open on THIS PC only):  http://127.0.0.1:8011/__owner
      - Create Link for User  : starts cloudflared and shows the public link
      - Create User           : type a User ID, password is generated automatically
                                (existing ID -> password is regenerated)
      - Reset Password        : type a User ID, new password is generated
      - Connected persons     : User ID, login time, logout time

Install:  pip install flask requests
Run:      python auth_proxy.py
"""
import atexit
import base64
import datetime as dt
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time

import requests
from flask import Flask, Response, jsonify, redirect, request

# ============================ EDIT THESE ============================
USERS = {                            # starting users (only added if not already saved)
    "SAKTHI": "Fideal143",
    "PAPA": "Emp#123",
}
OWNER_PASSWORD = "ChangeThisOwnerPass"   # <-- password for the owner panel. CHANGE IT.
UPSTREAM = "http://127.0.0.1:8010"   # your dashboard (keep it on 127.0.0.1)
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 8011                   # the tunnel points at THIS port
IDLE_SECONDS = 0                     # 0 = never log out automatically. An ID is still limited to ONE device.
SESSION_DAYS = 30                    # login cookie lifetime
MIN_PASSWORD = 8                     # minimum length of a user-chosen password
MAX_FAILS = 5                        # wrong passwords before a lockout
LOCK_SECONDS = 300                   # lockout length (5 minutes)

_HERE = os.path.dirname(os.path.abspath(__file__))
_CANDIDATES = [
    r"D:\Algo Trade Samco based\cloudflared\cloudflared-windows-amd64.exe",
    r"D:\Algo Trade Samco based\cloudflared-windows-amd64.exe",
    os.path.join(_HERE, "cloudflared-windows-amd64.exe"),
    os.path.join(_HERE, "..", "cloudflared", "cloudflared-windows-amd64.exe"),
]
CLOUDFLARED_EXE = next((c for c in _CANDIDATES if os.path.isfile(c)), _CANDIDATES[0])
# IMPORTANT: the tunnel must point at the PROXY port (8011), not the dashboard
# (8010) - otherwise users reach the dashboard without logging in.
TUNNEL_TARGET = "http://127.0.0.1:%d" % LISTEN_PORT
# --- dashboard (nifty_dashboard.py) that this panel can start / stop / restart and give the daily API keys to ---
DASHBOARD_DIR = ""                   # folder that contains nifty_dashboard.py ("" = look in the usual places)
DASHBOARD_ARGS = []                  # extra options, e.g. ["--tf", "15"]
AUTOSTART_DASHBOARD = False          # True = start the dashboard when this proxy starts
DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auth_data.json")
HISTORY_LIMIT = 500
# ====================================================================

COOKIE = "dash_session"
OWNER_COOKIE = "owner_session"
app = Flask(__name__)
lock = threading.RLock()
sessions = {}   # user -> {"token", "seen", "ip", "hist": entry}
fails = {}      # ip   -> [failed_count, locked_until]
owner_tokens = set()
db = {"users": {}, "history": [], "deleted": []}   # saved to DATA_FILE


# ------------------------ storage / passwords -----------------------
def _hash(password, salt_hex):
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 200_000
    ).hex()


ROLES = ("client", "owner")
KEEP = object()


def set_password(user, password, role=None, must_change=False, expires=KEEP):
    """role None = keep old role (new seed users = owner). must_change=True forces the user to pick their own password.
    expires = 'YYYY-MM-DD' (valid through that day) / None = never / KEEP = leave as it is."""
    salt = secrets.token_hex(16)
    rec = dict(db["users"].get(user, {}))
    rec.update(salt=salt, hash=_hash(password, salt), role=role or rec.get("role", "owner"), must_change=bool(must_change))
    if expires is not KEEP:
        rec["expires"] = expires
    db["users"][user] = rec


def user_role(user):
    return db["users"].get(user, {}).get("role", "owner")


def user_bt(user):
    """Back Test permission (owner panel -> "Back Test" tick).  Not set yet: owner-version IDs have it, client IDs do not."""
    rec = db["users"].get(user, {})
    if "backtest" in rec:
        return bool(rec["backtest"])
    return rec.get("role", "owner") == "owner"


DEFAULT_TABS = [dict(id="NIFTY", title="Nifty", kind="index"), dict(id="BANKNIFTY", title="Bank Nifty", kind="index"),
                dict(id="SENSEX", title="Sensex", kind="index"), dict(id="EQUITY", title="Equity", kind="extra")]
_tabs_cache = dict(t=0.0, data=None)


def available_tabs():
    """Tab list comes from the dashboard (/api/tabs) so a NEW tab added there shows up here automatically."""
    now = time.time()
    if _tabs_cache["data"] and now - _tabs_cache["t"] < 20:
        return _tabs_cache["data"]
    try:
        r = requests.get(UPSTREAM + "/api/tabs", timeout=2)
        data = [dict(id=str(x["id"]).upper(), title=str(x.get("title") or x["id"]), kind=x.get("kind", "extra")) for x in r.json()["tabs"]]
        if data:
            _tabs_cache.update(t=now, data=data)
            return data
    except Exception:
        pass
    return _tabs_cache["data"] or DEFAULT_TABS


def user_tabs(user):
    """None = every tab (old users / not restricted).  Otherwise the list of tab IDs this user may see."""
    t = db["users"].get(user, {}).get("tabs")
    return [str(x).upper() for x in t] if isinstance(t, list) else None


def clean_tabs(raw):
    """-> (list or None, error). Only known tabs are kept; at least one tab and at least one index tab are required."""
    if raw is None:
        return None, None
    av = available_tabs()
    ids = [t["id"] for t in av]
    sel = [str(x).upper() for x in raw if str(x).upper() in ids]
    if not sel:
        return None, "Tick at least one tab."
    if not any(t["id"] in sel and t["kind"] == "index" for t in av):
        return None, "Tick at least one index tab (Nifty / Bank Nifty / Sensex) - the other tabs need it."
    return (None if len(sel) == len(ids) else sel), None


def user_expired(user):
    exp = db["users"].get(user, {}).get("expires")
    return bool(exp) and dt.date.today().isoformat() > exp


def parse_date(v):
    try:
        return dt.date.fromisoformat(str(v).strip()).isoformat()
    except ValueError:
        return None


def check_password(user, password):
    rec = db["users"].get(user)
    if not rec:
        return False
    return hmac.compare_digest(rec["hash"], _hash(password, rec["salt"]))


def save_db():
    with lock:
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(db, f)
        os.replace(tmp, DATA_FILE)


def load_db():
    now = time.time()
    with lock:
        if os.path.exists(DATA_FILE):
            try:
                with open(DATA_FILE, encoding="utf-8") as f:
                    loaded = json.load(f)
                db["users"] = loaded.get("users", {})
                db["history"] = loaded.get("history", [])
                db["deleted"] = loaded.get("deleted", [])
            except (OSError, ValueError):
                pass
        for u, p in USERS.items():
            u = u.strip().upper()
            if u not in db["users"] and u not in db["deleted"]:
                set_password(u, p, expires=None)
        for e in db["history"]:          # proxy was stopped while they were in
            if e.get("logout") is None:
                e["logout"] = now
        save_db()


# ------------- AUTO-TRADE (Billa Money): per-user switches shared with billa_autotrader.py via two json files -------------
AT_FILE = os.path.join(_HERE, "autotrade_users.json")          # {USER: {allowed, enabled, lots:{NIFTY,BANKNIFTY,SENSEX}}}
AT_STATUS_FILE = os.path.join(_HERE, "autotrade_status.json")  # written by billa_autotrader.py (logged in? last order ...)
AT_MAX_LOTS = 5                                                # highest lots a user can pick (keep equal to MAX_LOTS_CAP in billa_autotrader.py)
AT_INDEXES = ("NIFTY", "BANKNIFTY", "SENSEX")
at_lock = threading.RLock()


def _at_read(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _at_write(d):
    with at_lock:
        tmp = AT_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        for _ in range(10):                      # the auto-trader may be reading the file at this very moment (Windows)
            try:
                os.replace(tmp, AT_FILE)
                return
            except PermissionError:
                time.sleep(0.1)


def at_get(user):
    rec = _at_read(AT_FILE).get(user, {})
    lots = rec.get("lots") or {}
    out = {}
    for i in AT_INDEXES:
        try:
            out[i] = max(0, min(int(lots.get(i, 0)), AT_MAX_LOTS))
        except (TypeError, ValueError):
            out[i] = 0
    return dict(allowed=bool(rec.get("allowed")), enabled=bool(rec.get("enabled")), lots=out)


def at_public(user):
    d = at_get(user)
    st = _at_read(AT_STATUS_FILE).get(user, {})
    d.update(logged_in=st.get("logged_in"), last=st.get("last"), msg=st.get("msg"), dry_run=st.get("dry_run"),
             worker=bool(st.get("worker")), status_age=(time.time() - st["ts"]) if st.get("ts") else None)
    return d


def at_set_allowed(user, allowed):
    with at_lock:
        d = _at_read(AT_FILE)
        rec = d.get(user, {})
        rec["allowed"] = bool(allowed)
        if not allowed:
            rec["enabled"] = False                # taking the permission away also switches it off
        d[user] = rec
        _at_write(d)


def gen_password():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(10))


def valid_user_id(u):
    return bool(re.fullmatch(r"[A-Za-z0-9_.-]{2,32}", u))


# ---------------------------- helpers -------------------------------
def client_ip():
    return request.headers.get("CF-Connecting-IP") or request.remote_addr


def secure_request():
    return request.headers.get("X-Forwarded-Proto", "http") == "https"


def end_session(user, when):
    """Remove a session and stamp its logout time. Call with lock held."""
    s = sessions.pop(user, None)
    if s:
        s["hist"]["logout"] = when
        save_db()


def current_user():
    """Return the logged-in user for this request, or None."""
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    now = time.time()
    with lock:
        found = None
        for user, s in sessions.items():
            if hmac.compare_digest(s["token"], token):
                found = user
                break
        if found is None:
            return None
        if IDLE_SECONDS and now - sessions[found]["seen"] > IDLE_SECONDS:
            end_session(found, sessions[found]["seen"])
            return None
        if user_expired(found):
            end_session(found, now)
            return None
        sessions[found]["seen"] = now
        return found


def sweeper():
    """Stamp logout time for tabs that were closed (idle timeout)."""
    while True:
        time.sleep(15)
        now = time.time()
        with lock:
            for user, s in list(sessions.items()):
                if IDLE_SECONDS and now - s["seen"] > IDLE_SECONDS:
                    end_session(user, s["seen"])
                elif user_expired(user):
                    end_session(user, now)


def is_locked(ip):
    with lock:
        rec = fails.get(ip)
        return bool(rec and rec[1] > time.time())


def record_fail(ip):
    with lock:
        rec = fails.setdefault(ip, [0, 0])
        rec[0] += 1
        if rec[0] >= MAX_FAILS:
            rec[0] = 0
            rec[1] = time.time() + LOCK_SECONDS


def clear_fails(ip):
    with lock:
        fails.pop(ip, None)


# --------------------------- login page -----------------------------
LOGIN_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><link rel="manifest" href="/manifest.webmanifest"><meta name="theme-color" content="#0b0f14"><meta name="mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"><meta name="apple-mobile-web-app-title" content="PAISAGATE"><link rel="apple-touch-icon" href="/pg-icon-192.png"><link rel="icon" type="image/png" href="/pg-icon-192.png">
<title>Sign in - PAISAGATE</title>
<style>
  :root { --bg:#0d1117; --card:#161b22; --line:#30363d; --text:#e6edf3;
          --muted:#8b949e; --accent:#2ea98f; --err:#f0616d; }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body { background: var(--bg); color: var(--text);
         font: 15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif;
         display: flex; align-items: center; justify-content: center; padding: 16px; }
  .card { width: 100%; max-width: 360px; background: var(--card);
          border: 1px solid var(--line); border-radius: 10px; padding: 28px; }
  h1 { font-size: 20px; margin: 0 0 4px; font-weight: 600; }
  p.sub { margin: 0 0 20px; color: var(--muted); font-size: 13px; }
  label { display: block; font-size: 13px; color: var(--muted); margin: 14px 0 6px; }
  input { width: 100%; padding: 10px 12px; background: var(--bg); color: var(--text);
          border: 1px solid var(--line); border-radius: 6px; font-size: 15px; }
  input:focus-visible, button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  button { width: 100%; margin-top: 22px; padding: 11px; border: 0; border-radius: 6px;
           background: var(--accent); color: #06130f; font-weight: 600; font-size: 15px; cursor: pointer; }
  .msg { margin: 0 0 6px; padding: 10px 12px; border-radius: 6px; font-size: 13px;
         color: var(--err); background: rgba(240,97,109,.1); border: 1px solid rgba(240,97,109,.35); }
</style>
</head>
<body>
  <div class="card">
    <h1>PAISAGATE</h1>
    <p class="sub">Sign in with your user ID and password.</p>
    __MSG__
    <form method="post" action="/__login">
      <label for="user">User ID</label>
      <input id="user" name="user" autocomplete="username" autofocus required>
      <label for="password">Password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" required>
      <button type="submit">Log in</button>
    </form>
  </div>
</body>
</html>"""


CHANGE_HTML = LOGIN_HTML.split("<body>")[0] + """<body>
  <div class="card">
    <h1>Set your own password</h1>
    <p class="sub">Choose a new password to continue (minimum 8 characters).</p>
    __MSG__
    <form method="post" action="/__change_password">
      <label for="np1">New password</label>
      <input id="np1" name="np1" type="password" autocomplete="new-password" required minlength="8" autofocus>
      <label for="np2">Repeat new password</label>
      <input id="np2" name="np2" type="password" autocomplete="new-password" required minlength="8">
      <button type="submit">Save password</button>
    </form>
  </div>
</body>
</html>"""


def change_page(msg=""):
    block = '<div class="msg" role="alert">%s</div>' % html.escape(msg) if msg else ""
    return CHANGE_HTML.replace("__MSG__", block)


def login_page(msg=""):
    block = '<div class="msg" role="alert">%s</div>' % html.escape(msg) if msg else ""
    return LOGIN_HTML.replace("__MSG__", block)


# ------------------- widget injected into dashboard ------------------
WIDGET = """
<div id="dash-auth" style="position:fixed;left:12px;bottom:12px;z-index:2147483647;display:flex;gap:10px;align-items:center;background:#161b22;border:1px solid #30363d;border-radius:999px;padding:5px 6px 5px 14px;font:12px system-ui,sans-serif;color:#c9d1d9;box-shadow:0 2px 8px rgba(0,0,0,.45)">
  <span>Signed in as <b>__USER__</b></span>
  <a href="/__change_password" style="color:#8b949e;text-decoration:none">Password</a>
  <form method="post" action="/__logout" style="margin:0">
    <button type="submit" style="background:#f0616d;color:#1a0507;border:0;border-radius:999px;padding:5px 12px;font:600 12px system-ui,sans-serif;cursor:pointer">Log out</button>
  </form>
</div>
<script>
(function () {
  var f = window.fetch;
  if (f) {
    window.fetch = function () {
      return f.apply(this, arguments).then(function (r) {
        if (r.status === 401) { location.href = "/__login"; }
        return r;
      });
    };
  }
  setInterval(function () { fetch("/__ping").catch(function () {}); }, 30000);
})();
</script>
"""


AT_WIDGET = r"""
<div id="pgat-btn" style="position:fixed;left:12px;bottom:58px;z-index:2147483646;background:#161b22;border:1px solid #30363d;border-radius:999px;padding:6px 14px;font:600 12px system-ui,sans-serif;color:#e6edf3;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,.45)">&#9889; Auto-trade <span id="pgat-dot" style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#6e7681;margin-left:4px"></span></div>
<div id="pgat-box" style="display:none;position:fixed;left:12px;bottom:96px;z-index:2147483646;width:290px;background:#161b22;border:1px solid #30363d;border-radius:12px;padding:14px;font:13px system-ui,sans-serif;color:#e6edf3;box-shadow:0 6px 20px rgba(0,0,0,.55)">
  <div style="font-weight:700;margin-bottom:8px">Auto-trade &middot; Billa Money</div>
  <div id="pgat-st" style="font-size:12px;color:#8b949e;margin-bottom:10px"></div>
  <label style="display:flex;gap:8px;align-items:center;margin-bottom:10px;font-weight:600"><input type="checkbox" id="pgat-on" style="width:18px;height:18px"> Enable auto-trade</label>
  <div id="pgat-rows"></div>
  <div style="font-size:11px;color:#8b949e;margin:8px 0">Only the lots you pick here are ordered. &ldquo;Off&rdquo; = no auto order for that index.</div>
  <div style="display:flex;gap:8px;align-items:center"><button id="pgat-save" style="background:#2ea98f;color:#06130f;border:0;border-radius:6px;padding:7px 14px;font:700 13px system-ui,sans-serif;cursor:pointer">Save</button><span id="pgat-msg" style="font-size:12px"></span></div>
</div>
<script>
(function () {
  var MAX = __MAX__, NAMES = [["NIFTY", "Nifty"], ["BANKNIFTY", "Bank Nifty"], ["SENSEX", "Sensex"]], sels = {}, open = false, busy = false;
  function $(i) { return document.getElementById(i); }
  var rows = $("pgat-rows");
  NAMES.forEach(function (n) {
    var r = document.createElement("div"); r.style.cssText = "display:flex;justify-content:space-between;align-items:center;margin:6px 0";
    var l = document.createElement("span"); l.textContent = n[1];
    var s = document.createElement("select"); s.style.cssText = "background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:6px;padding:5px 8px;font-size:13px";
    for (var i = 0; i <= MAX; i++) { var o = document.createElement("option"); o.value = i; o.textContent = i === 0 ? "Off" : i + (i === 1 ? " lot" : " lots"); s.appendChild(o); }
    sels[n[0]] = s; r.appendChild(l); r.appendChild(s); rows.appendChild(r);
  });
  function show(d) {
    $("pgat-on").checked = !!d.enabled;
    NAMES.forEach(function (n) { sels[n[0]].value = d.lots[n[0]] || 0; });
    var st = [];
    if (d.dry_run === true) st.push("TEST MODE - no real orders are placed");
    if (d.enabled && d.logged_in === false) st.push("Billa Money is not logged in - the owner has to log in");
    else if (d.enabled && d.logged_in) st.push("Billa Money connected");
    if (d.last) st.push("Last: " + d.last);
    $("pgat-st").textContent = st.join(" | ");
    $("pgat-dot").style.background = !d.enabled ? "#6e7681" : (d.logged_in === false ? "#f0616d" : "#3fb950");
  }
  function load() {
    if (busy) return;
    fetch("/__autotrade").then(function (r) { return r.json(); }).then(function (d) { if (!d.error) show(d); }).catch(function () {});
  }
  $("pgat-btn").onclick = function () { open = !open; $("pgat-box").style.display = open ? "block" : "none"; if (open) load(); };
  $("pgat-save").onclick = function () {
    var lots = {}; NAMES.forEach(function (n) { lots[n[0]] = parseInt(sels[n[0]].value, 10) || 0; });
    var on = $("pgat-on").checked, any = NAMES.some(function (n) { return lots[n[0]] > 0; });
    if (on && !any) { $("pgat-msg").style.color = "#f0616d"; $("pgat-msg").textContent = "Pick lots for at least one index."; return; }
    busy = true;
    fetch("/__autotrade", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled: on, lots: lots }) })
      .then(function (r) { return r.json(); }).then(function (d) {
        busy = false; var m = $("pgat-msg");
        if (d.error) { m.style.color = "#f0616d"; m.textContent = d.error; return; }
        m.style.color = "#3fb950"; m.textContent = on ? "Saved - auto-trade ON" : "Saved - auto-trade OFF"; show(d);
      }).catch(function () { busy = false; });
  };
  setInterval(function () { if (open) load(); }, 15000);
  load();
})();
</script>
"""


# ----------------------------- routes -------------------------------


@app.route("/__autotrade", methods=["GET", "POST"])
def autotrade_api():
    """The logged-in user's own auto-trade switch + lots (only when the owner has ticked 'Allow' for this ID)."""
    user = current_user()
    if not user:
        return Response("Login required", 401)
    if db["users"].get(user, {}).get("must_change"):
        return Response("Password change required", 403)
    if request.method == "POST":
        if not request.is_json:
            return jsonify(error="Bad request"), 400
        data = request.get_json(silent=True) or {}
        with at_lock:
            d = _at_read(AT_FILE)
            rec = d.get(user, {})
            if not rec.get("allowed"):
                return jsonify(error="Auto-trade is not allowed for your ID. Ask the owner."), 403
            lots = {}
            for i in AT_INDEXES:
                try:
                    n = int((data.get("lots") or {}).get(i, 0))
                except (TypeError, ValueError):
                    n = 0
                lots[i] = max(0, min(n, AT_MAX_LOTS))        # exactly what the user picked, never above the cap
            rec["lots"], rec["enabled"], rec["updated"] = lots, bool(data.get("enabled")), time.time()
            d[user] = rec
            _at_write(d)
    out = at_public(user)
    if not out["allowed"]:
        return jsonify(error="Auto-trade is not allowed for your ID."), 403
    out["max_lots"] = AT_MAX_LOTS
    return jsonify(out)
@app.route("/__login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if current_user():
            return redirect("/")
        return login_page()

    ip = client_ip()
    if is_locked(ip):
        return login_page("Too many failed attempts. Try again in a few minutes."), 429

    user = request.form.get("user", "").strip().upper()
    password = request.form.get("password", "")
    with lock:
        ok = check_password(user, password)
    if not ok:
        record_fail(ip)
        return login_page("Wrong user ID or password."), 401
    clear_fails(ip)
    with lock:
        expired = user_expired(user)
    if expired:
        return login_page("This ID has expired. Please contact the owner to extend it."), 403

    now = time.time()
    with lock:
        s = sessions.get(user)
        if s and (not IDLE_SECONDS or now - s["seen"] <= IDLE_SECONDS):
            mine = request.cookies.get(COOKIE)
            if mine and hmac.compare_digest(s["token"], mine):
                return redirect("/")          # same browser, already signed in
            return login_page(
                "This ID is already signed in on another device. "
                "Log out there first, or ask the owner to log it out."
            ), 409
        if s:
            end_session(user, s["seen"])
        token = secrets.token_urlsafe(32)
        entry = {"user": user, "login": now, "logout": None, "ip": ip}
        db["history"].append(entry)
        del db["history"][:-HISTORY_LIMIT]
        sessions[user] = {"token": token, "seen": now, "ip": ip, "hist": entry}
        save_db()

    resp = redirect("/")
    resp.set_cookie(COOKIE, token, httponly=True, samesite="Lax", secure=secure_request(), max_age=SESSION_DAYS * 86400)
    return resp


@app.route("/__logout", methods=["POST"])
def logout():
    token = request.cookies.get(COOKIE)
    with lock:
        for user, s in list(sessions.items()):
            if token and hmac.compare_digest(s["token"], token):
                end_session(user, time.time())
    resp = redirect("/__login", code=303)
    resp.delete_cookie(COOKIE)
    return resp


@app.route("/__change_password", methods=["GET", "POST"])
def change_password():
    user = current_user()
    if not user:
        return redirect("/__login")
    if request.method == "GET":
        return change_page()
    p1, p2 = request.form.get("np1", ""), request.form.get("np2", "")
    if len(p1) < MIN_PASSWORD:
        return change_page("Password must be at least %d characters." % MIN_PASSWORD), 400
    if p1 != p2:
        return change_page("The two passwords do not match."), 400
    with lock:
        if check_password(user, p1):
            return change_page("Choose a password different from the current one."), 400
        set_password(user, p1, must_change=False)
        save_db()
    return redirect("/", code=303)


@app.route("/__ping")
def ping():
    if current_user():
        return "ok"
    return "", 401


# ============================ OWNER PANEL ===========================
tunnel = {"proc": None, "url": None, "status": "stopped"}
tlock = threading.Lock()
TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def _read_tunnel(proc):
    for line in proc.stdout:
        m = TUNNEL_RE.search(line)
        if m and m.group(0) != "https://api.trycloudflare.com":
            with tlock:
                if tunnel["proc"] is proc:
                    tunnel["url"] = m.group(0)
                    tunnel["status"] = "running"
    with tlock:
        if tunnel["proc"] is proc:
            tunnel["proc"] = None
            tunnel["url"] = None
            tunnel["status"] = "stopped"


def start_tunnel():
    with tlock:
        p = tunnel["proc"]
        if p and p.poll() is None:
            return
        tunnel["url"] = None
        tunnel["status"] = "starting"
        try:
            proc = subprocess.Popen(
                [CLOUDFLARED_EXE, "tunnel", "--url", TUNNEL_TARGET],
                cwd=os.path.dirname(CLOUDFLARED_EXE) or None,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as e:
            tunnel["proc"] = None
            tunnel["status"] = "error: %s" % e
            return
        tunnel["proc"] = proc
    threading.Thread(target=_read_tunnel, args=(proc,), daemon=True).start()


def stop_tunnel():
    with tlock:
        p = tunnel["proc"]
        tunnel["proc"] = None
        tunnel["url"] = None
        tunnel["status"] = "stopped"
    if p and p.poll() is None:
        p.terminate()


atexit.register(stop_tunnel)


# ------------------------- dashboard control ------------------------
dash = {"proc": None, "log": None}
dlock = threading.Lock()


def dash_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    cands = [DASHBOARD_DIR] if DASHBOARD_DIR else [os.path.dirname(here), here, os.path.join(os.path.dirname(here), "..")]
    for c in cands:
        if c and os.path.isfile(os.path.join(c, "nifty_dashboard.py")):
            return os.path.abspath(c)
    return None


def dash_log_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.log")


def start_dash():
    d = dash_dir()
    if not d:
        return "nifty_dashboard.py not found - set DASHBOARD_DIR at the top of auth_proxy.py"
    with dlock:
        p = dash["proc"]
        if p and p.poll() is None:
            return None
        port = UPSTREAM.rsplit(":", 1)[-1].strip("/")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        try:
            logf = open(dash_log_path(), "w", encoding="utf-8", errors="replace")
            dash["proc"] = subprocess.Popen(
                [sys.executable, "nifty_dashboard.py", "--port", port, "--no-browser"] + list(DASHBOARD_ARGS),
                cwd=d, stdout=logf, stderr=subprocess.STDOUT, env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            dash["log"] = logf
        except OSError as e:
            dash["proc"] = None
            return "could not start: %s" % e
    return None


def stop_dash():
    with dlock:
        p = dash["proc"]
        dash["proc"] = None
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()


atexit.register(stop_dash)


def dash_status():
    d = dash_dir()
    p = dash["proc"]
    mine = bool(p and p.poll() is None)
    reachable = False
    try:
        requests.get(UPSTREAM + "/client", timeout=1)
        reachable = True
    except requests.RequestException:
        pass
    if mine:
        status = "running" if reachable else "starting..."
    elif reachable:
        status = "running (started OUTSIDE this panel - close that window, then press Start here)"
    else:
        status = "stopped" if not p else "stopped (exited - see log)"
    tail, login = [], ""
    try:
        with open(dash_log_path(), encoding="utf-8", errors="replace") as f:
            tail = [x.rstrip() for x in f.readlines()[-25:]]
    except OSError:
        pass
    for x in tail:
        if "Samco login OK" in x:
            login = "ok"
        elif "login failed" in x.lower():
            login = "failed"
    hint = ""
    kf = os.path.join(d, "samco_keys.json") if d else ""
    if kf and os.path.isfile(kf):
        try:
            with open(kf, encoding="utf-8") as f:
                hint = "..." + json.load(f).get("api_key", "")[-4:]
        except (OSError, ValueError):
            pass
    return dict(status=status, dir=d, log=tail, login=login, key_hint=hint)


# ------------------------- Telegram alerts -------------------------
# Owner adds NAME + MOBILE NUMBER in the panel. The person opens the bot, presses START and taps "Share my number";
# the bot matches that number to the registered one and remembers the chat. nifty_dashboard.py reads telegram.json
# (same folder as nifty_dashboard.py) and sends every BUY / SELL entry to the linked people.
tg = {"token": "", "enabled": True, "recipients": [], "bot": ""}
tglock = threading.Lock()
tg_gen = [0]
tg_pending = {}                                   # activation code -> {chat, ts}   (customer pressed START without a personal link)


def tg_file():
    d = dash_dir()
    return os.path.join(d, "telegram.json") if d else None


def tg_load():
    f = tg_file()
    if not f or not os.path.isfile(f):
        return
    try:
        with open(f, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return
    with tglock:
        tg["token"] = d.get("token", "")
        tg["enabled"] = bool(d.get("enabled", True))
        tg["recipients"] = d.get("recipients", [])
        tg["bot"] = d.get("bot", "")
        for r in tg["recipients"]:
            r.setdefault("invite", secrets.token_hex(8))
        tg_save()


def tg_save():                                   # caller holds tglock
    f = tg_file()
    if not f:
        return False
    tmp = f + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({k: tg[k] for k in ("token", "enabled", "recipients", "bot")}, fh)
    os.replace(tmp, f)
    return True


def digits(v):
    return re.sub(r"\D", "", str(v))


def tg_api(method, **payload):
    with tglock:
        token = tg["token"]
    if not token:
        return None
    try:
        r = requests.post("https://api.telegram.org/bot%s/%s" % (token, method), json=payload,
                          timeout=int(payload.get("timeout", 0)) + 15)
        return r.json()
    except (requests.RequestException, ValueError):
        return None


def tg_send(chat_id, text, markup=None):
    extra = {"reply_markup": markup} if markup else {}
    return tg_api("sendMessage", chat_id=chat_id, text=text, **extra)


def tg_send_photo(chat_id, photo, caption=""):
    """photo = raw image bytes (first upload) or a Telegram file_id string (re-use). Returns Telegram's JSON or None."""
    with tglock:
        token = tg["token"]
    if not token:
        return None
    url = "https://api.telegram.org/bot%s/sendPhoto" % token
    try:
        if isinstance(photo, (bytes, bytearray)):
            r = requests.post(url, data=dict(chat_id=chat_id, caption=caption), files=dict(photo=("image.jpg", bytes(photo))), timeout=60)
        else:
            r = requests.post(url, json=dict(chat_id=chat_id, photo=photo, caption=caption), timeout=30)
        return r.json()
    except (requests.RequestException, ValueError):
        return None


def tg_link_by_invite(chat, token):
    """Personal invite link (https://t.me/<bot>?start=<token>): one tap on START links this chat. The token works once."""
    name = None
    with tglock:
        for r in tg["recipients"]:
            if r.get("invite") and secrets.compare_digest(str(r["invite"]), token):
                r["chat_id"], r["linked_at"], r["invite"], name = chat, int(time.time()), secrets.token_hex(8), r["name"]
                tg_save()
                break
    if name:
        tg_send(chat, "✅ Linked, %s. You will get PAISAGATE BUY / SELL alerts here.\nSend /stop to pause them." % name)
    return bool(name)


def tg_handle(m):
    chat_info = m.get("chat") or {}
    chat, frm = chat_info.get("id"), (m.get("from") or {}).get("id")
    if not chat or chat_info.get("type") != "private":
        return
    text = (m.get("text") or "").strip()
    c = m.get("contact")
    if c:
        if c.get("user_id") != frm:                                 # somebody else's contact card -> refuse
            tg_send(chat, "Please use the button to share YOUR OWN number.")
            return
        num = digits(c.get("phone_number", ""))[-10:]
        name = None
        with tglock:
            for r in tg["recipients"]:
                if digits(r["mobile"])[-10:] == num:
                    r["chat_id"], r["linked_at"], name = chat, int(time.time()), r["name"]
                    tg_save()
                    break
        if name:
            tg_send(chat, "✅ Linked, %s. You will get PAISAGATE BUY / SELL alerts here.\nSend /stop to pause them." % name,
                    {"remove_keyboard": True})
        else:
            tg_send(chat, "This mobile number is not registered. Please contact the owner.", {"remove_keyboard": True})
    elif text.startswith("/start") and len(text.split()) > 1 and tg_link_by_invite(chat, text.split(None, 1)[1].strip()):
        pass
    elif text.startswith("/start"):
        code = None
        with tglock:
            now = time.time()
            for k in [k for k, v in tg_pending.items() if now - v["ts"] > 86400]:
                tg_pending.pop(k, None)
            code = next((k for k, v in tg_pending.items() if v["chat"] == chat), None)
            while not code:
                c_ = str(secrets.randbelow(900000) + 100000)
                if c_ not in tg_pending:
                    code = c_
                    tg_pending[code] = {"chat": chat, "ts": now}
        tg_send(chat, "Welcome to PAISAGATE alerts.\n\nYour activation code is:  %s\n\nPlease tell this code to your advisor. "
                      "Your alerts start as soon as he enters it." % code)
    elif text.startswith("/stop"):
        with tglock:
            for r in tg["recipients"]:
                if r.get("chat_id") == chat:
                    r["chat_id"] = None
            tg_save()
        tg_send(chat, "Alerts paused. Send /start to switch them on again.")


def tg_poll(gen):
    offset = 0
    while gen == tg_gen[0]:
        res = tg_api("getUpdates", offset=offset, timeout=25, allowed_updates=["message"])
        if not res or not res.get("ok"):
            time.sleep(5)
            continue
        for u in res.get("result", []):
            offset = u["update_id"] + 1
            try:
                tg_handle(u.get("message") or {})
            except Exception as e:                                   # never let one bad message stop the bot
                print("telegram handler error:", e)


def tg_restart():
    tg_gen[0] += 1
    threading.Thread(target=tg_poll, args=(tg_gen[0],), daemon=True).start()


def tg_boot():
    tg_load()
    if tg["token"]:
        tg_restart()


def tg_public():
    with tglock:
        return dict(token_set=bool(tg["token"]), bot=tg["bot"], enabled=tg["enabled"], dir_ok=bool(dash_dir()),
                    recipients=[dict(name=r["name"], mobile=r["mobile"], linked=bool(r.get("chat_id")),
                                     link=("https://t.me/%s?start=%s" % (tg["bot"], r.get("invite")) if tg["bot"] and r.get("invite") else ""))
                                for r in tg["recipients"]])


def owner_guard():
    """Owner panel is for this PC only, and needs the owner password."""
    came_via_tunnel = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For")
    if request.remote_addr not in ("127.0.0.1", "::1") or came_via_tunnel:
        return Response("Not found", 404)
    tok = request.cookies.get(OWNER_COOKIE, "")
    with lock:
        authed = any(hmac.compare_digest(tok, t) for t in owner_tokens) if tok else False
    if not authed:
        return Response("Owner login required", 401)
    return None


OWNER_LOGIN_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><link rel="manifest" href="/manifest.webmanifest"><meta name="theme-color" content="#0b0f14"><meta name="mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"><meta name="apple-mobile-web-app-title" content="PAISAGATE"><link rel="apple-touch-icon" href="/pg-icon-192.png"><link rel="icon" type="image/png" href="/pg-icon-192.png"><title>Owner login</title>
<style>
body{background:#0d1117;color:#e6edf3;font:15px system-ui,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
.c{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:28px;width:340px}
h1{font-size:20px;margin:0 0 16px}input{width:100%;box-sizing:border-box;padding:10px;background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:6px;font-size:15px}
button{width:100%;margin-top:16px;padding:11px;border:0;border-radius:6px;background:#2ea98f;color:#06130f;font-weight:600;font-size:15px;cursor:pointer}
.m{color:#f0616d;font-size:13px;margin-bottom:10px}
</style></head><body><form class="c" method="post" action="/__owner/login">
<h1>Owner panel</h1>__MSG__
<input name="password" type="password" placeholder="Owner password" autofocus required>
<button type="submit">Open panel</button></form></body></html>"""

OWNER_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><link rel="manifest" href="/manifest.webmanifest"><meta name="theme-color" content="#0b0f14"><meta name="mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"><meta name="apple-mobile-web-app-title" content="PAISAGATE"><link rel="apple-touch-icon" href="/pg-icon-192.png"><link rel="icon" type="image/png" href="/pg-icon-192.png"><title>PAISAGATE - Owner panel</title>
<style>
:root{--bg:#0d1117;--card:#161b22;--line:#30363d;--text:#e6edf3;--muted:#8b949e;--accent:#2ea98f;--err:#f0616d}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;padding:20px}
.wrap{max-width:1000px;margin:0 auto}
header{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}
h1{font-size:20px;margin:0}h2{font-size:15px;margin:0 0 12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px;margin-bottom:16px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input[type=text]{flex:1;min-width:180px;padding:9px 11px;background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:6px;font-size:14px}
input[type=date],select{padding:7px 9px;background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:6px;font-size:13px;color-scheme:dark}
button{padding:9px 16px;border:0;border-radius:6px;background:var(--accent);color:#06130f;font-weight:600;cursor:pointer;font-size:14px}
button.alt{background:#30363d;color:var(--text)}button.danger{background:var(--err);color:#1a0507}
button.sm{padding:5px 10px;font-size:12px}
a.btnlink{display:inline-block;padding:9px 16px;border-radius:6px;background:#5b9bf5;color:#06101f;text-decoration:none;font-weight:700;font-size:14px}
.muted{color:var(--muted);font-size:13px}.status{margin-top:8px}
.out{margin-top:12px;padding:10px 12px;background:var(--bg);border:1px dashed var(--line);border-radius:6px;font-family:ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-all}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);font-size:13px;white-space:nowrap}
th{color:var(--muted);font-weight:600}.on{color:#3fb950;font-weight:600}.away{color:#f5c542;font-weight:600}.bad{color:var(--err);font-weight:600}
.scroll{overflow-x:auto}.acts{display:flex;gap:6px}
.tabchk label{margin-right:14px;white-space:nowrap}.tabchk input{width:auto;margin-right:4px}
.vscroll{overflow:auto;-webkit-overflow-scrolling:touch;border:1px solid var(--line);border-radius:6px}
.vscroll table{min-width:max-content}.vscroll thead th{position:sticky;top:0;background:var(--card);z-index:2;box-shadow:0 1px 0 var(--line)}
/* Freeze first column (User ID) like Excel Freeze Panes */
.vscroll th:first-child,.vscroll td:first-child{position:sticky;left:0;background:var(--card);z-index:1;box-shadow:1px 0 0 var(--line)}
.vscroll thead th:first-child{z-index:3;box-shadow:1px 0 0 var(--line),0 1px 0 var(--line)}
/* user table: checkbox column (1st) + User ID (2nd) both stay frozen */
#uscroll th:first-child,#uscroll td:first-child{width:40px;min-width:40px;max-width:40px;text-align:center;padding-left:6px;padding-right:6px}
#uscroll th:nth-child(2),#uscroll td:nth-child(2){position:sticky;left:40px;background:var(--card);z-index:1;box-shadow:1px 0 0 var(--line)}
#uscroll thead th:nth-child(2){z-index:3;box-shadow:1px 0 0 var(--line),0 1px 0 var(--line)}
#uscroll input.usel,#usall{width:18px;height:18px;cursor:pointer}
.bulk{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px;padding:8px;border:1px dashed var(--line);border-radius:6px}
.bulk .sep{width:1px;height:22px;background:var(--line);margin:0 4px}
</style></head><body><div class="wrap">
<header><h1>Owner panel</h1>
<form method="post" action="/__owner/logout" style="margin:0"><button class="alt" type="submit">Owner log out</button></form></header>

<div class="card"><h2>1. Daily API keys (Samco) &amp; Dashboard</h2>
<div class="row"><span class="muted" id="dstat">Dashboard: ...</span></div>
<div class="row" style="margin-top:10px"><input type="text" id="akey" placeholder="API Key" autocomplete="off">
<input type="text" id="asec" placeholder="API Secret" autocomplete="off"></div>
<div class="row" style="margin-top:10px"><button id="dkeys">Save keys &amp; restart dashboard</button>
<button class="alt" id="dstart">Start</button><button class="alt" id="dstop">Stop</button><button class="alt" id="drestart">Restart</button></div>
<div class="muted status" id="dmsg"></div>
<div class="out" id="dlog" style="max-height:200px;overflow:auto;font-size:12px"></div></div>

<div class="card"><h2>2. Create link for user</h2>
<div class="row"><button id="mk">Create Link for User</button><button id="stop" class="alt">Stop link</button></div>
<div class="status muted" id="tstat">Tunnel: stopped</div>
<div class="row" style="margin-top:10px"><input type="text" id="link" readonly placeholder="Created link will appear here">
<button class="alt" id="cplink">Copy</button></div></div>

<div class="card"><h2>3. Create user / Reset password</h2>
<div class="row"><input type="text" id="uid" placeholder="User ID" autocomplete="off">
<button id="create">Create</button><button id="reset" class="danger">Reset password</button></div>
<div class="row" style="margin-top:10px"><span class="muted">Dashboard version:</span>
<label><input type="radio" name="role" value="client" checked> Client version</label>
<label><input type="radio" name="role" value="owner"> Owner version</label>
<span class="muted" style="margin-left:14px">Expiry date (required):</span><input type="date" id="exp"></div>
<div class="row" style="margin-top:10px"><span class="muted">Tabs this user can see:</span><span id="tabbox" class="tabchk"></span></div>
<div class="muted status">Create: new ID gets a new password (the user MUST change it at first login); an existing ID gets a fresh password, version and expiry. Reset: only for existing IDs, keeps version and expiry. Password is generated automatically and shown once.</div>
<div class="out" id="cred" style="display:none"></div>
<div class="row" style="margin-top:8px"><button class="alt" id="cpall" style="display:none">Copy link + ID + password</button></div></div>

<div class="card"><h2>4. Users</h2>
<div class="row" style="margin-bottom:8px"><input type="text" id="usearch" placeholder="&#128269; Find user ID - type to bring that user to the top" autocomplete="off"><button class="alt" id="usearchclr">Clear</button></div>
<div class="muted" id="ucount" style="margin-bottom:8px">Total users: 0</div>
<div class="bulk" id="bulkbar"><b id="selcount">Selected: 0</b>
<button class="sm alt" id="bsel">Select</button><button class="sm alt" id="bclr">Clear</button><span class="sep"></span>
<button class="sm danger" data-bulk="reset">Reset password</button><button class="sm alt" data-bulk="kick">Logout</button><span class="sep"></span>
<button class="sm" data-bulk="at_on">Auto-trade: Allow</button><button class="sm alt" data-bulk="at_off">Auto-trade: Block</button>
<button class="sm" data-bulk="bt_on">Back Test: Allow</button><button class="sm alt" data-bulk="bt_off">Back Test: Block</button><span class="sep"></span>
<input type="date" id="bexp" style="width:auto"><button class="sm alt" data-bulk="exp">Set expiry</button><span class="sep"></span>
<button class="sm danger" data-bulk="del">Delete</button></div>
<div class="out" id="bout" style="display:none;margin:0 0 8px 0;max-height:220px;overflow:auto"></div>
<div class="row" style="margin:0 0 8px 0"><button class="alt sm" id="bcopy" style="display:none">Copy all (ID + password)</button></div>
<div class="vscroll" id="uscroll"><table><thead><tr><th><input type="checkbox" id="usall" title="Select all (shown users)"></th><th>User ID</th><th>Version</th><th>Status</th><th>Login time</th><th>Logout time</th><th>Expiry date</th><th>Tabs</th><th>Auto-trade</th><th>Back Test</th><th>Actions</th></tr></thead>
<tbody id="urows"><tr><td colspan="11" class="muted">No users</td></tr></tbody></table></div>
<div class="muted status">Connected users are listed first. Change the expiry date (or version) and press Save to extend. Force logout frees an ID that is stuck on another device.</div></div>

<div class="card"><h2>5. Telegram alerts (BUY / SELL calls)</h2>
<div class="muted" id="tgstat">Telegram: ...</div>
<div class="row" style="margin-top:10px"><a class="btnlink" href="https://t.me/BotFather" target="_blank" rel="noopener">1. Open BotFather</a>
<input type="text" id="tgtoken" placeholder="2. Paste the bot token here" autocomplete="off">
<button id="tgsave">3. Save token</button><button class="alt" id="tgtoggle">Turn alerts OFF</button></div>
<div class="status" id="tgwarn" style="display:none;color:#f0616d;font-weight:600;line-height:1.7"></div>
<div class="row" style="margin-top:10px"><input type="text" id="tgname" placeholder="Name" autocomplete="off">
<input type="text" id="tgmobile" placeholder="Mobile (e.g. 9876543210)" autocomplete="off"><button id="tgadd">Add person</button></div>
<div class="row" style="margin-top:14px"><input type="text" id="tgsearch" placeholder="&#128269; Find by name or mobile - type to bring that person to the top" autocomplete="off"><button class="alt" id="tgsearchclr">Clear</button></div>
<div class="scroll" style="margin-top:10px"><table><thead><tr><th style="width:56px"><label title="Select all linked people"><input type="checkbox" id="tgall"> All</label></th><th>Name</th><th>Mobile</th><th>Status</th><th>Actions</th></tr></thead>
<tbody id="tgrows"><tr><td colspan="5" class="muted">Nobody added yet</td></tr></tbody></table></div>
<div class="out" id="tginv" style="display:none"></div>
<div style="margin-top:14px"><div class="muted" id="tgselcount" style="margin-bottom:6px">Message to ticked people (0 selected)</div>
<textarea id="tgmsgbox" rows="4" placeholder="Type your message here (or paste a screenshot with Ctrl+V), tick the people above, then press Send to ticked" style="width:100%;box-sizing:border-box;padding:9px 11px;background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:6px;font-size:14px;font-family:inherit;resize:vertical"></textarea>
<div id="tgimgbox" style="display:none;margin-top:8px"><img id="tgimgprev" alt="" style="max-width:220px;max-height:160px;border:1px solid var(--line);border-radius:6px;vertical-align:middle"> <button class="alt sm" id="tgimgrm">Remove image</button></div>
<div class="row" style="margin-top:8px"><button id="tgsendsel">Send to ticked</button><button class="alt" id="tgimgpick">Attach image</button><button class="alt" id="tgmsgclr">Clear all</button><input type="file" id="tgfile" accept="image/*" style="display:none"></div>
<div class="muted status">Tip: press <b>Print Screen</b>, then click in the box above and press <b>Ctrl+V</b> - the picture is attached. Image only, text only, or image + text all work.</div></div>
<div class="row" style="margin-top:10px"><button class="alt" id="tgtestall">Send test to all</button></div>
<div class="muted status" id="tgmsg"></div>
<div class="muted status"><b>Owner setup (once, only you):</b> Telegram &rarr; <b>@BotFather</b> &rarr; /newbot &rarr; paste the token above. <b>For each customer:</b> add name + mobile - the message is created and copied; paste it in their WhatsApp / Telegram. The customer only taps the link and presses <b>START</b> - nothing else. Status turns to <b>Linked</b> and every BUY / SELL / stop-loss / target alert reaches them automatically.</div></div>

<div class="card"><h2>6. Login history</h2>
<div class="vscroll" id="hscroll"><table><thead><tr><th>User ID</th><th>Version</th><th>Login time</th><th>Logout time</th><th>Status</th></tr></thead>
<tbody id="rows"><tr><td colspan="5" class="muted">No logins yet</td></tr></tbody></table></div></div>
</div>
<script>
var $=function(i){return document.getElementById(i)};
var lastCred="",usig="",SEL={};
function post(url,body){return fetch(url,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body||{})}).then(function(r){return r.json()})}
function fmt(t){return t?new Date(t*1000).toLocaleString():"-"}
function copy(txt){
  function fallback(){var t=document.createElement("textarea");t.value=txt;t.style.position="fixed";t.style.opacity="0";document.body.appendChild(t);t.select();try{document.execCommand("copy")}catch(e){}document.body.removeChild(t)}
  try{if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(txt).catch(fallback)}else{fallback()}}catch(e){fallback()}
}
function dstr(d){return d.getFullYear()+"-"+("0"+(d.getMonth()+1)).slice(-2)+"-"+("0"+d.getDate()).slice(-2)}
function plusDays(n){var d=new Date();d.setDate(d.getDate()+n);return dstr(d)}
function mk(tag,txt,cls){var e=document.createElement(tag);if(txt!=null)e.textContent=txt;if(cls)e.className=cls;return e}
$("exp").value=plusDays(30);

function fitRows(boxId,n){
  var b=$(boxId);if(!b)return;var t=b.querySelector("table"),rows=t.querySelectorAll("tbody tr"),h=t.querySelector("thead").offsetHeight;
  if(rows.length<=n){b.style.maxHeight="";return}
  for(var i=0;i<n;i++)h+=rows[i].offsetHeight;b.style.maxHeight=(h+2)+"px"}
var TABS_ALL=[];
function tabChecks(sel,cls){   // sel = array of ticked IDs or null (= all)
  var w=document.createElement("span");w.className="tabchk";
  TABS_ALL.forEach(function(t){var l=document.createElement("label"),c=document.createElement("input");c.type="checkbox";c.value=t.id;c.className=cls;
    c.checked=!sel||sel.indexOf(t.id)>=0;l.appendChild(c);l.appendChild(document.createTextNode(t.title));w.appendChild(l)});
  return w}
function ticked(root,cls){return Array.prototype.map.call(root.querySelectorAll("input."+cls+":checked"),function(c){return c.value})}
function renderTabBox(d){
  var all=d.tabs_all||[],sig=JSON.stringify(all);if(sig===window._tabsig)return;
  var prev=window._tabsig?ticked($("tabbox"),"ntab"):null;window._tabsig=sig;TABS_ALL=all;
  var box=$("tabbox");box.innerHTML="";var w=tabChecks(prev&&prev.length?prev:null,"ntab");
  while(w.firstChild)box.appendChild(w.firstChild)}
function userQ(){return ($("usearch").value||"").trim().toUpperCase()}
function renderUsers(d){
  window._lastU=d;
  var U=(d.users||[]).slice();if(d.tabs_all)TABS_ALL=d.tabs_all;renderTabBox(d);
  var uq=userQ();
  if(uq){var rk=function(u){var id=String(u.user).toUpperCase();return id===uq?0:id.indexOf(uq)===0?1:id.indexOf(uq)>=0?2:3};
    U=U.map(function(u,i){return {u:u,i:i,r:rk(u)}}).sort(function(a,b){return a.r-b.r||a.i-b.i}).map(function(o){return o.u})}
  $("ucount").textContent="Total users: "+U.length+"   •   Connected now: "+U.filter(function(u){return u.connected}).length;
  var ae=document.activeElement;if(ae&&$("urows").contains(ae)&&(ae.tagName==="INPUT"||ae.tagName==="SELECT"))return;
  var sig=JSON.stringify(U)+"|"+uq;if(sig===usig)return;usig=sig;
  var tb=$("urows");tb.innerHTML="";
  if(!U.length){tb.innerHTML='<tr><td colspan="11" class="muted">No users</td></tr>';return}
  U.forEach(function(u){
    var tr=document.createElement("tr");
    if(uq&&String(u.user).toUpperCase().indexOf(uq)>=0)tr.style.background="rgba(210,153,34,.18)";
    var tck=mk("td"),uc=document.createElement("input");uc.type="checkbox";uc.className="usel";uc.value=u.user;uc.checked=!!SEL[u.user];tck.appendChild(uc);tr.appendChild(tck);
    tr.appendChild(mk("td",u.user));
    var td=mk("td"),sel=document.createElement("select");sel.className="rsel";
    [["client","Client"],["owner","Owner"]].forEach(function(o){var op=mk("option",o[1]);op.value=o[0];sel.appendChild(op)});
    sel.value=u.role;td.appendChild(sel);tr.appendChild(td);
    var st=u.expired?"Expired":u.online?"Online":u.connected?"Away":"Offline";
    if(u.must_change)st+=" • password change pending";
    tr.appendChild(mk("td",st,u.expired?"bad":u.online?"on":u.connected?"away":""));
    tr.appendChild(mk("td",fmt(u.login)));
    tr.appendChild(mk("td",u.connected?"-":fmt(u.logout)));
    var te=mk("td"),di=document.createElement("input");di.type="date";di.className="rexp";di.value=u.expires||"";te.appendChild(di);tr.appendChild(te);
    var tt=mk("td");tt.appendChild(tabChecks(u.tabs,"rtab"));tr.appendChild(tt);
    var tat=mk("td"),lab=document.createElement("label"),ck=document.createElement("input");ck.type="checkbox";ck.className="rat";ck.checked=!!(u.at&&u.at.allowed);
    lab.appendChild(ck);lab.appendChild(document.createTextNode(" Allow"));tat.appendChild(lab);
    if(u.at&&u.at.allowed){var a_=u.at;tat.appendChild(mk("div",(a_.enabled?"ON":"off")+" \u00b7 N"+a_.lots.NIFTY+" B"+a_.lots.BANKNIFTY+" S"+a_.lots.SENSEX+(a_.enabled&&a_.logged_in===false?" \u00b7 NOT LOGGED IN":(a_.enabled&&a_.logged_in?" \u00b7 logged in":"")),"muted"))}
    tr.appendChild(tat);
    var tbt=mk("td"),lab2=document.createElement("label"),ck2=document.createElement("input");ck2.type="checkbox";ck2.className="rbt";ck2.checked=!!u.bt;
    lab2.appendChild(ck2);lab2.appendChild(document.createTextNode(" Allow"));tbt.appendChild(lab2);tr.appendChild(tbt);
    var ta=mk("td"),box=mk("div","","acts");
    [["save","Save","alt"],["reset","Reset password","danger"],["kick","Force logout","alt"],["del","Delete","danger"]].forEach(function(b){
      var bt=mk("button",b[1],"sm "+b[2]);bt.dataset.act=b[0];bt.dataset.u=u.user;box.appendChild(bt)});
    ta.appendChild(box);tr.appendChild(ta);tb.appendChild(tr)});
  fitRows("uscroll",10);updSel();
}
function renderHistory(d){
  var tb=$("rows");tb.innerHTML="";
  if(!d.history.length){tb.innerHTML='<tr><td colspan="5" class="muted">No logins yet</td></tr>';return}
  d.history.forEach(function(e){
    var tr=document.createElement("tr");
    [e.user,e.role,fmt(e.login),e.logout?fmt(e.logout):"-"].forEach(function(v){tr.appendChild(mk("td",v))});
    tr.appendChild(mk("td",e.online?"Online":"Logged out",e.online?"on":""));tb.appendChild(tr)});
  fitRows("hscroll",10);
}
function refresh(){
  fetch("/__owner/state").then(function(r){if(r.status===401){location.reload();return null}return r.json()}).then(function(d){
    if(!d)return;
    $("tstat").textContent="Tunnel: "+d.tunnel.status;
    if(d.tunnel.url){$("link").value=d.tunnel.url}else if(d.tunnel.status==="stopped"){$("link").value=""}
    renderUsers(d);renderHistory(d);renderDash(d.dash);renderTg(d.tg);
  });
}
$("mk").onclick=function(){$("tstat").textContent="Tunnel: starting...";post("/__owner/tunnel/start").then(refresh);var n=0,t=setInterval(function(){refresh();if(++n>20||$("link").value)clearInterval(t)},1000)};
$("stop").onclick=function(){post("/__owner/tunnel/stop").then(refresh)};
$("cplink").onclick=function(){copy($("link").value)};

function showCred(d){
  var box=$("cred");box.style.display="block";
  if(d.error){box.textContent=d.error;$("cpall").style.display="none";return false}
  lastCred=(d.created?"New user created":"Password reset")+" ("+d.role+" version)\nUser ID : "+d.user+"\nPassword: "+d.password+"\nValid till: "+(d.expires||"-")+"\nFirst login: you must set your own password";
  box.textContent=lastCred;$("cpall").style.display="inline-block";usig="";refresh();
  box.scrollIntoView({behavior:"smooth",block:"center"});return true;
}
function userAction(mode,uid){
  var u=(uid||$("uid").value).trim();if(!u){alert("Enter a User ID");return}
  post("/__owner/user",{user:u,mode:mode,role:document.querySelector("input[name=role]:checked").value,expires:$("exp").value,tabs:ticked($("tabbox"),"ntab")}).then(showCred);
}
$("create").onclick=function(){userAction("create")};
$("reset").onclick=function(){userAction("reset")};
$("cpall").onclick=function(){copy("Link: "+$("link").value+"\n"+lastCred.split("\n").slice(1).join("\n"))};

$("urows").onclick=function(e){
  var b=e.target.closest?e.target.closest("button"):null;if(!b)return;
  var u=b.dataset.u,act=b.dataset.act,tr=b.closest("tr");b.blur();
  if(act==="save"){post("/__owner/user/update",{user:u,role:tr.querySelector(".rsel").value,expires:tr.querySelector(".rexp").value,tabs:ticked(tr,"rtab"),at_allowed:tr.querySelector(".rat").checked,bt_allowed:tr.querySelector(".rbt").checked}).then(function(d){if(d.error)alert(d.error);else alert("Saved: "+u);usig="";refresh()})}
  else if(act==="reset"){if(confirm("Generate a new password for "+u+"? They will be logged out."))post("/__owner/user",{user:u,mode:"reset"}).then(showCred)}
  else if(act==="kick"){if(confirm("Log out "+u+" from their device now?"))post("/__owner/user/kick",{user:u}).then(function(){usig="";refresh()})}
  else if(act==="del"){if(confirm("DELETE user "+u+"? This cannot be undone."))post("/__owner/user/delete",{user:u}).then(function(){usig="";refresh()})}
};

/* ---------------- multi-user select + bulk actions ---------------- */
function updSel(){
  var n=Object.keys(SEL).length;$("selcount").textContent="Selected: "+n;
  var cks=document.querySelectorAll("#urows input.usel"),all=cks.length>0,any=false;
  cks.forEach(function(c){if(!c.checked)all=false;else any=true});
  $("usall").checked=all;$("usall").indeterminate=any&&!all;
}
function shownUsers(){return Array.prototype.map.call(document.querySelectorAll("#urows input.usel"),function(c){return c.value})}
$("urows").addEventListener("change",function(e){
  var c=e.target;if(!c||!c.classList||!c.classList.contains("usel"))return;
  if(c.checked)SEL[c.value]=1;else delete SEL[c.value];updSel();
});
$("usall").onchange=function(){var on=this.checked;shownUsers().forEach(function(u){if(on)SEL[u]=1;else delete SEL[u]});
  document.querySelectorAll("#urows input.usel").forEach(function(c){c.checked=on});updSel()};
$("bsel").onclick=function(){shownUsers().forEach(function(u){SEL[u]=1});
  document.querySelectorAll("#urows input.usel").forEach(function(c){c.checked=true});updSel()};
$("bclr").onclick=function(){SEL={};document.querySelectorAll("#urows input.usel").forEach(function(c){c.checked=false});updSel()};
function uinfo(u){var L=(window._lastU&&window._lastU.users)||[];for(var i=0;i<L.length;i++)if(L[i].user===u)return L[i];return null}
var bulkBusy=false;
function bulkRun(act){
  if(bulkBusy)return;
  var users=Object.keys(SEL);if(!users.length){alert("Select at least one user (tick the box on the left).");return}
  var names={reset:"RESET PASSWORD of",kick:"LOG OUT",at_on:"ALLOW auto-trade for",at_off:"BLOCK auto-trade for",bt_on:"ALLOW Back Test for",bt_off:"BLOCK Back Test for",exp:"SET EXPIRY for",del:"DELETE (cannot be undone)"};
  var exp=$("bexp").value;
  if(act==="exp"&&!exp){alert("Pick the expiry date first.");return}
  var msg=names[act]+" "+users.length+" user(s)"+(act==="exp"?" -> "+exp:"")+"?\n\n"+users.slice(0,15).join(", ")+(users.length>15?" ...":"");
  if(!confirm(msg))return;
  bulkBusy=true;var out=[],lines=[],i=0;
  var box=$("bout");box.style.display="block";box.textContent="Working... 0/"+users.length;$("bcopy").style.display="none";
  function patch(u,extra){var r=uinfo(u);if(!r)return Promise.resolve({error:"user not found"});
    var body=Object.assign({user:u,role:r.role,expires:r.expires||plusDays(30)},extra);return post("/__owner/user/update",body)}
  function one(u){
    if(act==="reset")return post("/__owner/user",{user:u,mode:"reset"}).then(function(d){
      if(d.error)out.push(u+"  -  FAILED: "+d.error);else{out.push(u+"  -  "+d.password);lines.push("User ID : "+u+"\nPassword: "+d.password+"\n")}});
    var p;
    if(act==="kick")p=post("/__owner/user/kick",{user:u});
    else if(act==="del")p=post("/__owner/user/delete",{user:u});
    else if(act==="at_on")p=patch(u,{at_allowed:true});
    else if(act==="at_off")p=patch(u,{at_allowed:false});
    else if(act==="bt_on")p=patch(u,{bt_allowed:true});
    else if(act==="bt_off")p=patch(u,{bt_allowed:false});
    else p=patch(u,{expires:exp});
    return p.then(function(d){out.push(u+"  -  "+(d.error?"FAILED: "+d.error:"done"))});
  }
  (function next(){
    if(i>=users.length){
      bulkBusy=false;
      box.textContent=(act==="reset"?"New passwords (shown ONCE - copy them now; each user must change it at first login)\n\n":"Result\n\n")+out.join("\n");
      if(act==="reset"&&lines.length){window._bulkCred=lines.join("\n");$("bcopy").style.display="inline-block"}
      if(act==="del"){SEL={}}
      usig="";refresh();return}
    var u=users[i++];box.textContent="Working... "+i+"/"+users.length;
    one(u).catch(function(){out.push(u+"  -  FAILED (network)")}).then(next);
  })();
}
document.querySelectorAll("#bulkbar button[data-bulk]").forEach(function(b){b.onclick=function(){bulkRun(b.dataset.bulk)}});
$("bcopy").onclick=function(){copy("Link: "+$("link").value+"\n\n"+(window._bulkCred||""))};
function renderDash(x){
  if(!x)return;
  var t="Dashboard: "+x.status+(x.login==="ok"?"   •   Samco login OK":x.login==="failed"?"   •   Samco LOGIN FAILED - check the keys":"")+(x.key_hint?"   •   saved key "+x.key_hint:"")+(x.dir?"":"   •   nifty_dashboard.py folder NOT FOUND");
  $("dstat").textContent=t;var l=$("dlog");l.textContent=x.log.join("\n")||"(no dashboard log yet)";l.scrollTop=l.scrollHeight;
}
function dpost(act,body,msg){$("dmsg").textContent=msg;post("/__owner/dash/"+act,body).then(function(d){$("dmsg").textContent=d.error?("Error: "+d.error):"Done.";refresh()})}
$("dkeys").onclick=function(){var k=$("akey").value.trim(),s=$("asec").value.trim();if(!k||!s){alert("Enter both API Key and API Secret");return}
  dpost("keys",{key:k,secret:s},"Saving keys and restarting the dashboard...");$("akey").value="";$("asec").value=""};
$("dstart").onclick=function(){dpost("start",{},"Starting dashboard...")};
$("dstop").onclick=function(){dpost("stop",{},"Stopping dashboard...")};
$("drestart").onclick=function(){dpost("restart",{},"Restarting dashboard...")};
var tgBot="";
var tgSel={};
function tgQ(){return ($("tgsearch").value||"").trim().toLowerCase()}
function tgDigits(v){return String(v).split("").filter(function(c){return c>="0"&&c<="9"}).join("")}
function tgRank(r,q){if(!q)return 3;var n=String(r.name).toLowerCase(),m=String(r.mobile),qd=tgDigits(q);
  if(n===q)return 0;if(n.indexOf(q)===0)return 1;if(qd&&m.indexOf(qd)>=0)return m.indexOf(qd)===0||m.slice(-qd.length)===qd?1:2;if(n.indexOf(q)>=0)return 2;return 3}
function tgUpdSel(){var n=0,tot=0,all=window._lastTg?window._lastTg.recipients:[];
  all.forEach(function(r){if(r.linked){tot++;if(tgSel[r.mobile])n++}});
  $("tgselcount").textContent="Message to ticked people ("+n+" selected of "+tot+" linked)";
  $("tgall").checked=tot>0&&n===tot}
function renderTg(x){
  if(!x)return;window._lastTg=x;tgBot=x.bot||"";
  if(x.token_set){$("tgwarn").style.display="none";$("tgtoken").style.borderColor=""}
  var st=$("tgstat");
  st.textContent=!x.dir_ok?"nifty_dashboard.py folder NOT FOUND - set DASHBOARD_DIR":(!x.token_set?"STEP 1 (only you, once): paste the bot token from @BotFather in the box below and press Save token. Invite links work only after this.":"Bot: @"+x.bot+"   •   Alerts: "+(x.enabled?"ON":"OFF"));
  st.style.color=(!x.dir_ok||!x.token_set)?"#f0616d":"";st.style.fontWeight=(!x.dir_ok||!x.token_set)?"700":"";
  $("tgtoggle").textContent=x.enabled?"Turn alerts OFF":"Turn alerts ON";$("tgtoggle").dataset.on=x.enabled?"1":"0";
  var ae=document.activeElement;if(ae&&$("tgrows").contains(ae)&&ae.tagName==="INPUT")return;
  var tq=tgQ();
  var tsig=JSON.stringify(x.recipients)+"|"+tq;if(tsig===window._tgsig){tgUpdSel();return}window._tgsig=tsig;
  var tb=$("tgrows");tb.innerHTML="";
  if(!x.recipients.length){tb.innerHTML='<tr><td colspan="5" class="muted">Nobody added yet</td></tr>';tgUpdSel();return}
  var R=x.recipients.map(function(r,i){return {r:r,i:i,k:tgRank(r,tq)}}).sort(function(a,b){return a.k-b.k||a.i-b.i}).map(function(o){return o.r});
  R.forEach(function(r){
    var tr=document.createElement("tr");
    if(tq&&tgRank(r,tq)<3)tr.style.background="rgba(210,153,34,.18)";
    var tc=mk("td"),cb=document.createElement("input");cb.type="checkbox";cb.className="tgck";cb.dataset.m=r.mobile;
    cb.disabled=!r.linked;cb.title=r.linked?"Tick to send the message to this person":"Not linked yet - cannot receive messages";
    cb.checked=!!(r.linked&&tgSel[r.mobile]);tc.appendChild(cb);tr.appendChild(tc);
    tr.appendChild(mk("td",r.name));tr.appendChild(mk("td",r.mobile));
    tr.appendChild(mk("td",r.linked?"Linked":"Waiting - customer taps the link + START (or tells you the code)",r.linked?"on":"away"));
    var ta=mk("td"),box=mk("div","","acts");
    [["inv","Copy message","alt"],["lnk","Copy link only","alt"],["test","Test","alt"],["del","Delete","danger"]].forEach(function(b){var bt=mk("button",b[1],"sm "+b[2]);bt.dataset.act=b[0];bt.dataset.m=r.mobile;bt.dataset.l=r.link||"";bt.dataset.n=r.name;box.appendChild(bt)});
    if(!r.linked){var ci=document.createElement("input");ci.type="text";ci.placeholder="Customer code";ci.className="tgcode";ci.style.cssText="width:120px;min-width:0;flex:none";ci.dataset.m=r.mobile;
      var cb=mk("button","Activate","sm");cb.dataset.act="code";cb.dataset.m=r.mobile;box.appendChild(ci);box.appendChild(cb)}
    ta.appendChild(box);tr.appendChild(ta);tb.appendChild(tr)});
  tgUpdSel();
}
function warnToken(){var w=$("tgwarn");w.style.display="block";
  w.innerHTML="⚠ The Telegram bot token is missing, so no message can be made yet. Do this ONE time (2 minutes):<br>"+
  "1) Press the blue <b>1. Open BotFather</b> button above (Telegram opens).<br>2) In that chat send:&nbsp; <b>/newbot</b><br>"+
  "3) It asks a name - type:&nbsp; <b>PAISAGATE Alerts</b><br>4) It asks a username - type something that ends with <b>bot</b>, e.g. <b>paisagate_kgr_bot</b><br>"+
  "5) BotFather sends a LONG token (like 1234567890:AAE...). Copy it, paste it in the box above, press <b>3. Save token</b>.";
  $("tgtoken").style.borderColor="#f0616d";w.scrollIntoView({behavior:"smooth",block:"center"})}
function note(msg,bad){var e=$("tgmsg");e.textContent=msg;e.style.color=bad?"#f0616d":"#3fb950";e.style.fontWeight="600"}
function tgpost(act,body,okmsg){post("/__owner/tg/"+act,body).then(function(d){if(d.error)note("Error: "+d.error,true);else note((okmsg||"Done.")+(d.sent?" Sent to "+d.sent+".":""),false);refresh()}).catch(function(e){note("Error: could not reach the panel ("+e+")",true)})}
$("tgsave").onclick=function(){var t=$("tgtoken").value.trim();if(!t){alert("Paste the bot token");return}tgpost("token",{token:t},"Bot connected.");$("tgtoken").value=""};
$("tgtoggle").onclick=function(){tgpost("toggle",{enabled:$("tgtoggle").dataset.on!=="1"},"Saved.")};
function showInvite(name,link){var msg=inviteText(name,link);var box=$("tginv");box.style.display="block";box.textContent=msg;copy(msg);
  note("Message for "+name+" is COPIED. Paste it in their WhatsApp / Telegram and send. When they tap the link and press START, alerts begin.",false)}
$("tgadd").onclick=function(){var n=$("tgname").value.trim(),m=$("tgmobile").value.trim();if(!n||!m){note("Enter the name and the mobile number first.",true);return}
  post("/__owner/tg/add",{name:n,mobile:m}).then(function(d){
    if(d.error){note("Error: "+d.error,true);return}
    $("tgname").value="";$("tgmobile").value="";window._tgsig="";
    fetch("/__owner/state").then(function(r){return r.json()}).then(function(st){
      var dg=m.replace(/\D/g,"").slice(-10),rc=(st.tg.recipients||[]).filter(function(x){return x.mobile.slice(-10)===dg})[0];
      if(rc&&rc.link)showInvite(rc.name,rc.link);
      else{note("Added. Now save the bot token (see the red steps above), then press Copy message on this row.",true);warnToken()}
      refresh()})})};
$("tgtestall").onclick=function(){tgpost("test",{},"Test sent.")};
function inviteText(n,l){return "Hello "+n+", to get PAISAGATE BUY / SELL alerts on Telegram, tap this link and press START:\n"+l+"\n(Telegram-ல இந்த link-ஐ தொட்டு START அழுத்துங்க)"}
$("usearch").oninput=function(){usig="";if(window._lastU)renderUsers(window._lastU)};
$("usearchclr").onclick=function(){$("usearch").value="";$("usearch").oninput()};
$("tgsearch").oninput=function(){window._tgsig="";if(window._lastTg)renderTg(window._lastTg)};
$("tgsearchclr").onclick=function(){$("tgsearch").value="";$("tgsearch").oninput()};
$("tgrows").onchange=function(e){var c=e.target;if(c&&c.className==="tgck"){tgSel[c.dataset.m]=c.checked;tgUpdSel()}};
$("tgall").onchange=function(){var on=this.checked;(window._lastTg?window._lastTg.recipients:[]).forEach(function(r){if(r.linked)tgSel[r.mobile]=on});
  var cs=document.querySelectorAll("#tgrows .tgck");for(var i=0;i<cs.length;i++){if(!cs[i].disabled)cs[i].checked=on}tgUpdSel()};
var tgImg=null;
function tgShowImg(url){tgImg=url;$("tgimgbox").style.display=url?"block":"none";$("tgimgprev").src=url||""}
function tgLoadImg(file){if(!file||file.type.indexOf("image/")!==0){note("That is not an image.",true);return}
  var rd=new FileReader();rd.onload=function(){var im=new Image();im.onload=function(){
    var mx=1600,w=im.width,h=im.height,k=Math.min(1,mx/Math.max(w,h));w=Math.round(w*k);h=Math.round(h*k);
    var c=document.createElement("canvas");c.width=w;c.height=h;var cx=c.getContext("2d");cx.fillStyle="#fff";cx.fillRect(0,0,w,h);cx.drawImage(im,0,0,w,h);
    tgShowImg(c.toDataURL("image/jpeg",0.9));note("Image attached.",false)};
    im.onerror=function(){note("Could not read that image.",true)};im.src=rd.result};rd.readAsDataURL(file)}
$("tgmsgbox").addEventListener("paste",function(e){var it=(e.clipboardData&&e.clipboardData.items)||[];
  for(var i=0;i<it.length;i++){if(it[i].kind==="file"&&it[i].type.indexOf("image/")===0){e.preventDefault();tgLoadImg(it[i].getAsFile());return}}});
$("tgimgpick").onclick=function(){$("tgfile").click()};
$("tgfile").onchange=function(){if(this.files&&this.files[0])tgLoadImg(this.files[0]);this.value=""};
$("tgimgrm").onclick=function(){tgShowImg(null)};
$("tgmsgclr").onclick=function(){$("tgmsgbox").value="";tgShowImg(null);$("tgmsgbox").focus()};
$("tgsendsel").onclick=function(){
  var text=$("tgmsgbox").value.trim(),ms=[];
  (window._lastTg?window._lastTg.recipients:[]).forEach(function(r){if(r.linked&&tgSel[r.mobile])ms.push(r.mobile)});
  if(!text&&!tgImg){note("Type a message or paste / attach an image first.",true);return}
  if(!ms.length){note("Tick at least one linked person.",true);return}
  if(!confirm("Send this "+(tgImg?(text?"image + text":"image"):"message")+" to "+ms.length+" person(s) on Telegram?"))return;
  var bt=$("tgsendsel");bt.disabled=true;note("Sending...",false);
  post("/__owner/tg/send",{mobiles:ms,text:text,image:tgImg||""}).then(function(d){bt.disabled=false;
    if(d.error){note("Error: "+d.error,true);return}
    $("tgmsgbox").value="";tgShowImg(null);
    note("Sent to "+d.sent+" person(s)."+((d.failed&&d.failed.length)?" FAILED for: "+d.failed.join(", "):""),!!(d.failed&&d.failed.length))
  }).catch(function(e){bt.disabled=false;note("Error: could not reach the panel ("+e+")",true)})};
$("tgrows").onclick=function(e){var b=e.target.closest?e.target.closest("button"):null;if(!b)return;b.blur();
  var act=b.dataset.act;
  if(act==="lnk"){if(!b.dataset.l){warnToken();return}copy(b.dataset.l);note("Link for "+b.dataset.n+" copied: "+b.dataset.l+"  - send it to them. They tap it and press START.",false)}
  else if(act==="inv"){if(!b.dataset.l){warnToken();return}
    showInvite(b.dataset.n,b.dataset.l)}
  else if(act==="code"){var inp=b.parentNode.querySelector(".tgcode");var cd=inp?inp.value.trim():"";if(!cd){note("Type the code the customer sent you, then press Activate.",true);return}
    tgpost("code",{mobile:b.dataset.m,code:cd},"Linked.");window._tgsig=""}
  else if(act==="test")tgpost("test",{mobile:b.dataset.m},"Test sent.");
  else if(confirm("Remove this person from alerts?"))tgpost("delete",{mobile:b.dataset.m},"Removed.")};
refresh();setInterval(refresh,3000);
</script></body></html>"""



@app.route("/__owner", methods=["GET"])
def owner_home():
    g = owner_guard()
    if g is not None and g.status_code == 404:
        return g
    if g is not None:
        return OWNER_LOGIN_HTML.replace("__MSG__", "")
    return OWNER_HTML


@app.route("/__owner/login", methods=["POST"])
def owner_login():
    came_via_tunnel = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For")
    if request.remote_addr not in ("127.0.0.1", "::1") or came_via_tunnel:
        return Response("Not found", 404)
    pw = request.form.get("password", "")
    if not hmac.compare_digest(pw.encode("utf-8"), OWNER_PASSWORD.encode("utf-8")):
        time.sleep(1)
        return OWNER_LOGIN_HTML.replace("__MSG__", '<div class="m">Wrong owner password.</div>'), 401
    token = secrets.token_urlsafe(32)
    with lock:
        owner_tokens.add(token)
    resp = redirect("/__owner", code=303)
    resp.set_cookie(OWNER_COOKIE, token, httponly=True, samesite="Strict")
    return resp


@app.route("/__owner/logout", methods=["POST"])
def owner_logout():
    tok = request.cookies.get(OWNER_COOKIE, "")
    with lock:
        owner_tokens.discard(tok)
    resp = redirect("/__owner", code=303)
    resp.delete_cookie(OWNER_COOKIE)
    return resp


@app.route("/__owner/state")
def owner_state():
    g = owner_guard()
    if g is not None:
        return g
    now = time.time()
    with lock:
        last = {}
        for e in db["history"]:
            last[e["user"]] = e
        users = []
        for u, rec in db["users"].items():
            s_ = sessions.get(u)
            e = last.get(u)
            users.append(dict(
                user=u, role=rec.get("role", "owner"), connected=s_ is not None,
                online=bool(s_ and now - s_["seen"] < 150),
                login=(s_["hist"]["login"] if s_ else (e["login"] if e else None)),
                logout=(None if s_ else (e["logout"] if e else None)),
                expires=rec.get("expires"), expired=user_expired(u), must_change=bool(rec.get("must_change")), tabs=user_tabs(u), at=at_public(u), bt=user_bt(u)))
        users.sort(key=lambda x: (not x["connected"], not x["online"], -(x["login"] or 0), x["user"]))
        hist = [
            {"user": e["user"], "role": user_role(e["user"]), "login": e["login"], "logout": e["logout"],
             "online": e["logout"] is None and e["user"] in sessions}
            for e in reversed(db["history"][-100:])
        ]
    with tlock:
        t = {"status": tunnel["status"], "url": tunnel["url"]}
    return jsonify(tunnel=t, history=hist, users=users, dash=dash_status(), tg=tg_public(), tabs_all=available_tabs())


@app.route("/__owner/tunnel/start", methods=["POST"])
def owner_tunnel_start():
    g = owner_guard()
    if g is not None:
        return g
    start_tunnel()
    return jsonify(ok=True)


@app.route("/__owner/tunnel/stop", methods=["POST"])
def owner_tunnel_stop():
    g = owner_guard()
    if g is not None:
        return g
    stop_tunnel()
    return jsonify(ok=True)


@app.route("/__owner/user", methods=["POST"])
def owner_user():
    g = owner_guard()
    if g is not None:
        return g
    data = request.get_json(silent=True) or {}
    user = str(data.get("user", "")).strip().upper()
    mode = data.get("mode", "create")
    if not valid_user_id(user):
        return jsonify(error="User ID must be 2-32 letters, digits, _ . -")
    role = str(data.get("role", "client")).lower()
    if role not in ROLES:
        role = "client"
    exp = parse_date(data.get("expires", ""))
    tabs_sel, terr = (None, None) if mode == "reset" else clean_tabs(data.get("tabs"))
    if terr:
        return jsonify(error=terr)
    with lock:
        exists = user in db["users"]
        if mode == "reset":
            if not exists:
                return jsonify(error="User ID '%s' does not exist. Use Create." % user)
        else:
            if not exp:
                return jsonify(error="Enter the expiry date (required).")
            if exp < dt.date.today().isoformat():
                return jsonify(error="Expiry date is in the past.")
        password = gen_password()
        if mode == "reset":
            set_password(user, password, must_change=True)
        else:
            set_password(user, password, role=role, must_change=True, expires=exp)
            if tabs_sel is None:
                db["users"][user].pop("tabs", None)
            else:
                db["users"][user]["tabs"] = tabs_sel
            if user in db["deleted"]:
                db["deleted"].remove(user)
        if user in sessions:                      # force re-login with new password
            end_session(user, time.time())
        save_db()
        rec = db["users"][user]
    return jsonify(user=user, password=password, created=(not exists), role=rec["role"], expires=rec.get("expires"))


@app.route("/__owner/user/update", methods=["POST"])
def owner_user_update():
    g = owner_guard()
    if g is not None:
        return g
    data = request.get_json(silent=True) or {}
    user = str(data.get("user", "")).strip().upper()
    role = str(data.get("role", "")).lower()
    exp = parse_date(data.get("expires", ""))
    if not exp:
        return jsonify(error="Enter a valid expiry date.")
    if role not in ROLES:
        return jsonify(error="Bad version.")
    tabs_sel, terr = clean_tabs(data.get("tabs")) if "tabs" in data else (None, None)
    if terr:
        return jsonify(error=terr)
    with lock:
        if user not in db["users"]:
            return jsonify(error="User not found.")
        db["users"][user]["role"] = role
        db["users"][user]["expires"] = exp
        if "at_allowed" in data:
            at_set_allowed(user, bool(data["at_allowed"]))
        if "bt_allowed" in data:
            db["users"][user]["backtest"] = bool(data["bt_allowed"])
        if "tabs" in data:
            if tabs_sel is None:
                db["users"][user].pop("tabs", None)
            else:
                db["users"][user]["tabs"] = tabs_sel
        save_db()
    return jsonify(ok=True)


@app.route("/__owner/user/kick", methods=["POST"])
def owner_user_kick():
    g = owner_guard()
    if g is not None:
        return g
    user = str((request.get_json(silent=True) or {}).get("user", "")).strip().upper()
    with lock:
        end_session(user, time.time())
    return jsonify(ok=True)


@app.route("/__owner/user/delete", methods=["POST"])
def owner_user_delete():
    g = owner_guard()
    if g is not None:
        return g
    user = str((request.get_json(silent=True) or {}).get("user", "")).strip().upper()
    with lock:
        end_session(user, time.time())
        at_set_allowed(user, False)
        db["users"].pop(user, None)
        if user in {u.strip().upper() for u in USERS} and user not in db["deleted"]:
            db["deleted"].append(user)            # so the starting USERS list does not bring it back
        save_db()
    return jsonify(ok=True)


@app.route("/__owner/dash/<action>", methods=["POST"])
def owner_dash(action):
    g = owner_guard()
    if g is not None:
        return g
    data = request.get_json(silent=True) or {}
    err = None
    if action in ("keys", "restart", "stop"):
        if action == "keys":
            k, sct = str(data.get("key", "")).strip(), str(data.get("secret", "")).strip()
            d = dash_dir()
            if not d:
                return jsonify(error="nifty_dashboard.py folder not found - set DASHBOARD_DIR at the top of auth_proxy.py")
            if len(k) < 20 or len(sct) < 20 or re.search(r"\s", k + sct):
                return jsonify(error="Enter the full API Key and API Secret (no spaces).")
            tmp = os.path.join(d, "samco_keys.json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"api_key": k, "api_secret": sct}, f)
            os.replace(tmp, os.path.join(d, "samco_keys.json"))
        stop_dash()
        if action != "stop" and data.get("run", True):
            time.sleep(1)
            err = start_dash()
    elif action == "start":
        err = start_dash()
    else:
        return jsonify(error="unknown action"), 404
    return jsonify(ok=not err, error=err)


@app.route("/__owner/tg/<action>", methods=["POST"])
def owner_tg(action):
    g = owner_guard()
    if g is not None:
        return g
    data = request.get_json(silent=True) or {}
    if not dash_dir():
        return jsonify(error="nifty_dashboard.py folder not found - set DASHBOARD_DIR at the top of auth_proxy.py")
    if action == "token":
        token = str(data.get("token", "")).strip()
        if not re.fullmatch(r"\d{6,12}:[A-Za-z0-9_-]{30,}", token):
            return jsonify(error="That does not look like a bot token. Copy it from @BotFather.")
        with tglock:
            old = tg["token"]
            tg["token"] = token
        me = tg_api("getMe")
        if not me or not me.get("ok"):
            with tglock:
                tg["token"] = old
            return jsonify(error="Telegram did not accept this token (or no internet).")
        with tglock:
            tg["bot"] = me["result"].get("username", "")
            tg_save()
        tg_restart()
    elif action == "add":
        name = " ".join(str(data.get("name", "")).split())[:40]
        mobile = digits(data.get("mobile", ""))
        if not name or not 10 <= len(mobile) <= 15:
            return jsonify(error="Enter the name and a valid mobile number (10-15 digits, country code allowed).")
        with tglock:
            if any(digits(r["mobile"])[-10:] == mobile[-10:] for r in tg["recipients"]):
                return jsonify(error="This mobile number is already added.")
            tg["recipients"].append(dict(name=name, mobile=mobile, chat_id=None, linked_at=None, invite=secrets.token_hex(8)))
            tg_save()
    elif action == "delete":
        m = digits(data.get("mobile", ""))[-10:]
        with tglock:
            tg["recipients"] = [r for r in tg["recipients"] if digits(r["mobile"])[-10:] != m]
            tg_save()
    elif action == "toggle":
        with tglock:
            tg["enabled"] = bool(data.get("enabled", True))
            tg_save()
    elif action == "code":
        m = digits(data.get("mobile", ""))[-10:]
        code = digits(data.get("code", ""))
        chat, name = None, None
        with tglock:
            hit = tg_pending.get(code)
            if hit and time.time() - hit["ts"] <= 86400:
                for r in tg["recipients"]:
                    if digits(r["mobile"])[-10:] == m:
                        r["chat_id"], r["linked_at"], r["invite"] = hit["chat"], int(time.time()), secrets.token_hex(8)
                        chat, name = hit["chat"], r["name"]
                        tg_pending.pop(code, None)
                        tg_save()
                        break
        if not chat:
            return jsonify(error="Wrong or expired code. Ask the customer to send /start again and read the new code.")
        tg_send(chat, "✅ Linked, %s. You will get PAISAGATE BUY / SELL alerts here.\nSend /stop to pause them." % name)
        return jsonify(ok=True)
    elif action == "send":                         # owner types a message and/or pastes an image, ticks people -> only those linked chats
        text = str(data.get("text", "")).strip()
        img_raw = str(data.get("image", "") or "")
        img = None
        if img_raw:
            try:
                img = base64.b64decode(img_raw.split(",", 1)[-1], validate=False)
            except Exception:
                return jsonify(error="The image could not be read. Paste it again.")
            if not img or len(img) > 9 * 1024 * 1024:
                return jsonify(error="Image is empty or too big (max 9 MB).")
        mobiles = {digits(m)[-10:] for m in (data.get("mobiles") or []) if digits(m)}
        if not text and not img:
            return jsonify(error="Type a message or attach an image first.")
        if len(text) > 4096:
            return jsonify(error="Message is too long (Telegram allows 4096 characters).")
        if not mobiles:
            return jsonify(error="Tick at least one person.")
        with tglock:
            targets = [(r["name"], r["chat_id"]) for r in tg["recipients"]
                       if r.get("chat_id") and digits(r["mobile"])[-10:] in mobiles]
        if not targets:
            return jsonify(error="None of the ticked people are linked yet.")
        sent, failed = 0, []
        photo = img                                # first person: upload the bytes; after that re-use Telegram's file_id
        cap_in_photo = bool(img) and len(text) <= 1024
        for name, cid in targets:
            if img:
                res = tg_send_photo(cid, photo, text if cap_in_photo else "")
                ok = bool(res and res.get("ok"))
                if ok and isinstance(photo, (bytes, bytearray)):
                    try:
                        photo = res["result"]["photo"][-1]["file_id"]
                    except (KeyError, IndexError, TypeError):
                        pass
                if ok and text and not cap_in_photo:       # long text: separate message after the picture
                    res = tg_send(cid, text)
                    ok = bool(res and res.get("ok"))
            else:
                res = tg_send(cid, text)
                ok = bool(res and res.get("ok"))
            if ok:
                sent += 1
            else:
                failed.append(name)
        if not sent:
            return jsonify(error="Telegram did not accept it (check internet / token).")
        return jsonify(ok=True, sent=sent, failed=failed)
    elif action == "test":
        m = digits(data.get("mobile", ""))[-10:]
        with tglock:
            targets = [r["chat_id"] for r in tg["recipients"] if r.get("chat_id") and (not m or digits(r["mobile"])[-10:] == m)]
        if not targets:
            return jsonify(error="Nobody is linked yet (they must press START in the bot and share their number).")
        for cid in targets:
            tg_send(cid, "✅ Test alert from PAISAGATE. Your alerts are working.")
        return jsonify(ok=True, sent=len(targets))
    else:
        return jsonify(error="unknown action"), 404
    return jsonify(ok=True)


# ============================== PROXY ===============================
HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-encoding",
    "content-length", "host",
}
METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"]


# --------------------------- mobile app (PWA) assets: public, no login ---------------------------
import base64 as _b64
PG_ICON_192_B64='iVBORw0KGgoAAAANSUhEUgAAAMAAAADACAIAAADdvvtQAAAJUklEQVR42u2dTWxcVxXHz7n3vvfGYzuOEydtPpoPIKqCQC1FgaoFKaIbEAh2rcqOCLFkhcQaCbFgw4IFbGBTIVWqBJsiASJhQb+iAIGQFAUH1RSB0sR24ng88z7uPYfF2K498yZyrGTm2e//01vY80ZP9pvfnHvuxzuXx6dmCIDtYnALAAQCEAhAIACBAIBAAAIBCAQgEAAQCEAgAIEABAIAAgEIBCAQgEAAQCAAgQAEAhAIQCAAIBCAQAACAQgEAAQCEAhAIACBAIBA4FHgcAuqDjMZJiJSIhEIBB7MHvVeOxkxEbFpNogZAoEtx57CR4/PNJ8/Q0G0KFoX3tI8J2NIFQKBLYSfonAHZ/Z+/Wuae1lZWXnjkqZZpRJXCLQDmjBZamnhpd2uTuCBQDuqIbOGxJCpYpcZ3XgAgQAEAhAIQCAAIBBAN75mvXTm8gGe7qmNcxf9r3x4ioh4+JNlEGjU9oQgacbWljUPRtNM83z9Bc0yTTNytkw4VVEz1hj2f4DdekZrDzeSyS+eTU6d1BC6YWRTUAliJprR8SMkqkGK997XEIiZNvmj3au1L15uv3FpyOONiEAjFIg0L6a/8eLkl1+Q5VbpB8/MGoLmBRGxM8knnhx4MaXmZ55eIGqdf5PHm0NryyDQ6MJPEez0VOOpj4fFO+RDaWaj63kPESlpOyUqnw5TESYd++wzrQtvDXPKDAKNWiNVMoaMbmmhj+HeZq7/asNdMIRuPIBAAAIBCAQgEAAQCEAgAIEABAIAAgEIBCAQgEAAQCAAgQAEAhAIAAgEIBCAQGAng0X1W/mWmdWV7KIVrBEGgaoNk7Tb5IVIOY45ieEQBNq6PUzeT5x9zj02w4bTa7PpteucxCRwCAJtDS3CxNnnGp86zc7d/cWvOn/5OzeSQU/3QSBQ3oTJUoud1SyvWp1v9MJ2SBJtDVkDeyAQgEAAAgEIBAAEAhAIjBaMA22hTurGX8196qQyae0myxzs0bxQ79makuFlZk2z9XqD6r3mmaYRhb4KhEwahJ3jOKqVQ67u9hRF9PiBya+84Gb2aX+hQiYKEh0/ot5TCOPPn0k+dpKc7VVNlZ3184vLr58vPrjNUY0ccnW2h0RMHO//9rn41AntZKt72/a+iyXLSURV3WMHoqOHtFQO0cZYEn/k+K3v/UhDqNSulBDokYWfLE+eOh0dOyyLdwdNUyjRagFeJi2KjWW/e9/Z6UTHDsenTqR/+wc3xyBQbejWSd3KPNeg9Hn9OvVbKoRuPIBAAAIBCAQgEBhJCl/Zq0Ggyn9/mezDGzESJWchUH3sMdLqyPIKJwkFWR0FKD16RgpKD1EeS8L8oooMc+ktxoFG13JZo+3O0mu/3vfNl+3khKqWb8QjqkXR/ZGTpPw9SmQ4n51bfv08O4ftnnqxa18p0V00VCfCY43On67cfO8/0ROHKEivHGw0y+KPHt/70lc1BE3ThZ+8ou2UrCl5rkgp/9ecZPmQZ3N3gEBKdM/77h1rWOOYdRfFIR5LwtI9f3uB+9sdY6TTXk2VAqmX7Op1WV4ZsGcqcRIPfx7XVd+eiPkL+6edYUN85V5rsSh2lUOi7BxHUWmSZIg4idcEIW42OMgggUhk+L2wSgvERF512rlXP/3J6cg5Y770zuXf3FrYE7mwm2ad7jOJ1uOEKImQcHUm3XZGE9byPmJKjPEobFC1ruQOGS7h7oEnQyEQgEAAQCAAgWqDCIlUs6oVpjKq/x03pjkmhedBcx0QCJSjSsZIa6Xz12vqg6aZeqlajaJKCMQbZrt6Xlcit+GUZXbMbkB/Xol22QAjx1Hx7//e+v6Pu7eD45gMV2rpvquCPYVqq/BEuubMppuouvoSE90tvM/zRVVSKZHNmAlrd9tQozHcSD6MSWjCej72XPRAEr104uiks2FzK89EgahpzJgxSlSonjt2+Oz+6cQa2XwrlShmfvvO0u/nFxNjdptDFQ6rbuSx52AS/e7ZZ05Pjq/dpv7WSZcKr0q56rknDlk2a7GqRyEi5u++O/vDG3N7oihg0mPXC2SZW0Xx4omjpycnbqapG5wedk91m7BBXojSuDPfOn7kZ+//ry1iUYq3JjnQpHOq2k2Nt+LcwDDPJEoRc8OYVggW82bDydBG/hcE1Yf1UTORIPDUTSCu8NXADhAIQCAAgQCAQNtKmrjqF0Q3vsr2aJoREamSyMAU3KzVlVIdvKZCu+/RNKuVQzUWSIQbSXZjrnPpSvPzZ6jwg4r3aifVEEiVk5jjATsWqlLk2n+8lN2Y40ayXtgVAu1ulK1d+OkrnctX3cEZCv0OsXo//rkz7uAMGc6u/TO9er1k10tVss7fmm9fvMy2XmPg9RZIV2u1ti68SVK2XItZizQ+ddIdOsiRS69ev/PaL00yUVInWokMm7EGMddqKBMLyoiYzcR4ef7DrGnEznXDDCexSSbMnjKBug7VpuWCQL350MAuVdjwbKgqBVk9ALrxAAIBCAQgEIBAAECgR0ct98GAQA/rJhlylpwlLJPtA+NAW4g+nVSWV9hZzQs4BIEerOXiJF78+atsLRFpUZixBkYRIdADR6DV/McwIhAE2lYOtL4eCECgbfbCAHphAAIBCAQgEABVEUgrfDWwA3phMbN293EaPMTCW/CjW9/OMaOefV0E6q5Df/vOEjONWzv4uSxa3yLDDbbDq04l8cUP5m9nWWytouM9FGzcaI5QoNiY2ZV2y4cnJ8ZzlXaQjvQeqUhsDBMx0XIIKz70v6cdxJO+s7j0nXdn5/Mi2n1V7qoKj0/NjPyPWPF+fxw3rJG+GomF6r4o+u2zT++NXGzMy3+++oeFO3tc73ZPSmSZbma5EjWtFYSf+uRARLQnitohtELoT30K1fXUh4nueb+UF4VqaQnEhjHMDHtqJ1BQtcx2QO4cbUh7ujlyxGwGtIlIfeoo0H26V7r5lG44QBXAQCKAQAACAQgEIBAAO7QXdn+8qlfF9AQE2g5MNBNHU1FExkSYKIVAD9bEMqciP5ida1jjmN/rpDHmuSr19a7CXNj9UaL26nZ0lDgXMUMgRKAHa8Km4qj7c0AaBIG2l0Tjo0I3HkAgACAQgEAAAgEIBAAEAhAIQCAAgQAEAgACAQgEIBCAQABAIACBAAQCEAgACAQgEIBAAAIBAIEABAIQCEAgAIEAgEAAAgEIBGrE/wHMv/Un3sNIJwAAAABJRU5ErkJggg=='
PG_ICON_512_B64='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'
PG_ICON_MASK_B64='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'

PG_MANIFEST = {
    "name": "PAISAGATE", "short_name": "PAISAGATE", "description": "Nifty / Bank Nifty / Sensex signal dashboard",
    "id": "/", "start_url": "/", "scope": "/", "display": "standalone", "orientation": "any",
    "background_color": "#0b0f14", "theme_color": "#0b0f14",
    "icons": [
        {"src": "/pg-icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/pg-icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/pg-icon-maskable.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}


@app.route("/manifest.webmanifest")
def pg_manifest():
    return Response(json.dumps(PG_MANIFEST), mimetype="application/manifest+json", headers={"Cache-Control": "no-cache"})


def _png(b64):
    return Response(_b64.b64decode(b64), mimetype="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.route("/pg-icon-192.png")
def pg_icon192():
    return _png(PG_ICON_192_B64)


@app.route("/pg-icon-512.png")
def pg_icon512():
    return _png(PG_ICON_512_B64)


@app.route("/pg-icon-maskable.png")
def pg_icon_mask():
    return _png(PG_ICON_MASK_B64)




@app.route("/", defaults={"path": ""}, methods=METHODS)
@app.route("/<path:path>", methods=METHODS)
def proxy(path):
    user = current_user()
    if not user:
        if "text/html" in request.headers.get("Accept", ""):
            return redirect("/__login")
        return Response("Login required", 401)

    if db["users"].get(user, {}).get("must_change"):
        if "text/html" in request.headers.get("Accept", ""):
            return redirect("/__change_password")
        return Response("Password change required", 403)

    up_path = request.full_path.rstrip("?")
    if user_role(user) == "client":
        # client version only: "/" -> /client ; only its own data URLs are reachable
        p = "/" + path
        if p == "/":
            up_path = "/client" + request.full_path[1:].rstrip("?") if request.query_string else "/client"
        elif not (p == "/client" or p == "/pg-sw.js" or p.startswith("/api/cstate") or (p.startswith("/api/bt/") and user_bt(user))):
            if "text/html" in request.headers.get("Accept", ""):
                return redirect("/")
            return Response("Not allowed", 403)

    if ("/" + path).startswith("/api/bt/") and not user_bt(user):      # Back Test switched off for this ID (owner panel) -> blocked on the server too
        return Response("Back Test is not enabled for your ID.", 403)

    allowed = user_tabs(user)
    if allowed is not None:                     # tab permissions: a hidden tab is also blocked on the server
        pl = ("/" + path).lower()
        idx_q = str(request.args.get("idx", "") or "").upper()
        index_ids = [t["id"] for t in available_tabs() if t["kind"] == "index"]
        blocked = False
        if idx_q and idx_q in index_ids and idx_q not in allowed:
            blocked = True
        if "equity" in pl and "EQUITY" not in allowed:
            blocked = True
        if blocked:
            if "text/html" in request.headers.get("Accept", ""):
                return redirect("/")
            return Response("This tab is not enabled for your ID.", 403)

    headers = {
        k: v for k, v in request.headers
        if k.lower() not in HOP and k.lower() not in ("cookie", "cf-connecting-ip", "x-pg-client")
    }
    if user_role(user) == "client":
        headers["X-PG-Client"] = "1"           # the dashboard then hides strategy names / reasons in the back test result
    headers["Accept-Encoding"] = "identity"
    cookies = {k: v for k, v in request.cookies.items() if k != COOKIE}
    url = UPSTREAM + up_path

    try:
        r = requests.request(
            request.method, url, headers=headers, cookies=cookies,
            data=request.get_data(), allow_redirects=False, timeout=30,
        )
    except requests.RequestException:
        return Response("Dashboard is not running on %s" % UPSTREAM, 502)

    body = r.content
    if "text/html" in r.headers.get("Content-Type", "").lower():
        snippet = WIDGET.replace("__USER__", html.escape(user)).encode("utf-8")
        if at_get(user)["allowed"]:                 # owner ticked "Allow auto-trade" for this ID -> show the Auto-trade panel
            snippet += AT_WIDGET.replace("__MAX__", str(AT_MAX_LOTS)).encode("utf-8")
        i = body.lower().rfind(b"</body>")
        body = body[:i] + snippet + body[i:] if i != -1 else body + snippet
        if allowed is not None:                 # tell the dashboard page which tabs this user may see (read before its own script runs)
            hi = body.lower().find(b"<head>")
            tag = ("<script>window.PG_TABS=%s;</script>" % json.dumps(allowed)).encode("utf-8")
            body = body[:hi + 6] + tag + body[hi + 6:] if hi != -1 else tag + body
        hi = body.lower().find(b"<head>")       # Back Test on / off for this ID (read by the dashboard page)
        tag = ("<script>window.PG_BT=%s;</script>" % ("true" if user_bt(user) else "false")).encode("utf-8")
        body = body[:hi + 6] + tag + body[hi + 6:] if hi != -1 else tag + body

    out = Response(body, r.status_code)
    for k, v in r.headers.items():
        kl = k.lower()
        if kl in HOP or kl == "set-cookie":
            continue
        if kl == "location":
            v = v.replace(UPSTREAM, "")
        out.headers[k] = v
    for c in r.raw.headers.getlist("Set-Cookie"):
        out.headers.add("Set-Cookie", c)
    return out


if __name__ == "__main__":
    load_db()
    threading.Thread(target=sweeper, daemon=True).start()
    tg_boot()
    if AUTOSTART_DASHBOARD:
        print("Dashboard start:", start_dash() or "OK")
    print("Login proxy on http://%s:%d  ->  %s" % (LISTEN_HOST, LISTEN_PORT, UPSTREAM))
    print("Owner panel : http://%s:%d/__owner" % (LISTEN_HOST, LISTEN_PORT))
    print("cloudflared  : %s  (%s)" % (CLOUDFLARED_EXE, "found" if os.path.isfile(CLOUDFLARED_EXE) else "NOT FOUND - fix CLOUDFLARED_EXE"))
    try:                                           # hide Flask's "development server" banner (harmless; this proxy only listens on 127.0.0.1)
        import flask.cli as _fcli
        _fcli.show_server_banner = lambda *a, **k: None
        import logging as _lg                      # werkzeug prints the red WARNING through its own logger: drop just that one line
        class _NoDevWarn(_lg.Filter):
            def filter(self, record):
                return "development server" not in record.getMessage()
        _lg.getLogger("werkzeug").addFilter(_NoDevWarn())
    except Exception:
        pass
    app.run(host=LISTEN_HOST, port=LISTEN_PORT, threaded=True)
