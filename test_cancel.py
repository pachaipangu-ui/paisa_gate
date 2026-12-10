"""Safe cancel test: cancels ONLY a pending order of the option you give. Place a far-away LIMIT order first (e.g. BUY at Rs 5)."""
import argparse, billa_autotrader as B
from playwright.sync_api import sync_playwright

ap = argparse.ArgumentParser()
ap.add_argument("--user", default="SAKTHI"); ap.add_argument("--index", default="NIFTY")
ap.add_argument("--strike", type=float, required=True); ap.add_argument("--type", default="CE")
ap.add_argument("--expiry", required=True); ap.add_argument("--side", default="BUY")
a = ap.parse_args()
B.DRY_RUN = False                      # cancelling only; no order is placed by this script
with sync_playwright() as p:
    ctx, page = B._launch(p, a.user.upper())
    page.goto(B.LOGIN_URL, wait_until="domcontentloaded")
    b = B.Broker(page, a.user.upper())
    print("login:", b.ensure_login())
    job = dict(index=a.index.upper(), strike=a.strike, typ=a.type, expiry=B._to_date(a.expiry), symbol="TEST", lot=65)
    print("pending found:", len(b.pending_orders(job, a.side.upper())))
    input("Press Enter to CANCEL it now (Ctrl+C to stop)... ")
    print("cancelled:", b.cancel_pending(job, a.side.upper()))
    print("pending after:", len(b.pending_orders(job, a.side.upper())))
    print("screenshot:", b.shot("cancel_test"))
    ctx.close()
