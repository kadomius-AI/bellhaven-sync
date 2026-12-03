"""Scrape Bellhaven community locations from the public website.

Site structure (observed):
  /communities?page=N   paginated directory (16 per page, "Next →" link until last page)
                        each card: <h3><a href="/communities/<slug>">Name</a></h3>, "City, ST",
                        one line per care offering
  /communities/<slug>   detail page with labelled sections:
                        Address (street line, "City, ST 12345"), Care Offerings,
                        Administrator, Phone

The parser is label/text based (not class based) so it tolerates markup changes.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from crm_client import site_base  # noqa: E402  (BH_BASE_URL = site root)
from matcher import norm_zip  # noqa: E402  (single definition of a 5-digit zip)

log = logging.getLogger(__name__)
DETAIL_WORKERS = 8
DETAIL_RE = re.compile(r"^/communities/([a-z0-9][a-z0-9-]*)/?$")
CSZ_RE = re.compile(r"^(?P<city>.+?),\s*(?P<state>[A-Za-z]{2})\.?\s+(?P<zip>\d{5})(?:-\d{4})?$")
CS_RE = re.compile(r"^(?P<city>.+?),\s*(?P<state>[A-Za-z]{2})$")
LABELS = {"address", "care offerings", "care offering", "administrator", "phone",
          "executive director", "contact"}

Fetcher = Callable[[str], str]


def clean(s: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def _lines(node) -> list[str]:
    return [t for t in (clean(s) for s in node.stripped_strings) if t]


def http_fetcher(session: Optional[requests.Session] = None, retries: int = 3) -> Fetcher:
    sess = session or requests.Session()
    sess.headers.setdefault("User-Agent", "bellhaven-reconciler/1.0")

    def fetch(url: str) -> str:
        last = None
        for attempt in range(retries):
            try:
                r = sess.get(url, timeout=20)
                if r.status_code >= 500 or r.status_code == 429:
                    raise requests.HTTPError(f"{r.status_code} for {url}")
                r.raise_for_status()
                return r.text
            except requests.RequestException as e:
                last = e
                time.sleep(1.5 * (attempt + 1))
        raise last  # type: ignore[misc]

    return fetch


def parse_listing(html: str, page_url: str) -> tuple[list[dict], Optional[str]]:
    """Return (cards, next_page_url)."""
    soup = BeautifulSoup(html, "html.parser")
    cards, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"])
        if not DETAIL_RE.match(urlparse(href).path) or href in seen:
            continue
        name = clean(a.get_text())
        if not name or "back" in name.lower():
            continue
        seen.add(href)
        # card container = nearest ancestor that contains only this detail link
        card = a
        for parent in a.parents:
            if parent.name in ("body", "html", "[document]"):
                break
            links = {urljoin(page_url, x["href"]) for x in parent.find_all("a", href=True)
                     if DETAIL_RE.match(urlparse(urljoin(page_url, x["href"])).path)}
            if len(links) > 1:
                break
            card = parent
        lines = [l for l in _lines(card) if l != name]
        city = state = ""
        offerings = []
        for l in lines:
            m = CS_RE.match(l)
            if m and not city:
                city, state = m.group("city"), m.group("state").upper()
            else:
                offerings.append(l)
        cards.append({"name": name, "url": href, "city": city, "state": state,
                      "care_offerings": offerings})
    nxt = None
    for a in soup.find_all("a", href=True):
        txt = clean(a.get_text()).lower()
        if txt.startswith("next") or a.get("rel") == ["next"]:
            nxt = urljoin(page_url, a["href"])
            break
    return cards, nxt


def parse_detail(html: str, url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "header", "footer", "nav"]):
        tag.decompose()
    h1 = soup.find("h1")
    name = clean(h1.get_text()) if h1 else ""
    lines = _lines(soup.find("main") or soup.body or soup)
    sections: dict[str, list[str]] = {}
    cur = None
    for l in lines:
        low = l.lower().rstrip(":")
        if low in LABELS:
            cur = low
            sections.setdefault(cur, [])
        elif l.startswith("←") or l.lower().startswith("back to"):
            cur = None
        elif cur:
            sections[cur].append(l)
    addr = sections.get("address", [])
    street, city, state, zip_ = "", "", "", ""
    for i, l in enumerate(addr):
        m = CSZ_RE.match(l)
        if m:
            city, state, zip_ = m.group("city"), m.group("state").upper(), norm_zip(m.group("zip"))
            street = clean(" ".join(addr[:i]))
            break
    else:
        if addr:
            street = addr[0]
    offerings = sections.get("care offerings", []) or sections.get("care offering", [])
    phone = (sections.get("phone") or [""])[0]
    admin = (sections.get("administrator") or [""])[0]
    return {"name": name, "address": street, "city": city, "state": state, "zip": zip_,
            "care_offerings": offerings, "phone": phone, "administrator": admin, "url": url}


def scrape_locations(base_url: Optional[str] = None, fetch: Optional[Fetcher] = None,
                     max_pages: int = 50) -> list[dict]:
    base_url = site_base(base_url)
    fetch = fetch or http_fetcher()
    url: Optional[str] = urljoin(base_url + "/", "communities")
    visited, cards = set(), []
    while url and url not in visited and len(visited) < max_pages:
        visited.add(url)
        page_cards, url = parse_listing(fetch(url), url)
        cards.extend(page_cards)
    uniq = {}
    for c in cards:  # absolute URL (base + path) so it can be written to `website` as-is
        c["url"] = urljoin(base_url + "/", c["url"])
        uniq.setdefault(c["url"], c)

    def detail(c):
        try:
            return parse_detail(fetch(c["url"]), c["url"])
        except Exception as e:  # detail failure: fall back to card data, but say so
            log.warning("detail page failed for %s: %s: %s (using listing card only)",
                        c["url"], type(e).__name__, e)
            return {}

    with ThreadPoolExecutor(DETAIL_WORKERS) as ex:
        details = list(ex.map(detail, uniq.values()))
    out = []
    for c, d in zip(uniq.values(), details):
        rec = {
            "name": clean(d.get("name") or c["name"]),
            "address": clean(d.get("address")),
            "city": clean(d.get("city") or c["city"]),
            "state": (d.get("state") or c["state"] or "").upper()[:2],
            "zip": norm_zip(d.get("zip", "")),
            "care_offerings": [clean(x) for x in (d.get("care_offerings") or c["care_offerings"])],
            "url": c["url"],
        }
        if d.get("phone"):
            rec["phone"] = clean(d["phone"])
        if d.get("administrator"):
            rec["administrator"] = clean(d["administrator"])
        out.append(rec)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Scrape Bellhaven community locations")
    ap.add_argument("--base-url", default=site_base(), help="site root (default BH_BASE_URL)")
    ap.add_argument("--out", default="data/locations.json")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    locs = scrape_locations(a.base_url)
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    with open(a.out, "w") as f:
        json.dump(locs, f, indent=2)
    print(f"wrote {len(locs)} locations to {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
