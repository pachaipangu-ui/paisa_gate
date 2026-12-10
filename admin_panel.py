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
<script src="https://cdn.tailwindcss.com"></script>
<style>
@keyframes fadeUp{from{opacity:0;transform:translateY(12px)}to{opacity:1;transform:translateY(0)}}
.anim-up{animation:fadeUp .35s ease-out both}
.card{background:rgba(19,25,34,.85);backdrop-filter:blur(12px);border:1px solid #232c3b;border-radius:14px;padding:18px;transition:border-color .2s,box-shadow .2s}
.card:hover{border-color:#334155;box-shadow:0 8px 30px rgba(0,0,0,.35)}
input,select,textarea{background:#0b0f14;border:1px solid #232c3b;color:#e6edf3;border-radius:8px;padding:7px 10px;font-size:12px;transition:border-color .2s,box-shadow .2s}
input:focus,select:focus{outline:none;border-color:#10b981;box-shadow:0 0 0 2px rgba(16,185,129,.2)}
button{border:none;border-radius:8px;padding:7px 12px;font-weight:600;font-size:12px;cursor:pointer;color:#fff;background:#334155;transition:transform .12s,opacity .15s,background .15s}
button:hover{opacity:.92}button:active{transform:scale(.96)}
button.g{background:#10b981}button.r{background:#ef4444}button.b{background:#3b82f6}
table{width:100%;border-collapse:collapse;margin-top:10px;font-size:12px}
th,td{text-align:left;padding:9px 8px;border-bottom:1px solid #1e293b}
th{color:#94a3b8;font-weight:600}tr{transition:background .15s}tbody tr:hover{background:rgba(255,255,255,.03)}
.on{color:#10b981;font-weight:600}.off{color:#64748b}.warn{color:#f59e0b;font-weight:600}.mut{color:#94a3b8}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.msg{font-size:12px;margin-top:6px;min-height:16px}
</style></head><body class="bg-[#0b0f14] text-slate-100 min-h-screen p-4">
<div class="max-w-7xl mx-auto flex flex-col gap-4 anim-up">
  <div class="card row justify-between">
    <div class="row"><span class="text-lg font-bold tracking-tight">⚙ Paisa Gate Admin Panel</span><span id="authState" class="text-xs px-2.5 py-0.5 rounded-full bg-slate-800 text-slate-400">Locked</span></div>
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
      <h3>3. Users</h3>
      <div class="row" style="margin-bottom:8px">
        <span style="font-size:15px">🔍</span>
        <input id="uSearch" placeholder="Find user ID or name — type to bring to top" oninput="renderUsers()" style="flex:1;min-width:240px">
        <button onclick="uSearch.value='';renderUsers()">Clear</button>
      </div>
      <div style="font-weight:700;margin-bottom:10px">👥 Total users: <span id="uCount">0</span> &bull; Connected now: <span id="uOnline">0</span></div>
      <div class="row" style="padding:8px;border:1px dashed var(--bd);border-radius:8px;margin-bottom:10px">
        <span>Selected: <b id="selCnt">0</b></span>
        <button onclick="selAll(true)">Select</button>
        <button onclick="selAll(false)">Clear</button>
        <button class="r" onclick="bulkAct('reset')">Reset password</button>
        <button onclick="bulkAct('logout')">Logout</button>
        <button class="g" onclick="bulkAct('at_allow')">Auto-trade: Allow</button>
        <button onclick="bulkAct('at_block')">Auto-trade: Block</button>
        <button class="g" onclick="bulkAct('bt_allow')">Back Test: Allow</button>
        <button onclick="bulkAct('bt_block')">Back Test: Block</button>
        <input id="bulkExp" type="date">
        <button onclick="bulkAct('expiry')">Set expiry</button>
        <button class="r" onclick="bulkAct('delete')">Delete</button>
      </div>
      <div style="overflow-x:auto">
        <table><thead><tr>
          <th><input type="checkbox" id="chkAll" onchange="selAll(this.checked)"></th>
          <th>User ID / Name</th><th>Version</th><th>Status</th><th>Login time</th><th>Logout time</th><th>Expiry date</th><th>Tabs</th><th>Auto-trade</th><th>Back Test</th><th>Actions</th>
        </tr></thead>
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
function selAll(v){document.querySelectorAll('.uchk').forEach(c=>c.checked=v);if(chkAll)chkAll.checked=v;updSel();}
function updSel(){selCnt.textContent=document.querySelectorAll('.uchk:checked').length;}
function getSel(){return [...document.querySelectorAll('.uchk:checked')].map(c=>c.dataset.uid);}
async function bulkAct(act){
  const uids=getSel();if(!uids.length)return alert('Select at least one user');
  if(act==='delete'&&!confirm('Delete '+uids.length+' users?'))return;
  const r=await fetch('/api/admin/users',{method:'POST',headers:hdr(),body:JSON.stringify({action:'bulk',bulk_action:act,uids,expiry:bulkExp.value})});
  const d=await r.json();if(d.passwords){alert('Reset passwords:\n'+d.passwords.map(x=>x.uid+': '+x.password).join('\n'));}
  unlock();
}
async function saveRow(uid){
  const p=uid.replace(/[^a-zA-Z0-9_-]/g,'_');
  const tabs=[];['NIFTY','BANK NIFTY','SENSEX','Equity'].forEach(t=>{if(document.getElementById('tb_'+p+'_'+t.replace(' ','_')).checked)tabs.push(t);});
  await fetch('/api/admin/users',{method:'POST',headers:hdr(),body:JSON.stringify({action:'save_row',uid,
    version:document.getElementById('ver_'+p).value,
    expiry:document.getElementById('exp_'+p).value,
    tabs,
    autotrade:document.getElementById('at_'+p).checked,
    backtest:document.getElementById('bt_'+p).checked})});
  unlock();
}
async function forceLogout(uid){
  await fetch('/api/admin/users',{method:'POST',headers:hdr(),body:JSON.stringify({action:'logout',uid})});unlock();
}
function renderUsers(){
  const q=(uSearch.value||'').trim().toUpperCase();
  let entries=Object.entries(DATA.users||{});
  if(q){
    entries.sort(([k1,v1],[k2,v2])=>{
      const m1=(k1.toUpperCase().includes(q)||(v1.name||'').toUpperCase().includes(q))?0:1;
      const m2=(k2.toUpperCase().includes(q)||(v2.name||'').toUpperCase().includes(q))?0:1;
      return m1-m2;
    });
  }
  uCount.textContent=entries.length;
  uOnline.textContent=entries.filter(([,v])=>v.status==='Online').length;
  uBody.innerHTML=entries.map(([u,v])=>{
    const p=u.replace(/[^a-zA-Z0-9_-]/g,'_'), tabs=v.tabs||['NIFTY','BANK NIFTY','SENSEX'], st=v.status||'Offline';
    const sc=st==='Online'?'on':(st==='Away'?'warn':'off');
    return `<tr>
      <td><input type="checkbox" class="uchk" data-uid="${u}" onchange="updSel()"></td>
      <td><b>${u}</b>${v.name?'<br><span class="mut">'+v.name+'</span>':''}</td>
      <td><select id="ver_${p}"><option value="client" ${v.version!=='owner'?'selected':''}>Client</option><option value="owner" ${v.version==='owner'?'selected':''}>Owner</option></select></td>
      <td class="${sc}">${st}</td>
      <td>${v.login_time||'-'}</td>
      <td>${v.logout_time||'-'}</td>
      <td><input type="date" id="exp_${p}" value="${v.expiry||''}"></td>
      <td style="white-space:nowrap">${['NIFTY','BANK NIFTY','SENSEX','Equity'].map(t=>`<label style="margin-right:6px"><input type="checkbox" id="tb_${p}_${t.replace(' ','_')}" ${tabs.includes(t)?'checked':''}> ${t}</label>`).join('')}</td>
      <td><label><input type="checkbox" id="at_${p}" ${v.autotrade?'checked':''}> Allow</label></td>
      <td><label><input type="checkbox" id="bt_${p}" ${v.backtest?'checked':''}> Allow</label></td>
      <td class="row" style="flex-wrap:nowrap">
        <button onclick="saveRow('${u}')">Save</button>
        <button class="r" onclick="resetUser('${u}')">Reset password</button>
        <button onclick="forceLogout('${u}')">Force logout</button>
        <button class="r" onclick="delUser('${u}')">Delete</button>
      </td></tr>`;
  }).join('');
  updSel();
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
<script src="https://cdn.tailwindcss.com"></script>
<style>@keyframes fadeUp{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:translateY(0)}}.anim-up{animation:fadeUp .35s ease-out both}</style>
</head><body class="bg-[#0b0f14] text-slate-100 min-h-screen flex items-center justify-center p-4">
<div class="w-full max-w-md bg-[#131922]/90 backdrop-blur-md border border-slate-800 rounded-2xl p-6 shadow-2xl flex flex-col gap-3 anim-up">
  <h2 class="text-xl font-bold text-white">Client Sign Up</h2>
  <label class="text-xs text-slate-400 flex flex-col gap-1">Name<input id="sName" placeholder="Enter your full name" class="bg-[#0b0f14] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white focus:outline-none focus:border-emerald-500 transition"></label>
  <label class="text-xs text-slate-400 flex flex-col gap-1">Location<input id="sLoc" placeholder="City / Location" class="bg-[#0b0f14] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white focus:outline-none focus:border-emerald-500 transition"></label>
  <label class="text-xs text-slate-400 flex flex-col gap-1">Mobile Number (User ID)<input id="sMob" type="tel" placeholder="10-digit mobile number" class="bg-[#0b0f14] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white focus:outline-none focus:border-emerald-500 transition"></label>
  <label class="text-xs text-slate-400 flex flex-col gap-1">Market Experience<select id="sExp" class="bg-[#0b0f14] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white focus:outline-none focus:border-emerald-500 transition"><option value="Beginner (0-1 yr)">Beginner (0-1 yr)</option><option value="Intermediate (1-3 yrs)">Intermediate (1-3 yrs)</option><option value="Experienced (3+ yrs)">Experienced (3+ yrs)</option></select></label>
  <label class="text-xs text-slate-400 flex flex-col gap-1">New Password<input id="sPwd" type="password" placeholder="Create password" class="bg-[#0b0f14] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white focus:outline-none focus:border-emerald-500 transition"></label>
  <label class="text-xs text-slate-400 flex flex-col gap-1">Confirm Password<input id="sCpwd" type="password" placeholder="Confirm password" class="bg-[#0b0f14] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white focus:outline-none focus:border-emerald-500 transition"></label>
  <div id="sMsg" class="text-xs min-h-[18px]"></div>
  <button onclick="doSignup()" class="bg-emerald-500 hover:bg-emerald-600 active:scale-95 transition text-white font-semibold py-2.5 rounded-lg">Submit</button>
  <div class="flex justify-between items-center text-xs text-slate-400 pt-1"><span>Already have an account?</span><a href="/login" class="text-blue-400 hover:underline">Client Login →</a></div>
</div>
<script>
async function doSignup(){
  const m=document.getElementById('sMsg');
  const pwd=sPwd.value, cpwd=sCpwd.value;
  if(!sName.value.trim()||!sLoc.value.trim()||!sMob.value.trim()||!pwd){m.style.color='#ef4444';m.textContent='Please fill all fields';return;}
  if(pwd!==cpwd){m.style.color='#ef4444';m.textContent='Passwords do not match';return;}
  m.style.color='#94a3b8';m.textContent='Submitting...';
  const r=await fetch('/api/client/signup',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({name:sName.value.trim(),location:sLoc.value.trim(),mobile:sMob.value.trim(),experience:sExp.value,password:pwd})});
  const d=await r.json();
  if(d.ok){m.style.color='#10b981';m.innerHTML='✔ Account created! User ID: <b>'+d.uid+'</b> (7 days valid). <a href="/login" class="underline text-blue-400">Login now →</a>';}
  else{m.style.color='#ef4444';m.textContent='✖ '+(d.error||'Failed');}
}
</script></body></html>"""

LOGIN_HTML = r"""<!doctype html><html data-theme="dark"><head><meta charset="utf-8">
<title>PAISAGATE — Client Login</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<script src="https://cdn.tailwindcss.com"></script>
<style>@keyframes fadeUp{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:translateY(0)}}.anim-up{animation:fadeUp .35s ease-out both}</style>
</head><body class="bg-[#0b0f14] text-slate-100 min-h-screen flex items-center justify-center p-4">
<div class="w-full max-w-sm bg-[#131922]/90 backdrop-blur-md border border-slate-800 rounded-2xl p-6 shadow-2xl flex flex-col gap-3 anim-up">
  <h2 class="text-xl font-bold text-white">Client Login</h2>
  <label class="text-xs text-slate-400 flex flex-col gap-1">User ID (Mobile Number)<input id="lUid" placeholder="Enter User ID" class="bg-[#0b0f14] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white focus:outline-none focus:border-emerald-500 transition"></label>
  <label class="text-xs text-slate-400 flex flex-col gap-1">Password<input id="lPwd" type="password" placeholder="Enter Password" class="bg-[#0b0f14] border border-slate-700 rounded-lg px-3 py-2 text-sm text-white focus:outline-none focus:border-emerald-500 transition"></label>
  <div id="lMsg" class="text-xs min-h-[18px]"></div>
  <div class="flex gap-2 pt-1">
    <button onclick="doLogin()" class="flex-1 bg-emerald-500 hover:bg-emerald-600 active:scale-95 transition text-white font-semibold py-2.5 rounded-lg">Submit</button>
    <a href="/signup" class="flex-1 bg-blue-500 hover:bg-blue-600 active:scale-95 transition text-white font-semibold py-2.5 rounded-lg text-center">Sign Up</a>
  </div>
</div>
<script>
async function doLogin(){
  const m=document.getElementById('lMsg');
  m.style.color='#94a3b8';m.textContent='Signing in...';
  const r=await fetch('/api/client/login',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({uid:lUid.value.trim(),password:lPwd.value})});
  const d=await r.json();
  if(d.ok){location.href=d.redirect||'/client';}
  else{m.style.color='#ef4444';m.textContent='✖ '+(d.error||'Invalid credentials');}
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
        exp_7d = (dt.date.today() + dt.timedelta(days=7)).strftime("%Y-%m-%d")
        users[mob] = {
            "password": pwd,
            "version": "client",
            "name": name,
            "location": loc,
            "mobile": mob,
            "experience": exp,
            "expiry": exp_7d,
            "status": "Offline",
            "login_time": "-",
            "logout_time": "-",
            "tabs": ["NIFTY", "BANK NIFTY", "SENSEX"],
            "autotrade": False,
            "backtest": False,
        }
        _save_json(AUTH_FILE, auth)
        return jsonify(ok=True, uid=mob, expiry=exp_7d)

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
        exp_str = u.get("expiry") or ""
        if exp_str:
            try:
                if dt.date.today() > dt.datetime.strptime(exp_str, "%Y-%m-%d").date():
                    return jsonify(ok=False, error="Account expired. Please contact admin."), 403
            except ValueError:
                pass
        now_str = dt.datetime.now().strftime("%d/%m/%Y, %I:%M:%S %p")
        u["status"] = "Online"
        u["login_time"] = now_str
        u["logout_time"] = "-"
        auth.setdefault("history", []).insert(0, {
            "uid": uid,
            "version": u.get("version", "client"),
            "login": now_str,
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
        if act == "save_row" and uid in users:
            users[uid]["version"] = d.get("version", "client")
            users[uid]["expiry"] = d.get("expiry", "")
            users[uid]["tabs"] = d.get("tabs", [])
            users[uid]["autotrade"] = bool(d.get("autotrade"))
            users[uid]["backtest"] = bool(d.get("backtest"))
            _save_json(AUTH_FILE, auth)
            return jsonify(ok=True)
        if act == "logout" and uid in users:
            users[uid]["status"] = "Logged out"
            users[uid]["logout_time"] = dt.datetime.now().strftime("%d/%m/%Y, %I:%M:%S %p")
            _save_json(AUTH_FILE, auth)
            return jsonify(ok=True)
        if act == "bulk":
            ba = d.get("bulk_action")
            uids = d.get("uids") or []
            pwds = []
            for k in uids:
                if k not in users:
                    continue
                if ba == "delete":
                    users.pop(k, None)
                elif ba == "reset":
                    p = _gen_pwd()
                    users[k]["password"] = p
                    pwds.append({"uid": k, "password": p})
                elif ba == "logout":
                    users[k]["status"] = "Logged out"
                    users[k]["logout_time"] = dt.datetime.now().strftime("%d/%m/%Y, %I:%M:%S %p")
                elif ba == "at_allow":
                    users[k]["autotrade"] = True
                elif ba == "at_block":
                    users[k]["autotrade"] = False
                elif ba == "bt_allow":
                    users[k]["backtest"] = True
                elif ba == "bt_block":
                    users[k]["backtest"] = False
                elif ba == "expiry":
                    users[k]["expiry"] = d.get("expiry", "")
            _save_json(AUTH_FILE, auth)
            return jsonify(ok=True, passwords=pwds if pwds else None)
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
