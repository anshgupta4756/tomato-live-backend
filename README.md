# tomato-live-backend
Backend service for Tomato Live – real-time order dispatch and live tracking.

Live deployment: https://tomato-live-backend-nw0w.onrender.com

## Prerequisites

- Python 3.12 (3.11 acceptable)
- Docker Desktop with Compose

## Local setup (Windows PowerShell)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
docker compose up -d
Copy-Item .env.example .env
alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Run tests with a separate PostgreSQL database whose name contains `test`:

```powershell
$env:TEST_DATABASE_URL="postgresql+asyncpg://tomato:tomato@localhost:5433/tomato_phase2_test"
$env:TEST_REDIS_URL="redis://localhost:6380/15"
.\.venv\Scripts\python.exe -m pytest
ruff check .
```

The current suite contains 111 tests.

Dispatch smoke flow (SSE tracking + support):

```powershell
$env:PAYMENT_WEBHOOK_SECRET="whsec_aiopen_r2_test"
python scripts/smoke_flow.py http://localhost:8000
```

Load simulator:

```powershell
$env:PAYMENT_WEBHOOK_SECRET="whsec_aiopen_r2_test"
python scripts/simulate.py http://localhost:8000 --quick
```

Options: `--riders` (default `100`), `--orders` (default `300`), `--duration` (default `100`), `--quick` (`30` riders, `90` orders, `30` seconds). The script verifies zero double assignments, zero capacity violations, and `<= 1%` failed requests.

## Request field aliases

The API accepts these request field aliases:

- `POST /api/orders`: `restaurant_id` or `restaurantId`; `total`, `amount`, or `order_total`; items with `price` or `unit_price` and `quantity` or `qty`; delivery location in `delivery`, `delivery_location`, or `location`, with `lat`/`lng` or `latitude`/`longitude`.
- `POST /api/orders/:id/status`: `status`, `new_status`, or `state`.
- `POST /api/riders/:id/location`: `lat`/`lng` or `latitude`/`longitude`.

## Feature status

- Authentication and role-based access (`customer`, `restaurant`, `rider`, `admin`) using JWTs and a uniform `{"error": {"code", "message", "details"}}` error format.
- Order creation, reads, `Idempotency-Key` replay/conflict handling, and legal state transitions (`PLACED` -> `ACCEPTED` -> `READY` -> `PICKED_UP` -> `DELIVERED`, plus `CANCELLED`).
- Signed, replay-protected, idempotent payment webhook (`POST /api/payments/webhook`); orders can be accepted only after successful payment.
- Redis-backed rider location ingestion (`POST /api/riders/:id/location`), nearest-rider `GEOSEARCH`, and 60-second offline detection.
- PostgreSQL dispatch queue, atomic rider offers (`GET /api/riders/:id/offers`, `POST /api/riders/:id/offers/:offerId/accept`), capacity guards, and worker recovery.
- Live order tracking over SSE (`GET /api/orders/:id/track`) with haversine ETA updates.
- Grounded AI support (`POST /api/support/ask`) with optional Groq OpenAI-compatible integration, grounding guard, deterministic fallback, and admin delay classifier (`GET /api/admin/delays`).
- Redis fixed-window rate limiting on `/api/support/ask`, `/api/auth/login`, and `/api/auth/register` (deliberately excluded from dispatch endpoints).
- Async load simulator (`scripts/simulate.py`) and end-to-end smoke script (`scripts/smoke_flow.py`).

## Live tracking API (SSE)

Endpoint: `GET /api/orders/{order_id}/track`

Authentication: `Authorization: Bearer <JWT>` header, or `?token=<JWT>` query parameter (for browser `EventSource` clients). Accessible to the order's customer, restaurant, assigned rider, or admin.

Events emitted:
- `snapshot`: initial order state, rider location, and ETA when connecting:
  `{"order_id":"...","status":"READY","rider_id":"...","rider_location":{"lat":28.61,"lng":77.20,"updated_at":"..."},"eta_seconds":120}`
- `assigned`: emitted when a rider accepts an offer:
  `{"order_id":"...","status":"READY","rider_id":"...","updated_at":"..."}`
- `status`: emitted on order state transitions:
  `{"order_id":"...","status":"PICKED_UP","rider_id":"...","updated_at":"..."}`
- `location`: emitted on rider pings while subscribed, with updated ETA:
  `{"order_id":"...","rider_id":"...","lat":28.61,"lng":77.20,"eta_seconds":90,"distance_m":500.0,"updated_at":"..."}`
- `end`: emitted after terminal status (`DELIVERED` or `CANCELLED`) before closing the stream:
  `{"order_id":"..."}`
- `: keepalive` SSE comment every `TRACK_HEARTBEAT_SECONDS` (default `15`).

Example:

```bash
curl -N -H "Authorization: Bearer <TOKEN>" http://localhost:8000/api/orders/<ORDER_ID>/track
```

## AI support

- `POST /api/support/ask`: answers `WHERE_IS_ORDER`, `WHY_LATE`, and `OTHER` intents (plus admin-only `classify_delay` ops intent). Returns `answer`, `order_id`, `status`, `rider_location`, `eta_seconds`, `tools_used`, `source` (`"llm"` or `"fallback"`), and optional `delay_classification`.
- `GET /api/admin/delays`: admin-only endpoint returning `{"counts": {...}, "orders": [{"order_id", "reason", "evidence"}]}` across 9 delay categories (`NOT_LATE`, `PAYMENT_PENDING`, `RESTAURANT_SLOW_TO_ACCEPT`, `RESTAURANT_PREP_SLOW`, `NO_RIDER_AVAILABLE`, `RIDER_SLOW_TO_ACCEPT`, `RIDER_SLOW_TO_PICKUP`, `DELIVERY_SLOWER_THAN_ETA`, `CANCELLED`).
- Environment variables:
  - `LLM_API_KEY`: optional Groq API key. The provider is Groq's OpenAI-compatible chat-completions API. When unset, or on any LLM error/timeout/grounding-guard mismatch, the endpoint returns the deterministic fallback answer (`source: "fallback"`).
  - `LLM_MODEL`: required when `LLM_API_KEY` is set. It selects the Groq model and has no hardcoded default; the example `.env.example` uses `openai/gpt-oss-120b`.
  - `LLM_TIMEOUT_SECONDS` (default `8`)
  - `DELAY_SLA_SECONDS` (default `2700`), `DELAY_PAYMENT_SECONDS` (`300`), `DELAY_ACCEPT_SECONDS` (`300`), `DELAY_PREP_SECONDS` (`900`), `DELAY_PICKUP_SECONDS` (`600`)
- Note: The read-only tool names (`get_order_status`, `get_rider_location`, `classify_delay_reason`, `get_eta`, `get_order_timeline`) are defined in `TOOL_NAMES` in `app/services/support.py` and are our own choice.

## Test logins

Demo admin account for evaluators:

```bash
curl -X POST https://tomato-live-backend-nw0w.onrender.com/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"anshgupta4756@gmail.com","password":"<YOUR_ADMIN_PASSWORD>"}'
```

If `ADMIN_EMAIL` and `ADMIN_PASSWORD` are configured in the environment, the app seeds an admin user on startup. Log in via:

```bash
curl -X POST https://tomato-live-backend-nw0w.onrender.com/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"<TEST_ADMIN_EMAIL>","password":"<TEST_ADMIN_PASSWORD>"}'
```

Replace the two placeholders with test-only credentials. Do not put real passwords or
production credentials in this repository or in documentation.

When `ENABLE_EVAL_HOOKS=true`, you can mint test actors and 7-day JWTs via `/api/eval/actors`:

```bash
curl -X POST http://localhost:8000/api/eval/actors \
  -H "Content-Type: application/json" \
  -d '{"riders":1,"restaurants":1,"customers":1,"near":{"lat":28.6139,"lng":77.2090},"rider_capacity":2}'
```

## Deploy on Render

Deploy as a **Docker** web service using `Dockerfile` with health check path `/health`.

Required/supported environment variable names (set values in Render dashboard):
- `APP_ENV` (`prod`)
- `DATABASE_URL`
- `REDIS_URL`
- `JWT_SECRET`
- `PAYMENT_WEBHOOK_SECRET`
- `ENABLE_EVAL_HOOKS`
- `ADMIN_EMAIL`, `ADMIN_PASSWORD`
- `LLM_API_KEY`, `LLM_MODEL`, `LLM_TIMEOUT_SECONDS`
- `REDIS_MAX_CONNECTIONS` (default `30`), `DB_POOL_SIZE` (default `10`), `DB_MAX_OVERFLOW` (default `5`)
- `DISPATCH_RADIUS_M`, `OFFER_TTL_SECONDS`, `DISPATCH_RETRY_SECONDS`, `DISPATCH_WORKERS`, `DISPATCH_WORKER_ENABLED`, `DISPATCH_MAX_ATTEMPTS`, `JOB_LOCK_TIMEOUT_SECONDS`, `DISPATCH_POLL_SECONDS`
- `LOCATION_OFFLINE_SECONDS`, `SWEEP_INTERVAL_SECONDS`, `AVG_SPEED_KMPH`, `TRACK_HEARTBEAT_SECONDS`
- `DELAY_SLA_SECONDS`, `DELAY_PAYMENT_SECONDS`, `DELAY_ACCEPT_SECONDS`, `DELAY_PREP_SECONDS`, `DELAY_PICKUP_SECONDS`
- `SUPPORT_RATE_LIMIT_PER_MIN`, `AUTH_RATE_LIMIT_PER_MIN`

Free-tier notes:
- Render free web services have 512 MB RAM, 0.1 CPU, and sleep when idle; the first request after sleep may incur cold-start latency.
- Free Key Value allows 50 connections; `BlockingConnectionPool` caps connections at `REDIS_MAX_CONNECTIONS` (default 30) with a 5-second wait timeout so bursts queue instead of failing.
- Free Postgres has 256 MB storage; `DB_POOL_SIZE=10`, `DB_MAX_OVERFLOW=5`, and `pool_pre_ping=True` bound connections and recover cleanly after idle disconnects.

## Payment webhook manual test

Create a signed webhook and print a ready-to-run `curl` command. Set the secret from your local `.env` rather than embedding it in the script:

```powershell
python scripts/sign_webhook.py <order-id> <amount> $env:PAYMENT_WEBHOOK_SECRET
```

The script prints a command that posts to `http://localhost:8000/api/payments/webhook`.

## AI usage log

| Tool | Used for | How it was checked |
| Claude (chat) | Planning, design, phase prompts, report review, debugging help | Test runs, smoke and load tests on the live app |
| GitHub Copilot | Most code, tests and docs | Full test suite; missing race tests were caught and added |
| Antigravity | Pool limits, AI support layer, rate limiting, simulator, docs | Test suite and live smoke test, which caught a support response mismatch |
| Groq (in the app) | Writes support answers from tool results | Grounding guard with deterministic fallback |
