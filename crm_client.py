"""Thin client for the Bellhaven CRM API (token from env BH_TOKEN).

base_url / BH_BASE_URL is the SITE ROOT (e.g. https://host); the client appends /api/v1."""
import os
import time

import requests

DEFAULT_BASE_URL = "https://analyst-assessment-production.up.railway.app"
API_PREFIX = "/api/v1"


def site_base(base_url=None):
    return (base_url or os.environ.get("BH_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")


class CRMError(Exception):
    def __init__(self, msg, status=None, body=None):
        super().__init__(msg)
        self.status = status
        self.body = body


class CRMClient:
    def __init__(self, base_url=None, token=None, timeout=20, max_retries=4,
                 page_size=100, session=None):
        root = site_base(base_url)
        self.base_url = root if root.endswith(API_PREFIX) else root + API_PREFIX
        self.token = token or os.environ.get("BH_TOKEN")
        if not self.token:
            raise CRMError("No API token: set BH_TOKEN")
        self.timeout = timeout
        self.max_retries = max_retries
        self.page_size = page_size
        self.s = session or requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {self.token}",
                               "Accept": "application/json"})

    def _req(self, method, path, params=None, json_body=None):
        url = f"{self.base_url}{path}"
        last = None
        for attempt in range(self.max_retries + 1):
            try:
                r = self.s.request(method, url, params=params, json=json_body,
                                   timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout) as e:
                last = CRMError(f"{method} {path}: network error {e}")
            else:
                if r.status_code == 429 or r.status_code >= 500:
                    last = CRMError(f"{method} {path}: HTTP {r.status_code}",
                                    r.status_code, r.text[:500])
                    ra = r.headers.get("Retry-After")
                    if ra and ra.isdigit() and attempt < self.max_retries:
                        time.sleep(min(int(ra), 30))
                        continue
                elif r.status_code >= 400:
                    raise CRMError(f"{method} {path}: HTTP {r.status_code}: {r.text[:500]}",
                                   r.status_code, r.text[:2000])
                else:
                    return r.json() if r.content else None
            if attempt < self.max_retries:
                time.sleep(min(0.5 * 2 ** attempt, 8))
        raise last

    @staticmethod
    def _items(data):
        if isinstance(data, list):
            return data, None
        if isinstance(data, dict):
            for k in ("items", "data", "results", "accounts"):
                if isinstance(data.get(k), list):
                    return data[k], data
        raise CRMError(f"Unexpected list response shape: {str(data)[:200]}")

    def _paged(self, params):
        out, page, seen = [], 1, set()
        while True:
            p = dict(params, page=page, page_size=self.page_size)
            items, meta = self._items(self._req("GET", "/accounts", params=p))
            new = [a for a in items if a.get("id") not in seen]
            seen.update(a.get("id") for a in items)
            out.extend(new)
            total = (meta or {}).get("total")
            # A short page is NOT the end (server may cap page_size); stop on an empty page,
            # a page with nothing new (loop guard), or reaching the reported total.
            if not items or not new or (total is not None and len(out) >= total):
                return out
            page += 1

    def list_accounts(self, **filters):
        """All accounts; optional filters city/state/zip/street/parent_id."""
        return self._paged({k: v for k, v in filters.items() if v is not None})

    def get_account(self, account_id):
        return self._req("GET", f"/accounts/{account_id}")

    def create_account(self, fields):
        return self._req("POST", "/accounts", json_body=fields)

    def update_account(self, account_id, fields):
        return self._req("PATCH", f"/accounts/{account_id}", json_body=fields)
