# Bellhaven CRM Sandbox API — notes

Source: `GET /openapi.json`-style spec at `https://analyst-assessment-production.up.railway.app/api/openapi.json`
(OpenAPI 3.1.0, "Bellhaven CRM Sandbox API" v0.1.0). Swagger UI at `/api/docs`.

Base URL: `https://analyst-assessment-production.up.railway.app`
API prefix: `/api/v1`

## Authentication
Unauthenticated `GET /api/v1/accounts` returns a 4xx client error, so auth is required.
The spec does NOT declare a security scheme. Clients should:
- read the token from env `BH_TOKEN` (never hard-code),
- send it as `Authorization: Bearer <token>` (settled by the brief),
- call `GET /api/v1/me` first to verify the key (returns 200 with caller info).
Verify a token with `python pipeline.py --check` (calls `/api/v1/me`).

## Endpoints (exact, from spec)

| Method | Path | Params | Success |
|---|---|---|---|
| GET | `/api/v1/me` | none | 200 |
| GET | `/api/v1/accounts` | query: `q`, `city`, `state`, `zip`, `street`, `parent_id` (strings, default ""), `page` (int, default 1), `page_size` (int, default 50) | 200 |
| POST | `/api/v1/accounts` | JSON body (schema not declared) | **201** |
| GET | `/api/v1/accounts/{account_id}` | path `account_id` (string) | 200 |
| PATCH | `/api/v1/accounts/{account_id}` | path `account_id`; JSON body with changed fields only | 200 |
| GET | `/api/v1/contacts` | query: `account_id`, `q`, `page`=1, `page_size`=50 | 200 |
| POST | `/api/v1/contacts` | JSON body | **201** |
| GET | `/api/v1/contacts/{contact_id}` | path | 200 |
| PATCH | `/api/v1/contacts/{contact_id}` | path + JSON body | 200 |

Note: there is NO DELETE endpoint. Updates are PATCH (partial), not PUT.
Account IDs are strings. `parent_id` filter implies accounts are hierarchical
(a corporate/parent account "Bellhaven Senior Living" with child community accounts).

## Errors
422 → `{"detail": [{"loc": [..], "msg": str, "type": str}]}` (FastAPI `HTTPValidationError`).
Treat 401/403 as auth failure; 429/5xx → retry with backoff.

## Response bodies / account fields — NOT declared in spec
200/201 schemas are empty in the spec and the list endpoint requires auth, so
field names could not be observed. Expected (FastAPI CRM convention, UNVERIFIED):
- list response: either a bare list or an envelope like
  `{"items"|"data"|"results": [...], "total", "page", "page_size"}` — clients must
  handle both: take the first of `items`/`data`/`results`/`accounts` that is a list;
  stop paging on an empty page or once `total` is reached (not on a short page).
- account: `id`, `name`, `street`/`address`, `city`, `state`, `zip`, `parent_id`,
  plus likely `phone`, `care_type`/`care_offerings`, `status`/`type`.
  Query param names (`street`, `city`, `state`, `zip`, `parent_id`) strongly suggest
  those exact field names on the account object.
- No enum values are declared anywhere in the spec.

Implemented: `python pipeline.py --check` prints one raw account and fails if required fields are missing;
the CRM write field for the address is set in `matcher.CRM_WRITE_FIELD`.

## Website care-offering values (observed on /communities, for mapping)
- `Assisted Living`
- `Memory Support`
- `Short-Term Rehabilitation & Nursing`

## Public website structure (scraper source)
- `/communities?page=N` — 16 cards/page, 3 pages, "34 communities listed" (home page says 35).
  Card: `<h3><a href="/communities/<slug>">Name</a></h3>`, "City, ST", one line per care offering.
  "Next →" link until the last page.
- `/communities/<slug>` — sections Address (street / "City, ST 12345"), Care Offerings (1+),
  Administrator, Phone. No JSON-LD.
- Corporate office (footer, not a community): 400 Bellhaven Way, Columbus, OH.
- Scraper output (`data/locations.json`): name, address, city, state, zip, care_offerings[], url,
  plus optional phone, administrator.
