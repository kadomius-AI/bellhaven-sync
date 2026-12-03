"""Flask app: fake CRM API under /api/v1 and fake public website."""
import copy
import html
import itertools
import os
import threading
from pathlib import Path

from flask import Flask, abort, jsonify, request

from . import seed

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
PER_PAGE = 6
WRITABLE_BLOCKED = {"id"}

HEADER = ('<header><a href="/">Bellhaven <span>Senior Living</span></a><nav><a href="/">Home</a>'
          '<a href="/communities">Our Communities</a><a href="/about">About Us</a></nav></header>')
FOOTER = ('<footer>&copy; 2026 Bellhaven Senior Living. All rights reserved. &middot; '
          'Corporate Office: 400 Bellhaven Way, Columbus, OH</footer>')


def _page(title, main):
    return (f"<!DOCTYPE html><html><head><title>{html.escape(title)}</title></head><body>"
            f"{HEADER}<main>{main}</main>{FOOTER}</body></html>")


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with getattr(self, "lock", threading.Lock()):
            self.accounts = {a["id"]: {k: v for k, v in copy.deepcopy(a).items() if k != "_case"}
                             for a in seed.ACCOUNTS}
            self.cases = {a["id"]: a["_case"] for a in seed.ACCOUNTS}
            self.counter = itertools.count(9001)
            self.writes = []


def create_app(token=None):
    app = Flask(__name__)
    token = token or os.environ.get("DEVSERVER_TOKEN", "dev-token")
    st = State()
    app.config["state"] = st

    def auth():
        h = request.headers.get("Authorization", "")
        if not h.startswith("Bearer "):
            abort(401)
        if h[7:] != token:
            abort(403)

    @app.errorhandler(401)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(422)
    def err(e):
        if request.path.startswith("/api/"):
            return jsonify({"detail": e.description}), e.code
        return e

    def bad(msg, loc):
        return jsonify({"detail": [{"loc": loc, "msg": msg, "type": "value_error"}]}), 422

    # ------------------------------------------------------------ API
    @app.get("/api/v1/me")
    def me():
        auth()
        return jsonify({"user": "devserver", "org": "Bellhaven sandbox (local fake)"})

    @app.get("/api/v1/accounts")
    def list_accounts():
        auth()
        try:
            page = int(request.args.get("page", 1))
            size = int(request.args.get("page_size", 50))
        except ValueError:
            return bad("not an integer", ["query", "page"])
        if page < 1 or not 1 <= size <= 100:  # server-side cap like many FastAPI apps
            return bad("page>=1 and 1<=page_size<=100", ["query", "page_size"])
        q = request.args.get("q", "").lower()
        with st.lock:
            rows = sorted(st.accounts.values(), key=lambda a: a["id"])
            if q:
                rows = [a for a in rows if q in (a.get("name") or "").lower()]
            for f in ("parent_id", "city", "state", "zip", "street"):
                v = request.args.get(f, "")
                if v:
                    rows = [a for a in rows if str(a.get(f) or "").lower() == v.lower()]
            total = len(rows)
            items = copy.deepcopy(rows[(page - 1) * size: page * size])
        return jsonify({"items": items, "total": total, "page": page, "page_size": size})

    @app.post("/api/v1/accounts")
    def create_account():
        auth()
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not body.get("name"):
            return bad("name required", ["body", "name"])
        with st.lock:
            if body.get("parent_id") and body["parent_id"] not in st.accounts:
                return bad("unknown parent_id", ["body", "parent_id"])
            aid = f"ACC-{next(st.counter)}"
            acc = {"id": aid, "lifetime_revenue": 0, "outstanding_ar": 0, "chow_current_account": None,
                   "duplicate_of_account": None, "status": "Active", "note": "", "parent_id": None}
            acc.update({k: v for k, v in body.items() if k not in WRITABLE_BLOCKED})
            st.accounts[aid] = acc
            st.writes.append(("POST", aid, body))
            return jsonify(copy.deepcopy(acc)), 201

    @app.get("/api/v1/accounts/<aid>")
    def get_account(aid):
        auth()
        with st.lock:
            if aid not in st.accounts:
                abort(404, "account not found")
            return jsonify(copy.deepcopy(st.accounts[aid]))

    @app.patch("/api/v1/accounts/<aid>")
    def patch_account(aid):
        auth()
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return bad("JSON object required", ["body"])
        with st.lock:
            if aid not in st.accounts:
                abort(404, "account not found")
            for ref in ("parent_id", "chow_current_account", "duplicate_of_account"):
                if body.get(ref) and body[ref] not in st.accounts:
                    return bad(f"unknown {ref}", ["body", ref])
            st.accounts[aid].update({k: v for k, v in body.items() if k not in WRITABLE_BLOCKED})
            st.writes.append(("PATCH", aid, body))
            return jsonify(copy.deepcopy(st.accounts[aid]))

    # ------------------------------------------------------------ dev helpers
    @app.post("/__reset")
    def reset():
        st.reset()
        return jsonify({"ok": True, "accounts": len(st.accounts)})

    @app.get("/__writes")
    def writes():
        return jsonify(st.writes)

    @app.get("/__cases")
    def cases():
        return jsonify(st.cases)

    # ------------------------------------------------------------ website
    @app.get("/")
    def home():
        return _page("Bellhaven Senior Living",
                     f"<h1>Bellhaven Senior Living</h1><p>{len(seed.LOCATIONS) + 1} communities across the Midwest.</p>"
                     '<a href="/communities">Our Communities</a>')

    @app.get("/communities")
    def listing():
        try:
            page = max(1, int(request.args.get("page", 1)))
        except ValueError:
            page = 1
        pages = (len(seed.LOCATIONS) + PER_PAGE - 1) // PER_PAGE
        chunk = seed.LOCATIONS[(page - 1) * PER_PAGE: page * PER_PAGE]
        cards = "".join(
            f'<div class="card"><h3><a href="/communities/{slug}">{html.escape(name)}</a></h3>'
            f"<p>{html.escape(city)}, {st_}</p>" + "".join(f"<span>{html.escape(c)}</span>" for c in care) + "</div>"
            for slug, name, _s, city, st_, _z, _p, _ad, care in chunk)
        nxt = f' <a href="/communities?page={page + 1}">Next &rarr;</a>' if page < pages else ""
        main = (f"<h1>Our Communities</h1><p>Page {page} of {pages} &middot; {len(seed.LOCATIONS)} communities listed</p>"
                f'<div class="grid">\n{cards}\n</div><div class="pager"><span>Page {page} / {pages}</span>{nxt}</div>')
        return _page("Our Communities", main)

    @app.get("/communities/<slug>")
    def detail(slug):
        fx = FIXTURES / f"detail_{slug}.html"
        if fx.exists():  # reuse the captured fixture markup verbatim
            return fx.read_text(encoding="utf-8")
        loc = next((l for l in seed.LOCATIONS if l[0] == slug), None)
        if not loc:
            abort(404)
        _slug, name, street, city, st_, zip_, phone, admin, care = loc
        e = html.escape
        main = (f"<h1>{e(name)}</h1><section><h2>Address</h2><p>{e(street)}<br>{e(city)}, {st_} {zip_}</p></section>"
                "<section><h2>Care Offerings</h2><ul>" + "".join(f"<li>{e(c)}</li>" for c in care) + "</ul></section>"
                f"<section><h2>Administrator</h2><p>{e(admin)}</p></section>"
                f"<section><h2>Phone</h2><p>{e(phone)}</p></section>"
                '<a href="/communities">&larr; Back to all communities</a>')
        return _page(f"{name} — Bellhaven Senior Living", main)

    return app
