"""Thin client for the Bellhaven CRM API (token from env BH_TOKEN).

base_url / BH_BASE_URL is the SITE ROOT (e.g. https://host); the client appends /api/v1."""
from __future__ import annotations

import logging
import os
import time
from typing import Any

import requests

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://analyst-assessment-production.up.railway.app"
API_PREFIX = "/api/v1"
RETRY_METHODS = ("GET", "PATCH")


API_NOTES_HINT = ("endpoint not found; the live API may use different paths/field names - "
                  "see docs/API_NOTES.md and run `python pipeline.py --check`")


def site_base(base_url: str | None = None) -> str:
    """Site root from the argument, BH_BASE_URL, or the default (no trailing slash)."""
    return (base_url or os.environ.get("BH_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")


class CRMError(Exception):
    """CRM API failure; `status` is the HTTP status (None for network errors)."""

    def __init__(self, msg: str, status: int | None = None, body: str | None = None) -> None:
        super().__init__(msg)
        self.status = status
        self.body = body


class CRMClient:
    """Bearer-token JSON client with retry on 429/5xx/network errors and robust paging."""

    def __init__(self, base_url: str | None = None, token: str | None = None, timeout: float = 20,
                 max_retries: int = 4, page_size: int = 100,
                 session: requests.Session | None = None) -> None:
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

    def _req(self, method: str, path: str, params: dict | None = None,
             json_body: Any = None) -> Any:
        """One API call with retries; raises CRMError with an actionable message."""
        url = f"{self.base_url}{path}"
        last = None
        # Only idempotent methods are retried: a POST whose response was lost may already
        # have created the account, so retrying could create a duplicate.
        retries = self.max_retries if method.upper() in RETRY_METHODS else 0
        for attempt in range(retries + 1):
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
                    if ra and ra.isdigit() and attempt < retries:
                        time.sleep(min(int(ra), 30))
                        continue
                elif r.status_code in (401, 403):
                    raise CRMError(f"{method} {path}: HTTP {r.status_code} (unauthorized) - check BH_TOKEN "
                                   f"is set and valid: {r.text[:300]}", r.status_code, r.text[:2000])
                elif r.status_code == 404 and method == "GET" and path in ("/accounts", "/me"):
                    raise CRMError(f"{method} {url}: HTTP 404 - {API_NOTES_HINT}", 404, r.text[:2000])
                elif r.status_code >= 400:
                    raise CRMError(f"{method} {path}: HTTP {r.status_code}: {r.text[:500]}",
                                   r.status_code, r.text[:2000])
                else:
                    return r.json() if r.content else None
            log.warning("crm request failed, retrying", extra={"attempt": attempt, "error": str(last)})
            if attempt < retries:
                time.sleep(min(0.5 * 2 ** attempt, 8))
        if retries == 0 and method.upper() not in RETRY_METHODS:
            raise CRMError(f"{last} - {method} is not retried (it may have succeeded server-side); "
                           "verify in the CRM before re-applying", last.status, last.body)
        raise last

    @staticmethod
    def _items(data: Any) -> tuple[list[dict], dict | None]:
        """Extract the item list (and envelope dict, if any) from a list response."""
        if isinstance(data, list):
            return data, None
        if isinstance(data, dict):
            for k in ("items", "data", "results", "accounts"):
                if isinstance(data.get(k), list):
                    return data[k], data
        raise CRMError("Unexpected list response shape (expected a list or a dict with "
                       f"items/data/results/accounts); first 300 chars: {str(data)[:300]}. "
                       "See docs/API_NOTES.md.")

    def _paged(self, params: dict) -> list[dict]:
        """Fetch every page of /accounts, de-duplicating by id."""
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
            if total is not None and len(out) >= total:
                return out
            if not items or not new:
                if total is not None and len(out) < total:
                    raise CRMError(f"Paging stopped at {len(out)} accounts but the API reports total={total} "
                                   "(server may ignore page/page_size; see docs/API_NOTES.md)")
                return out
            log.debug("fetched accounts page", extra={"page": page, "count": len(items)})
            page += 1

    def list_accounts(self, **filters: Any) -> list[dict]:
        """All accounts; optional filters city/state/zip/street/parent_id."""
        return self._paged({k: v for k, v in filters.items() if v is not None})

    def get_account(self, account_id: str) -> dict:
        """GET one account."""
        return self._req("GET", f"/accounts/{account_id}")

    def create_account(self, fields: dict) -> dict:
        """POST a new account; returns the created record (with id)."""
        return self._req("POST", "/accounts", json_body=fields)

    def update_account(self, account_id: str, fields: dict) -> dict | None:
        """PATCH an account's fields."""
        return self._req("PATCH", f"/accounts/{account_id}", json_body=fields)
