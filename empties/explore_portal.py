"""Dev helper: sign in to a portal and look around (screenshots + text in /captures/_portals/explore/).
Usage inside tms-empties: python explore_portal.py fenix|etslink"""
import json, sys
from pathlib import Path
import psycopg2
from playwright.sync_api import sync_playwright
import capture, portals

OUT = Path("/captures/_portals/explore"); OUT.mkdir(parents=True, exist_ok=True)

def dump(page, name):
    page.screenshot(path=str(OUT / f"{name}.jpg"), full_page=True, type="jpeg", quality=70)
    texts = []
    for f in page.frames:
        try:
            texts.append({"frame": f.url, "text": f.evaluate("() => document.body ? document.body.innerText : ''")[:20000]})
        except Exception as e:
            texts.append({"frame": f.url, "err": str(e)[:100]})
    (OUT / f"{name}.json").write_text(json.dumps({"url": page.url, "frames": texts}, indent=1))
    print("saved", name, page.url[:120], [t["frame"][:80] for t in texts])

def fenix(page):
    page.get_by_text("FMS Terminal Schedule").click(); page.wait_for_timeout(1500)
    items = page.evaluate("""() => [...document.querySelectorAll('a,[role=menuitem],mat-list-item,.mat-list-item')]
        .map(a => ({t:(a.innerText||'').trim(), h:a.href||''})).filter(a=>a.t)""")
    print(json.dumps(items, indent=0)[:3000])
    for slug in ("emptygateschedule", "gateschedule"):
        page.locator(f'a[href$="/{slug}"]').first.click()
        try: page.wait_for_load_state("networkidle", timeout=20000)
        except Exception: pass
        page.wait_for_timeout(4000)
        dump(page, "fenix-" + slug)
    return items

def etslink(page):
    page.wait_for_timeout(3000)
    dump(page, "etslink-terminal-info")
    page.click("input[placeholder], .x-form-trigger", timeout=5000) if False else None
    combo = page.locator("text=FUNCTION").first
    try:
        page.locator(".x-form-trigger").first.click(); page.wait_for_timeout(1500)
        opts = page.locator(".x-boundlist-item").all_inner_texts()
        print("FUNCTION options:", opts)
    except Exception as e:
        print("function menu err", e)

def tideworks(page):
    for label, name in (("EMPTY RECEIVING", "empty"), ("Hours", "hours")):
        href = page.evaluate("(t) => ([...document.querySelectorAll('a')].find(a => a.innerText.trim().toUpperCase() === t.toUpperCase()) || {}).href", label)
        print(label, "->", href)
        if not href:
            continue
        page.goto(href, wait_until="domcontentloaded"); page.wait_for_timeout(3000)
        dump(page, f"{site}-{name}")
        grids = page.evaluate(capture.GRID_JS, page.locator("body").element_handle())
        (OUT / f"{site}-{name}-tables.json").write_text(json.dumps(grids, indent=1))
        print(name, "tables:", len(grids), [len(g["rows"]) for g in grids])
        imgs = page.evaluate("() => [...document.querySelectorAll('img, iframe, embed, object')].map(e => (e.tagName + ' ' + (e.src || e.data || '')).slice(0, 150))")
        print(name, "media:", imgs[:15])


site = sys.argv[1]
conn = psycopg2.connect(capture.DB)
with sync_playwright() as p:
    b = p.chromium.launch(args=["--disable-dev-shm-usage"])
    ctx = portals.new_context(b, capture.UA)
    xhr = []
    def on_resp(r):
        try:
            if "token" in r.url or "/self/" in r.url:   # never save sign-in tokens or account details
                return
            if "json" in (r.headers.get("content-type") or "") and r.request.resource_type in ("xhr", "fetch"):
                body = r.text()
                xhr.append({"url": r.url, "status": r.status, "len": len(body), "body": body[:60000]})
        except Exception:
            pass
    ctx.on("response", on_resp)
    ok, msg, page = portals.sign_in(ctx, site, *portals.get_login(conn, site))
    print("signin", ok, msg)
    if ok:
        {"fenix": fenix, "etslink": etslink, "tw_pct": tideworks, "tw_piera": tideworks}[site](page)
    (OUT / f"{site}-xhr.json").write_text(json.dumps(xhr, indent=1))
    print("xhr:", [(x["url"][:110], x["status"], x["len"]) for x in xhr])
    b.close()
