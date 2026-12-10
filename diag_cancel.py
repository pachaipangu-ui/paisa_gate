"""Read-only diagnostic: finds where the cancel icon of a pending order really sits. Clicks NOTHING."""
import json, billa_autotrader as B
from playwright.sync_api import sync_playwright

JS = r"""
(rowIdx) => {
  const rows = [...document.querySelectorAll('[role=row]')].filter(r => !r.querySelector('[role=columnheader]') && r.offsetParent);
  const out = {rows: rows.length, target: null, near: []};
  const r = rows[rowIdx]; if (!r) return out;
  const b = r.getBoundingClientRect();
  out.target = {text: (r.innerText||'').replace(/\s+/g,' ').slice(0,120), html: r.outerHTML.slice(0,1200),
                box: [Math.round(b.x), Math.round(b.y), Math.round(b.width), Math.round(b.height)]};
  const all = [...document.querySelectorAll('svg, i, button, a, span, img, [role=button]')];
  for (const e of all) {
    const q = e.getBoundingClientRect();
    if (!q.width || !q.height || q.width > 80) continue;
    const cy = q.y + q.height/2;
    if (cy < b.y - 4 || cy > b.y + b.height + 4) continue;
    const cs = getComputedStyle(e);
    out.near.push({tag: e.tagName, cls: String(e.getAttribute('class')||'').slice(0,60), id: e.id||'',
      title: e.getAttribute('title')||e.getAttribute('aria-label')||'', cursor: cs.cursor,
      insideRow: r.contains(e), box: [Math.round(q.x), Math.round(q.y), Math.round(q.width), Math.round(q.height)],
      html: e.outerHTML.slice(0,160)});
  }
  return out;
}
"""
with sync_playwright() as p:
    ctx, page = B._launch(p, "SAKTHI")
    page.goto(B.LOGIN_URL, wait_until="domcontentloaded")
    b = B.Broker(page, "SAKTHI")
    print("login:", b.ensure_login())
    b._open("orders_nav", B.ORDERS_URL)
    page.wait_for_timeout(2500)
    n = page.evaluate("() => [...document.querySelectorAll('[role=row]')].filter(r => !r.querySelector('[role=columnheader]') && r.offsetParent).length")
    # scroll every horizontally-scrollable container to the far right so the last columns (actions) get drawn
    moved = page.evaluate("""() => { let m = 0;
        for (const e of document.querySelectorAll('*')) {
          if (e.scrollWidth > e.clientWidth + 20 && e.clientWidth > 300 && /auto|scroll/.test(getComputedStyle(e).overflowX)) { e.scrollLeft = e.scrollWidth; m++; } }
        return m; }""")
    try:
        page.mouse.move(800, 400); page.mouse.wheel(3000, 0)
    except Exception:
        pass
    page.wait_for_timeout(1500)
    print("scrolled containers:", moved)
    print("headers:", page.evaluate("() => [...document.querySelectorAll('[role=columnheader]')].filter(h=>h.offsetParent).map(h=>(h.innerText||'').trim()).join(' | ')"))
    b.shot("diag_scrolled_right")
    res = None
    for i in range(n):
        d = page.evaluate(JS, i)
        if d["target"] and "OPEN" in d["target"]["text"].upper():
            res = d; break
    if res:
        bx = res["target"]["box"]                      # hover the OPEN row: the action icons only exist while the mouse is on the row
        page.mouse.move(bx[0] + 300, bx[1] + bx[3] / 2)
        page.wait_for_timeout(300)
        page.mouse.move(bx[0] + 320, bx[1] + bx[3] / 2)
        page.wait_for_timeout(900)
        res = page.evaluate(JS, i)
        b.shot("diag_hover")
    if not res:
        print("no OPEN row found - keep a pending order and run again")
    else:
        txt = json.dumps(res, indent=1, ensure_ascii=False)
        open("cancel_diag.txt", "w", encoding="utf-8").write(txt)
        print("row:", res["target"]["text"]); print("row box:", res["target"]["box"])
        for e in res["near"]:
            print(e["tag"], "| inside row:", e["insideRow"], "| cursor:", e["cursor"], "| title:", e["title"], "| class:", e["cls"], "| box:", e["box"], "| html:", e["html"][:110])
        print("\nFull details saved in cancel_diag.txt")
    b.shot("diag_orders")
    ctx.close()
