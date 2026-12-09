# Cin7 Omni Mirror

Keeps a local copy of **Cin7 Omni** products, prices and stock in Postgres and serves it
through a read-only REST API protected by API keys. Clients query this API, never Cin7
directly, so they get fast responses and can't use up the Cin7 rate limit.

```
Cin7 Omni API ──(worker: full every 6h, quick every 30m)──► Postgres ◄── Read API (X-API-Key) ◄── clients
```

## Quick start

```bash
cp .env.example .env          # fill in CIN7_USERNAME and CIN7_API_KEY
docker compose up -d --build  # db + migrate + api + worker
docker compose run --rm api python -m app.cli create-user you@example.com   # first admin, prompts for a password
```

Then sign in at http://localhost:8000/admin to create API keys, add users and read the access log.

```bash
curl -H "X-API-Key: c7k_..." localhost:8000/v1/skus/ABC-123
```

Interactive API docs: http://localhost:8000/docs

Cin7 Omni API credentials: *Settings → Integrations & API → API Connection* in Cin7 Omni.
Give the connection read access to Products and Stock.

## How syncing works

| Job | When | What it pulls | Clean-up |
|---|---|---|---|
| **Full** | `FULL_SYNC_CRON_HOURS` (default 00/06/12/18) and on first start | All products/options/prices and all stock | Products/options not seen → `active=false`; stock rows not seen → deleted |
| **Quick** | Every `QUICK_SYNC_INTERVAL_MINUTES` (default 30) | `Products` and `Stock` with `modifiedDate > last cursor - overlap` | Options dropped from a re-received product → inactive |

- A Postgres advisory lock lets only one sync run at a time across all processes.
- Every run is recorded in `sync_runs` (status, counts, API calls, errors). Cursors only move forward after a run succeeds, so a failed quick sync is retried on the next run.
- **Safety guard:** if a full sync sees less than `DEACTIVATE_SAFETY_RATIO` (50%) of the currently active products or stock rows, for example because Cin7 returned an empty response, nothing is deactivated or deleted. A note is written on the run instead.
- **Rate limits:** the client keeps to 3 calls/sec and 60 calls/min, retries 429 and 5xx responses with backoff, and counts calls per UTC day in `cin7_daily_usage`. Runs stop when `CIN7_DAILY_CALL_BUDGET` (default 4500 of Omni's 5000/day) is reached.

**Call budget example:** 10,000 SKUs × 3 branches is about 40 product pages plus 120 stock pages, so roughly 160 calls per full sync and about 640 per day for four full syncs. Quick syncs usually take 2–4 calls each.
If `STOCK_INCREMENTAL=false`, every quick sync re-pulls all stock, which multiplies stock calls. Check the budget before turning it off.

Run a sync by hand:

```bash
docker compose run --rm worker python -m app.cli sync full
docker compose run --rm worker python -m app.cli sync quick
```

## Read API

All `/v1` endpoints require the `X-API-Key` header.

| Endpoint | Purpose |
|---|---|
| `GET /v1/products?page=&limit=&sku=A,B&style_code=&q=&updated_since=&include_inactive=` | Products with options, prices and per-branch stock |
| `GET /v1/products/{id}` | One product |
| `GET /v1/skus/{sku}` | One SKU: prices, stock by branch, totals, parent product |
| `GET /v1/stock?sku=A,B&branch_id=&updated_since=&page=&limit=` | Flat stock rows (good for bulk sync to a website) |
| `GET /v1/prices?sku=A,B&column=retailNZD` | Prices per SKU |
| `GET /v1/branches` | Stock locations |
| `GET /v1/sync/status` | `data_as_of`, `stale` flag, last runs, Cin7 calls used today |
| `GET /health` | Liveness (no key) |

Prices are returned as a map of Cin7 price columns, e.g. `{"retailNZD": 19.99, "wholesaleNZD": 12.5}`.
Columns whose names start with a prefix in `HIDDEN_PRICE_PREFIXES` (default `cost`) are only shown to keys with the `read:cost` scope.

## Admin console, API keys and access log

The admin console is at `/admin`. Users sign in with email and password; sessions are an HttpOnly cookie
(`SESSION_HOURS`, default 12). Set `COOKIE_SECURE=true` once the API is behind HTTPS.

| Role | Can |
|---|---|
| `admin` | Create, edit and revoke API keys; add users, change roles, reset passwords, disable users |
| `viewer` | See API keys (never the secret), usage and the access log |

Create the first admin from the command line, then add more users in the console:

```bash
docker compose run --rm api python -m app.cli create-user you@example.com            # role admin, prompts for password
docker compose run --rm api python -m app.cli set-password you@example.com           # reset a forgotten password
docker compose run --rm api python -m app.cli list-users
```

Passwords are hashed with scrypt. After 5 failed sign-ins for an email from one IP, sign-in is blocked for 15 minutes.

### API key grants

Each key is shown once when created; only a SHA-256 hash is stored.

| Grant | Effect | Default |
|---|---|---|
| Scopes | `read`, plus `read:cost` to see cost price columns | `read` |
| Requests / minute | 429 with `Retry-After: 60` above it (in-memory, per API process) | `API_RATE_LIMIT_PER_MINUTE` |
| Requests / day | 429 until 00:00 UTC above it. Responses carry `X-Quota-Limit` and `X-Quota-Remaining` | unlimited |
| Allowed websites | Origins such as `https://shop.example.com` that may call the API **from a browser** (CORS). Requests from other sites get 403 | none: browser use blocked |
| Allowed IPs | IPs or CIDR ranges the key works from; other IPs get 403 | any |
| Expires | After this the key gets 401 | never |

**Keys used on external websites:** a key in browser JavaScript is visible to anyone who opens the page,
and the `Origin` check only stops other *websites* from using it, not scripts that fake the header.
Give these keys `read` only and a daily quota. For anything sensitive, call the API from the site's server
with an IP-restricted key instead.

Keys can still be managed from the command line:

```bash
docker compose run --rm api python -m app.cli create-key "Partner X" --daily-quota 5000 --ips 203.0.113.10
docker compose run --rm api python -m app.cli create-key "Storefront" --origins https://shop.example.com --rate-limit 60
docker compose run --rm api python -m app.cli list-keys
docker compose run --rm api python -m app.cli revoke-key 3
```

### Access log

Every request to `/v1`, `/admin/api` and `/auth` is recorded in `api_access_log`: time, key or user, method,
path, query, status, duration, IP, `Origin`, user agent and the reason for any denial (bad key, IP, website,
quota). Rows older than `ACCESS_LOG_RETENTION_DAYS` (default 90) are deleted by the worker each day at 03:30.

Read it in the console (*Access log* tab), or through the API with a session:

| Endpoint | Purpose |
|---|---|
| `GET /admin/api/access-logs?client_id=&user_id=&kind=api\|console&status=4xx&path=&ip=&since=&until=&page=&limit=` | Requests, newest first |
| `GET /admin/api/access-logs/usage?since=&until=` | Requests, 4xx and 5xx counts and average latency per key (default: last 24 h) |
| `GET /admin/api/keys`, `POST /admin/api/keys`, `PATCH /admin/api/keys/{id}`, `POST /admin/api/keys/{id}/revoke` | Manage keys |
| `GET/POST /admin/api/users`, `PATCH /admin/api/users/{id}` | Manage users |
| `POST /auth/login`, `POST /auth/logout`, `GET /auth/me`, `POST /auth/password` | Session |

Scripts can send the session token as `Authorization: Bearer <token>` instead of the cookie.

## Tests

```bash
docker compose --profile test run --rm --build tests
```

The tests use a separate `cin7_test` database. They cover the rate limiter, Cin7 client retries and paging, full/quick/clean-up/guard/lock sync behaviour, API auth, scopes, filters and rate limiting, and the admin console: sign-in, roles, key grants (websites/CORS, IPs, quotas, expiry) and the access log.

## Things to check against your Cin7 account

The field mapping follows the Cin7 Omni v1 API (`/v1/Products` with `productOptions[].priceColumns`, and `/v1/Stock`).
On the first real full sync, confirm that:

1. Price column names (`retailNZD` etc.) match your price tiers. Check `GET /v1/prices`.
2. Stock rows change their `modifiedDate` when quantities move. If quick syncs miss stock changes, set `STOCK_INCREMENTAL=false`.
3. The original Cin7 payloads are kept in `products.raw` and `product_options.raw`, so extra fields can be mapped later without another sync.

## Production notes

- Put the API behind HTTPS (reverse proxy or a load balancer).
- The schema is created with `create_all` by the `migrate` service, plus a short list of `ADD COLUMN IF NOT EXISTS` upgrades in `app/db.py`. Move to Alembic before larger schema changes on a live database.
- Alert on `GET /v1/sync/status` → `stale: true`, or on `sync_runs.status = 'failed'`.
