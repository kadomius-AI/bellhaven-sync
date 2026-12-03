"""Regenerate walkthrough screenshots from devserver practice data (no network).
Run: python scripts/walkthrough/capture.py   (needs playwright + chromium, pillow)"""
import io, json, os, sys, tempfile, threading, time
from pathlib import Path
from urllib.parse import urlsplit
ROOT = Path(__file__).resolve().parents[2]; sys.path.insert(0, str(ROOT))
os.environ["BH_BASE_URL"] = "http://practice-devserver.test"
os.environ.pop("BH_TOKEN", None); os.environ.pop("BH_CRM_ACCOUNT_URL", None)
import executor, pipeline, store  # noqa
from app.server import DefaultBackend, create_app  # noqa
from bellhaven.scraper import scrape_locations  # noqa
from crm_client import CRMClient  # noqa
from devserver.app import create_app as create_devserver  # noqa
from PIL import Image
from playwright.sync_api import sync_playwright
OUT = ROOT / "site" / "walkthrough" / "img"; TOKEN = "practice"; BASE = os.environ["BH_BASE_URL"]

class _R:
    def __init__(s, r): s.status_code, s.headers, s.content, s.text, s._r = r.status_code, r.headers, r.data, r.get_data(as_text=True), r
    def json(s): return s._r.get_json()
class _S:
    def __init__(s, c): s.c, s.headers = c, {}
    def request(s, method, url, params=None, json=None, timeout=None):
        return _R(s.c.open(urlsplit(url).path, method=method, query_string=params, json=json, headers=dict(s.headers)))

tc = create_devserver(token=TOKEN).test_client()
crm = CRMClient(BASE, TOKEN, session=_S(tc), max_retries=0)
locs = scrape_locations(BASE, fetch=lambda u: tc.get(urlsplit(u).path, query_string=urlsplit(u).query).get_data(as_text=True))

class Backend(DefaultBackend):
    def apply(self, p): return executor.apply_proposal(crm, p)

def shot(page, name, full=False, clip=None):
    png = OUT / f"{name}.png"
    page.screenshot(path=str(png), full_page=full, clip=clip)
    im = Image.open(png).convert("RGB"); im.save(OUT / f"{name}.webp", "WEBP", quality=80, method=6); png.unlink()
    print(name, im.size)


W, H = 1280, 800
def card(pg, title):
    return pg.locator(".card", has=pg.locator("h3", has_text=title)).first

def snap_box(pg, loc):
    bb = loc.bounding_box()
    x, y, w, h = bb["x"] - 6, bb["y"] - 6, bb["width"] + 12, bb["height"] + 12
    y2 = min(y + h, H - 4); y = max(y, 4)
    return [round(100 * x / W, 2), round(100 * y / H, 2), round(100 * w / W, 2), round(100 * (y2 - y) / H, 2)]

def snap(pg, name, focus, locs):
    """Scroll `focus` near the top, screenshot the viewport, return highlight boxes as % of the frame."""
    pg.evaluate("y=>window.scrollBy(0,y)", focus.bounding_box()["y"] - 90)
    pg.wait_for_timeout(150)
    shot(pg, name)
    return [snap_box(pg, l) for l in locs]

def main():
    tmp = tempfile.mkdtemp(); db = str(Path(tmp) / "s.db")
    pipeline.run(db_path=db, crm=crm, locations=locs, out=io.StringIO())
    conn = store.connect(db)
    props = [dict(p) for p in store.list_proposals(conn, "pending")]
    def pick(pred): return next(p for p in props if pred(p))
    chow = pick(lambda p: p["kind"] == "reparent" and "op\": \"create" in json.dumps(p.get("payload_json", p.get("payload"))))
    dup = pick(lambda p: p["kind"] == "duplicate")
    ff = pick(lambda p: p["kind"] == "field_fix")
    app = create_app(backend=Backend(db), secret_key="walkthrough")
    threading.Thread(target=lambda: app.run(port=5077, use_reloader=False), daemon=True).start(); time.sleep(1)
    U = "http://127.0.0.1:5077"; boxes = {}
    with sync_playwright() as pw:
        b = pw.chromium.launch(); pg = b.new_page(viewport={"width": W, "height": H}); pg.set_default_timeout(5000); pg.on("dialog", lambda d: d.accept())
        pg.goto(U + "/"); pg.wait_for_timeout(200)
        boxes["queue"] = snap(pg, "queue", pg.locator("h1").first, [pg.get_by_text("Re-parent / CHOW").first.locator("xpath=ancestor::*[self::a or self::label or self::span][last()]"), pg.locator("tbody tr").nth(2)])
        pg.goto(f"{U}/proposal/{chow['id']}")
        boxes["chow"] = snap(pg, "chow", card(pg, "Change of ownership"), [card(pg, "Change of ownership"), card(pg, "Revenue / AR")])
        pg.goto(f"{U}/proposal/{dup['id']}")
        boxes["duplicate"] = snap(pg, "duplicate", pg.get_by_text("Back to queue"), [pg.locator(".card").first, card(pg, "What will change").locator("table")])
        pg.goto(f"{U}/proposal/{ff['id']}")
        boxes["fieldfix"] = snap(pg, "fieldfix", card(pg, "What will change"), [card(pg, "What will change").locator("table"), card(pg, "Evidence and reasoning")])
        pg.locator("#rv-a").fill("Panel reviewer")
        pg.locator("form[action$='/approve'] button").first.click(); pg.wait_for_load_state()
        boxes["approved"] = snap(pg, "approved", pg.locator(".flash"), [pg.locator(".flash"), pg.locator(".card.ok, .card.err").first])
        for p in store.list_proposals(conn, "pending"):
            if p["kind"] == "needs_review": continue
            store.claim_for_apply(conn, p["id"], decided_by="Panel reviewer")
            r = executor.apply_proposal(crm, store.get_proposal(conn, p["id"]), conn); assert r["ok"], r
        pg.goto(U + "/history"); pg.wait_for_timeout(200)
        boxes["history"] = snap(pg, "history", pg.locator("h1").first, [pg.locator("tbody tr").first])
        buf = io.StringIO(); c = pipeline.run(db_path=db, crm=crm, locations=locs, out=buf)
        assert c["new"] == 0
        (Path(__file__).resolve().parent / "data.json").write_text(json.dumps({"boxes": boxes, "rerun": buf.getvalue()}, indent=1))
        b.close()

main()
