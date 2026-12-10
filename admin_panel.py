"""Full Admin Panel (/admin) for PaisaGate — Samco API Keys, Users, Telegram Alerts, Login History."""
import datetime as dt
import json
import os
import secrets
import string
from flask import Response, jsonify, request

HERE = os.path.dirname(os.path.abspath(__file__))
KEYS_FILE = os.path.join(HERE, "samco_keys.json")
AUTH_FILE = os.path.join(HERE, "Auth Proxy", "auth_data.json")
TG_FILE = os.path.join(HERE, "telegram.json")


def _admin_ok(req):
    pwd = os.environ.get("ADMIN_PASSWORD", "Paisa637408")
    got = req.headers.get("X-Admin-Password") or (req.get_json(silent=True) or {}).get("password") or ""
    return got == pwd


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _gen_pwd(n=10):
    chars = string.ascii_letters + string.digits
    return "".join(secrets.choice(chars) for _ in range(n))


ADMIN_HTML = r"""<!doctype html><html data-theme="dark"><head><meta charset="utf-8">
<title>Paisa Gate Admin Panel</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0b0f14;--bg2:#131922;--bd:#232c3b;--fg:#e6edf3;--mut:#8b949e;--g:#10b981;--r:#ef4444;--b:#3b82f6;--y:#f59e0b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:13px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:16px}
.wrap{max-width:1200px;margin:0 auto;display:flex;flex-direction:column;gap:16px}
.card{background:var(--bg2);border:1px solid var(--bd);border-radius:10px;padding:16px}
h2,h3{margin:0 0 12px;font-size:15px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input,select,textarea{background:var(--bg);border:1px solid var(--bd);color:var(--fg);border-radius:6px;padding:7px 10px;font:inherit}
button{border:none;border-radius:6px;padding:7px 12px;font:600 12px/1.2 inherit;cursor:pointer;color:#fff;background:#2d3748}
button.g{background:var(--g)}button.r{background:var(--r)}button.b{background:var(--b)}
table{width:100%;border-collapse:collapse;margin-top:10px;font-size:12px}
th,td{text-align:left;padding:8px;border-bottom:1px solid var(--bd)}
th{color:var(--mut);font-weight:600}
.tag{padding:2px 6px;border-radius:4px;font-size:11px;font-weight:600}
.on{color:var(--g)}.off{color:var(--mut)}.warn{color:var(--y)}
.msg{font-size:12px;margin-top:6px;min-height:16px}
</style></head><body>
<div class="wrap">
  <div class="card row" style="justify-content:space-between">
    <div class="row"><b style="font-size:16px">⚙ Paisa Gate Admin Panel</b><span id="authState" class="mut">Locked</span></div>
    <div class="row">
      <input id="admPwd" type="password" placeholder="Admin Password">
      <button class="g" onclick="unlock()">Unlock</button>
    </div>
  </div>

  <div id="panel" style="display:none;flex-direction:column;gap:16px">
    <!-- 1. Samco API Keys -->
    <div class="card">
      <h3>1. Samco API Keys</h3>
      <div class="row">
        <input id="apiKey" placeholder="Samco API Key" style="flex:1;min-width:220px">
        <input id="apiSec" type="password" placeholder="Samco API Secret" style="flex:1;min-width:220px">
        <button class="g" onclick="saveKeys()">Save & Connect</button>
      </div>
      <div id="keyMsg" class="msg"></div>
    </div>

    <!-- 2. Create User / Reset Password -->
    <div class="card">
      <h3>2. Create User / Reset Password</h3>
      <div class="row">
        <input id="newUid" placeholder="User ID (e.g. SM637408)">
        <select id="newVer"><option value="client">Client version</option><option value="owner">Owner version</option></select>
        <input id="newExp" type="date">
        <label><input type="checkbox" id="tNifty" checked> NIFTY</label>
        <label><input type="checkbox" id="tBn" checked> BANK NIFTY</label>
        <label><input type="checkbox" id="tSx" checked> SENSEX</label>
        <label><input type="checkbox" id="tEq"> Equity</label>
        <button class="g" onclick="createUser()">Create</button>
        <button class="r" onclick="resetUser()">Reset Password</button>
      </div>
      <pre id="userOut" style="background:var(--bg);padding:10px;border-radius:6px;display:none;margin-top:10px"></pre>
    </div>

    <!-- 3. Users -->
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <h3 style="margin:0">3. Users (<span id="uCount">0</span>)</h3>
        <input id="uSearch" placeholder="Search User ID..." oninput="renderUsers()">
      </div>
      <div style="overflow-x:auto">
        <table><thead><tr><th>User ID</th><th>Version</th><th>Expiry</th><th>Tabs</th><th>Auto-trade</th><th>Back Test</th><th>Actions</th></tr></thead>
        <tbody id="uBody"></tbody></table>
      </div>
    </div>

    <!-- 4. Telegram Alerts -->
    <div class="card">
      <h3>4. Telegram Alerts (BUY / SELL calls)</h3>
      <div class="row" style="margin-bottom:10px">
        <input id="tgToken" placeholder="Paste BotFather token" style="flex:1;min-width:240px">
        <button class="g" onclick="saveTgToken()">Save Token</button>
        <button id="tgToggle" onclick="toggleTg()">Toggle Alerts</button>
      </div>
      <div class="row">
        <input id="tgName" placeholder="Name">
        <input id="tgMob" placeholder="Mobile">
        <button class="g" onclick="addTgPerson()">Add Person</button>
      </div>
      <div style="overflow-x:auto">
        <table><thead><tr><th>Name</th><th>Mobile</th><th>Status</th><th>Actions</th></tr></thead>
        <tbody id="tgBody"></tbody></table>
      </div>
    </div>

    <!-- 5. Login History -->
    <div class="card">
      <h3>5. Login History</h3>
      <div style="overflow-x:auto">
        <table><thead><tr><th>User ID</th><th>Version</th><th>Login Time</th><th>Logout Time</th><th>Status</th></tr></thead>
        <tbody id="hBody"></tbody></table>
      </div>
    </div>
  </div>
</div>
<script>
let PWD='', DATA={users:{},history:[],telegram:{subscribers:[]}};
function hdr(){return {'Content-Type':'application/json','X-Admin-Password':PWD};}
async function unlock(){
  PWD=document.getElementById('admPwd').value;
  const r=await fetch('/api/admin/overview',{headers:hdr()});
  if(!r.ok){document.getElementById('authState').textContent='Invalid password';return;}
  DATA=await r.json();
  document.getElementById('authState').innerHTML='<span class="on">Unlocked</span>';
  document.getElementById('panel').style.display='flex';
  renderAll();
}
async function saveKeys(){
  const m=document.getElementById('keyMsg');m.textContent='Saving...';
  const r=await fetch('/api/admin/keys',{method:'POST',headers:hdr(),body:JSON.stringify({api_key:document.getElementById('apiKey').value,api_secret:document.getElementById('apiSec').value})});
  const d=await r.json();
  m.style.color=d.ok?'var(--g)':'var(--r)';m.textContent=(d.ok?'✔ ':'✖ ')+(d.message||d.error);
}
async function createUser(){
  const tabs=[];if(tNifty.checked)tabs.push('NIFTY');if(tBn.checked)tabs.push('BANK NIFTY');if(tSx.checked)tabs.push('SENSEX');if(tEq.checked)tabs.push('Equity');
  const r=await fetch('/api/admin/users',{method:'POST',headers:hdr(),body:JSON.stringify({action:'create',uid:newUid.value,version:newVer.value,expiry:newExp.value,tabs})});
  const d=await r.json();userOut.style.display='block';userOut.textContent=d.ok?`User ID: ${d.uid}\nPassword: ${d.password}\nValid till: ${d.expiry||'Never'}`:d.error;
  if(d.ok)unlock();
}
async function resetUser(uid){
  const id=uid||newUid.value;
  const r=await fetch('/api/admin/users',{method:'POST',headers:hdr(),body:JSON.stringify({action:'reset',uid:id})});
  const d=await r.json();userOut.style.display='block';userOut.textContent=d.ok?`Reset ${d.uid}\nNew Password: ${d.password}`:d.error;
}
async function delUser(uid){
  if(!confirm('Delete '+uid+'?'))return;
  await fetch('/api/admin/users',{method:'POST',headers:hdr(),body:JSON.stringify({action:'delete',uid})});
  unlock();
}
async function toggleFlag(uid,field,val){
  await fetch('/api/admin/users',{method:'POST',headers:hdr(),body:JSON.stringify({action:'update',uid,field,value:val})});
  unlock();
}
async function saveTgToken(){
  await fetch('/api/admin/telegram',{method:'POST',headers:hdr(),body:JSON.stringify({action:'token',token:tgToken.value})});unlock();
}
async function toggleTg(){
  await fetch('/api/admin/telegram',{method:'POST',headers:hdr(),body:JSON.stringify({action:'toggle'})});unlock();
}
async function addTgPerson(){
  await fetch('/api/admin/telegram',{method:'POST',headers:hdr(),body:JSON.stringify({action:'add',name:tgName.value,mobile:tgMob.value})});unlock();
}
async function delTg(idx){
  await fetch('/api/admin/telegram',{method:'POST',headers:hdr(),body:JSON.stringify({action:'delete',idx})});unlock();
}
function renderUsers(){
  const q=(uSearch.value||'').toUpperCase(), entries=Object.entries(DATA.users||{}).filter(([k])=>k.includes(q));
  uCount.textContent=Object.keys(DATA.users||{}).length;
  uBody.innerHTML=entries.map(([u,v])=>`<tr><td><b>${u}</b></td><td>${v.version||'client'}</td><td>${v.expiry||'-'}</td><td>${(v.tabs||[]).join(', ')}</td>
    <td><input type="checkbox" ${v.autotrade?'checked':''} onchange="toggleFlag('${u}','autotrade',this.checked)"></td>
    <td><input type="checkbox" ${v.backtest?'checked':''} onchange="toggleFlag('${u}','backtest',this.checked)"></td>
    <td class="row"><button class="r" onclick="resetUser('${u}')">Reset</button><button class="r" onclick="delUser('${u}')">Delete</button></td></tr>`).join('');
}
function renderAll(){
  renderUsers();
  const tg=DATA.telegram||{};tgToken.value=tg.bot_token||'';tgToggle.textContent=tg.enabled?'Alerts: ON (Click to OFF)':'Alerts: OFF (Click to ON)';
  tgBody.innerHTML=(tg.subscribers||[]).map((s,i)=>`<tr><td>${s.name||''}</td><td>${s.mobile||''}</td><td class="${s.chat_id?'on':'warn'}">${s.chat_id?'Linked':'Waiting'}</td><td><button class="r" onclick="delTg(${i})">Delete</button></td></tr>`).join('');
  hBody.innerHTML=(DATA.history||[]).slice(0,50).map(h=>`<tr><td>${h.uid||''}</td><td>${h.version||''}</td><td>${h.login||''}</td><td>${h.logout||'-'}</td><td class="${h.status==='Online'?'on':'off'}">${h.status||''}</td></tr>`).join('');
}
</script></body></html>"""


SIGNUP_HTML = r"""<!doctype html><html data-theme="dark"><head><meta charset="utf-8">
<title>PAISAGATE — Client Sign Up</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0b0f14;--bg2:#131922;--bd:#232c3b;--fg:#e6edf3;--mut:#8b949e;--g:#10b981;--r:#ef4444;--b:#3b82f6}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;padding:16px}
.box{background:var(--bg2);border:1px solid var(--bd);border-radius:12px;padding:24px;width:min(420px,100%);display:flex;flex-direction:column;gap:12px}
h2{margin:0 0 4px;font-size:18px}label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--mut)}
input,select{background:var(--bg);border:1px solid var(--bd);color:var(--fg);border-radius:6px;padding:9px 10px;font:14px inherit}
button{border:none;border-radius:6px;padding:10px;font:600 14px inherit;cursor:pointer;color:#fff;background:var(--g);margin-top:4px}
.msg{font-size:13px;min-height:18px}.row{display:flex;justify-content:space-between;align-items:center;font-size:13px}
a{color:var(--b);text-decoration:none}
</style></head><body>
<div class="box">
  <h2>Client Sign Up</h2>
  <label>Name<input id="sName" placeholder="Enter your full name" required></label>
  <label>Location<input id="sLoc" placeholder="City / Location" required></label>
  <label>Mobile Number (User ID)<input id="sMob" type="tel" placeholder="10-digit mobile number" required></label>
  <label>Market Experience<select id="sExp"><option value="Beginner (0-1 yr)">Beginner (0-1 yr)</option><option value="Intermediate (1-3 yrs)">Intermediate (1-3 yrs)</option><option value="Experienced (3+ yrs)">Experienced (3+ yrs)</option></select></label>
  <label>New Password<input id="sPwd" type="password" placeholder="Create password" required></label>
  <label>Confirm Password<input id="sCpwd" type="password" placeholder="Confirm password" required></label>
  <div id="sMsg" class="msg"></div>
  <button onclick="doSignup()">Submit</button>
  <div class="row"><span style="color:var(--mut)">Already have an account?</span><a href="/login">Client Login →</a></div>
</div>
<script>
async function doSignup(){
  const m=document.getElementById('sMsg');
  const pwd=sPwd.value, cpwd=sCpwd.value;
  if(!sName.value.trim()||!sLoc.value.trim()||!sMob.value.trim()||!pwd){m.style.color='var(--r)';m.textContent='Please fill all fields';return;}
  if(pwd!==cpwd){m.style.color='var(--r)';m.textContent='Passwords do not match';return;}
  m.style.color='var(--mut)';m.textContent='Submitting...';
  const r=await fetch('/api/client/signup',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({name:sName.value.trim(),location:sLoc.value.trim(),mobile:sMob.value.trim(),experience:sExp.value,password:pwd})});
  const d=await r.json();
  if(d.ok){m.style.color='var(--g)';m.innerHTML='✔ Account created! User ID: <b>'+d.uid+'</b>. <a href="/login">Login now →</a>';}
  else{m.style.color='var(--r)';m.textContent='✖ '+(d.error||'Failed');}
}
</script></body></html>"""

LOGIN_HTML = r"""<!doctype html><html data-theme="dark"><head><meta charset="utf-8">
<title>PAISAGATE — Client Login</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0b0f14;--bg2:#131922;--bd:#232c3b;--fg:#e6edf3;--mut:#8b949e;--g:#10b981;--r:#ef4444;--b:#3b82f6}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;padding:16px}
.box{background:var(--bg2);border:1px solid var(--bd);border-radius:12px;padding:24px;width:min(380px,100%);display:flex;flex-direction:column;gap:12px}
h2{margin:0 0 4px;font-size:18px}label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--mut)}
input{background:var(--bg);border:1px solid var(--bd);color:var(--fg);border-radius:6px;padding:9px 10px;font:14px inherit}
.btns{display:flex;gap:8px;margin-top:4px}
button,a.btn{flex:1;border:none;border-radius:6px;padding:10px;font:600 14px inherit;cursor:pointer;color:#fff;text-align:center;text-decoration:none}
button.g{background:var(--g)}a.btn.b{background:var(--b)}
.msg{font-size:13px;min-height:18px}
</style></head><body>
<div class="box">
  <h2>Client Login</h2>
  <label>User ID (Mobile Number)<input id="lUid" placeholder="Enter User ID" required></label>
  <label>Password<input id="lPwd" type="password" placeholder="Enter Password" required></label>
  <div id="lMsg" class="msg"></div>
  <div class="btns">
    <button class="g" onclick="doLogin()">Submit</button>
    <a class="btn b" href="/signup">Sign Up</a>
  </div>
</div>
<script>
async function doLogin(){
  const m=document.getElementById('lMsg');
  m.style.color='var(--mut)';m.textContent='Signing in...';
  const r=await fetch('/api/client/login',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({uid:lUid.value.trim(),password:lPwd.value})});
  const d=await r.json();
  if(d.ok){location.href=d.redirect||'/client';}
  else{m.style.color='var(--r)';m.textContent='✖ '+(d.error||'Invalid credentials');}
}
</script></body></html>"""


def install(app, get_api, INST, _API, _API_LK, bot):
    @app.route("/signup")
    def signup_page():
        return Response(SIGNUP_HTML, mimetype="text/html")

    @app.route("/login")
    def login_page():
        return Response(LOGIN_HTML, mimetype="text/html")

    @app.route("/api/client/signup", methods=["POST"])
    def api_client_signup():
        d = request.get_json(silent=True) or {}
        name = (d.get("name") or "").strip()
        loc = (d.get("location") or "").strip()
        mob = (d.get("mobile") or "").strip()
        exp = (d.get("experience") or "").strip()
        pwd = d.get("password") or ""
        if not name or not loc or not mob or not pwd:
            return jsonify(ok=False, error="All fields are required"), 400
        auth = _load_json(AUTH_FILE, {"users": {}, "history": []})
        users = auth.setdefault("users", {})
        if mob in users:
            return jsonify(ok=False, error="Mobile number already registered"), 400
        users[mob] = {
            "password": pwd,
            "version": "client",
            "name": name,
            "location": loc,
            "mobile": mob,
            "experience": exp,
            "expiry": "",
            "tabs": ["NIFTY", "BANK NIFTY", "SENSEX"],
            "autotrade": False,
            "backtest": False,
        }
        _save_json(AUTH_FILE, auth)
        return jsonify(ok=True, uid=mob)

    @app.route("/api/client/login", methods=["POST"])
    def api_client_login():
        d = request.get_json(silent=True) or {}
        uid = (d.get("uid") or "").strip()
        pwd = d.get("password") or ""
        auth = _load_json(AUTH_FILE, {"users": {}, "history": []})
        users = auth.get("users", {})
        u = users.get(uid) or users.get(uid.upper())
        if not u or u.get("password") != pwd:
            return jsonify(ok=False, error="Invalid User ID or Password"), 401
        auth.setdefault("history", []).insert(0, {
            "uid": uid,
            "version": u.get("version", "client"),
            "login": dt.datetime.now().strftime("%d/%m/%Y, %I:%M:%S %p"),
            "logout": "-",
            "status": "Online",
        })
        _save_json(AUTH_FILE, auth)
        return jsonify(ok=True, redirect="/" if u.get("version") == "owner" else "/client")
    @app.route("/admin")
    def admin_page():
        return Response(ADMIN_HTML, mimetype="text/html")

    @app.route("/api/admin/overview")
    def api_admin_overview():
        if not _admin_ok(request):
            return jsonify(ok=False, error="Invalid admin password"), 401
        auth = _load_json(AUTH_FILE, {"users": {}, "history": []})
        tg = _load_json(TG_FILE, {"bot_token": "", "enabled": False, "subscribers": []})
        return jsonify(ok=True, users=auth.get("users", {}), history=auth.get("history", []), telegram=tg)

    @app.route("/api/admin/users", methods=["POST"])
    def api_admin_users():
        if not _admin_ok(request):
            return jsonify(ok=False, error="Invalid admin password"), 401
        d = request.get_json(silent=True) or {}
        act = d.get("action")
        uid = (d.get("uid") or "").strip().upper()
        auth = _load_json(AUTH_FILE, {"users": {}, "history": []})
        users = auth.setdefault("users", {})
        if act == "create":
            if not uid:
                return jsonify(ok=False, error="User ID required"), 400
            pwd = _gen_pwd()
            users[uid] = {
                "password": pwd,
                "version": d.get("version", "client"),
                "expiry": d.get("expiry", ""),
                "tabs": d.get("tabs", ["NIFTY", "BANK NIFTY", "SENSEX"]),
                "autotrade": False,
                "backtest": False,
            }
            _save_json(AUTH_FILE, auth)
            return jsonify(ok=True, uid=uid, password=pwd, expiry=users[uid]["expiry"])
        if act == "reset":
            if uid not in users:
                return jsonify(ok=False, error="User not found"), 404
            pwd = _gen_pwd()
            users[uid]["password"] = pwd
            _save_json(AUTH_FILE, auth)
            return jsonify(ok=True, uid=uid, password=pwd)
        if act == "delete":
            users.pop(uid, None)
            _save_json(AUTH_FILE, auth)
            return jsonify(ok=True)
        if act == "update" and uid in users:
            users[uid][d.get("field")] = d.get("value")
            _save_json(AUTH_FILE, auth)
            return jsonify(ok=True)
        return jsonify(ok=False, error="Invalid action"), 400

    @app.route("/api/admin/telegram", methods=["POST"])
    def api_admin_telegram():
        if not _admin_ok(request):
            return jsonify(ok=False, error="Invalid admin password"), 401
        d = request.get_json(silent=True) or {}
        tg = _load_json(TG_FILE, {"bot_token": "", "enabled": False, "subscribers": []})
        act = d.get("action")
        if act == "token":
            tg["bot_token"] = (d.get("token") or "").strip()
        elif act == "toggle":
            tg["enabled"] = not tg.get("enabled", False)
        elif act == "add":
            tg.setdefault("subscribers", []).append({"name": d.get("name", ""), "mobile": d.get("mobile", ""), "chat_id": None})
        elif act == "delete":
            idx = int(d.get("idx", -1))
            if 0 <= idx < len(tg.get("subscribers", [])):
                tg["subscribers"].pop(idx)
        _save_json(TG_FILE, tg)
        return jsonify(ok=True)
