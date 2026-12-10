"""Generate static frontend/index.html for Netlify deployment."""
import json
import os
import nifty_dashboard as nd
import equity_tab
import backtest_tab

os.makedirs("frontend", exist_ok=True)

page = (
    nd.PAGE
    .replace("/*CX_CSS*/", equity_tab.CSS + backtest_tab.CSS)
    .replace("<!--CX_HTML-->", equity_tab.HTML)
    .replace("/*CX_JS*/", equity_tab.JS + backtest_tab.JS)
    .replace("<!--BT_BTN-->", backtest_tab.BTN)
    .replace("<!--BT_HTML-->", backtest_tab.HTML)
    .replace("/*IDX_KEYS*/", json.dumps(list(nd.INST)))
)

api_hook = '<script src="/config.js"></script>\n<script>\n(function(){const _f=window.fetch;window.fetch=function(u,o){if(typeof u==="string"&&u.startsWith("/api/")&&window.API_BASE){u=window.API_BASE.replace(/\\/$/,"")+u;}return _f.call(this,u,o);};})();\n</script>\n'
page = page.replace("<head>", "<head>\n" + api_hook, 1)

with open(os.path.join("frontend", "index.html"), "w", encoding="utf-8") as f:
    f.write(page)

print("Generated frontend/index.html")
