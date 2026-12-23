# Tomato Live Architecture

## Overview

Tomato Live is a FastAPI backend using PostgreSQL as the authority for orders and state
transitions. HTTP routers perform validation and authentication; services contain
normalised serialization and state-machine rules; SQLAlchemy sessions execute database work.
The app keeps a configurable PostgreSQL pool (`DB_POOL_SIZE=10`, `DB_MAX_OVERFLOW=5`, `pool_pre_ping=True`) and a Redis `BlockingConnectionPool` (`REDIS_MAX_CONNECTIONS=30`, 5-second timeout) to stay within free-tier connection limits.

## Module map

- `app/routers`: HTTP endpoints and request routing
- `app/services`: pure business rules and order serialization
- `app/models`: SQLAlchemy data model
- `app/core`: configuration, JWT security, dependencies, and errors
- `app/db`: async engine and declarative base
- `alembic`: PostgreSQL migrations

## Data model

```mermaid
erDiagram
    USERS ||--o{ RIDER_PROFILES : has
    USERS ||--o{ ORDERS : customer
    USERS ||--o{ ORDERS : restaurant
    USERS o|--o{ ORDERS : assigned_rider
    ORDERS ||--o{ ORDER_EVENTS : audit

    USERS {
        uuid id PK
        string role
        string email
        string password_hash
        float lat
        float lng
    }
    RIDER_PROFILES {
        uuid user_id PK
        int capacity
        int current_load
    }
    ORDERS {
        uuid id PK
        uuid customer_id FK
        uuid restaurant_id FK
        uuid rider_id FK
        string status
        string payment_status
        timestamptz paid_at
        jsonb items
        numeric total
        text idempotency_key
        text request_hash
    }
    WEBHOOK_EVENTS {
        text id PK
        text type
        uuid order_id
        timestamptz received_at
    }
    ORDER_EVENTS {
        bigint id PK
        uuid order_id FK
        string from_status
        string to_status
        uuid actor_id
        string actor_role
    }
```

## Order state machine

```mermaid
stateDiagram-v2
    [*] --> PLACED
    PLACED --> ACCEPTED
    PLACED --> CANCELLED
    ACCEPTED --> READY
    ACCEPTED --> CANCELLED
    READY --> PICKED_UP
    READY --> CANCELLED
    PICKED_UP --> DELIVERED
    DELIVERED --> [*]
    CANCELLED --> [*]
```

## Idempotency design

Order creation normalises the request, computes a SHA-256 canonical JSON hash, and inserts
with `ON CONFLICT (customer_id, idempotency_key) DO NOTHING`. A winner creates the initial
audit event in the same transaction. A loser compares the stored hash and either replays the
order or returns `IDEMPOTENCY_KEY_REUSED`.

## Payment webhook flow

```mermaid
sequenceDiagram
    participant Provider as Payment provider
    participant API as FastAPI webhook
    participant DB as PostgreSQL
    Provider->>API: POST raw bytes + X-Signature
    API->>API: Verify HMAC over timestamp and exact raw body
    API->>API: Reject stale timestamp, then parse JSON
    alt Unsupported event type
        API-->>Provider: 200 ignored
    else payment.succeeded
        API->>DB: BEGIN; INSERT webhook_events ON CONFLICT DO NOTHING
        alt Event id already recorded
            API->>DB: ROLLBACK
            API-->>Provider: 200 duplicate
        else New event
            API->>DB: Read order and compare amount
            alt Order missing or amount mismatch
                API->>DB: ROLLBACK
                API-->>Provider: 404 or 422 error
            else Valid order and amount
                API->>DB: Conditional PENDING/PLACED to PAID UPDATE
                API->>DB: COMMIT
                API-->>Provider: 200 processed or ignored
            end
        end
    end
```

`webhook_events.id` is the provider event id and its primary key arbitrates retries and
parallel deliveries. The insert and conditional order update share one transaction: unknown
orders and amount mismatches roll back the event insert, so a later valid retry is possible.

## Rider location storage and offline detection

Redis stores location state in two keys:

- `riders:geo`: GEO set; each member is a rider UUID and its coordinate.
- `riders:lastseen`: sorted set; each member is a rider UUID and its last ping's Unix time.

Location writes execute `GEOADD` and `ZADD` in one pipelined transaction round trip and do not
write to PostgreSQL. Nearest-rider reads use `GEOSEARCH ... BYRADIUS ... ASC COUNT`, then
`ZMSCORE` to discard any result whose last-seen time is older than the configured offline
window. The periodic sweeper independently scans stale scores and atomically rechecks them
before removing stale riders from both keys, so a concurrent fresh ping is not deleted. The
read-path filter means offline riders are excluded even before a sweep runs.

### How location writes scale

**Assumption (back-of-envelope):** 5,000 active riders pinging every 5 seconds is about
1,000 writes per second. Each ping is one pipelined Redis round trip containing two
O(log N) commands (`GEOADD` and `ZADD`) and zero PostgreSQL writes. A single Redis instance
handles tens of thousands of operations per second, so this write rate fits comfortably in
that rough capacity estimate.

The trade-off is that Redis location data is disposable and can be lost on restart. Riders
already resend their position every 5 seconds, so the keys rebuild as the next pings arrive.

## Live tracking and ETA

```mermaid
sequenceDiagram
    participant Customer
    participant SSE as GET /api/orders/:id/track
    participant Broker as In-memory Broker
    participant Redis as Redis GEO/LastSeen
    participant API as Orders & Riders API

    Customer->>SSE: Connect (Bearer or ?token=)
    SSE->>Redis: Read latest rider location
    SSE-->>Customer: event: snapshot (+ ETA)
    API->>Broker: Post-commit assigned / status event
    Broker-->>SSE: Deliver order event
    SSE-->>Customer: event: assigned / status
    API->>Redis: Rider ping (GEOADD + ZADD)
    API->>Broker: Publish location event
    Broker-->>SSE: Deliver rider location
    SSE-->>Customer: event: location (+ ETA)
    API->>Broker: Post-commit DELIVERED / CANCELLED
    Broker-->>SSE: Deliver terminal status
    SSE-->>Customer: event: status, then event: end
```

Rider pings write coordinates and last-seen time to Redis first, then synchronously publish a
location event to the in-process broker; the ping path never queries PostgreSQL. Order status
events publish only after their transaction commits, and successful offer acceptance publishes
an assignment event after commit.

**Broker and trade-off:** The broker keeps a bounded queue of 100 events per subscriber. When a
queue is full it replaces the oldest location event; transition events (`assigned`, `status`) are
retained in a critical backlog. Because the broker is process-local, it supports one deployable
instance; scaling to multiple API instances would require a shared pub/sub service such as Redis
pub/sub.

**ETA formula:** ETA uses the haversine great-circle distance and a configurable average speed
(`AVG_SPEED_KMPH`, default `20` km/h):
- `READY`: `distance_m = haversine(rider, restaurant) + haversine(restaurant, delivery)`
- `PICKED_UP`: `distance_m = haversine(rider, delivery)`
- `eta_seconds = ceil(distance_m / 1000 / speed_kmph * 3600)`

`GET /api/orders/:id/track` authenticates the customer, restaurant, assigned rider, or admin via
the `Authorization: Bearer` header or `?token=` query parameter, and emits `: keepalive` comments
every `TRACK_HEARTBEAT_SECONDS` (default 15s).

## Grounded customer support and delay classifier

`POST /api/support/ask` classifies the question into `WHERE_IS_ORDER`, `WHY_LATE`, `OTHER` (fixed
polite reply, never calls LLM), or admin-only `classify_delay`. Non-owned orders return 404
`ORDER_NOT_FOUND` (identical to missing orders) so order existence is never leaked.

- **Tools (`TOOL_NAMES`):** Five read-only, server-bound tools (`get_order_status`,
  `get_rider_location`, `classify_delay_reason`, `get_eta`, `get_order_timeline`). The model
  supplies no arguments; order ID and caller authorization are enforced inside the tool layer.
- **LLM client & grounding guard:** When `LLM_API_KEY` is set, `GroqLLMClient` calls the Groq
  OpenAI-compatible chat completions API (`temperature=0`, `max_tokens=1024`,
  `LLM_TIMEOUT_SECONDS=8`, max 4 tool rounds). A grounding guard verifies that any status words
  (`PLACED`, `ACCEPTED`, `READY`,
  `PICKED_UP`, `DELIVERED`, `CANCELLED`) and ETA minutes in the model's answer match the tool
  facts. Any mismatch, error, timeout, or missing key falls back to the deterministic answer
  (`source: "fallback"`).
- `LLM_MODEL` is required when `LLM_API_KEY` is configured; the code has no hardcoded model
  default. The example environment file uses the Groq model `openai/gpt-oss-120b`.
- **Delay classifier (`GET /api/admin/delays`):** Admin-only endpoint classifying orders across 9
  categories (`NOT_LATE`, `PAYMENT_PENDING`, `RESTAURANT_SLOW_TO_ACCEPT`, `RESTAURANT_PREP_SLOW`,
  `NO_RIDER_AVAILABLE`, `RIDER_SLOW_TO_ACCEPT`, `RIDER_SLOW_TO_PICKUP`, `DELIVERY_SLOWER_THAN_ETA`,
  `CANCELLED`) using `DELAY_SLA_SECONDS` (default 2700s) and per-stage config thresholds, returning
  `{"counts", "orders": [{"order_id", "reason", "evidence"}]}`.

## Rate limiting

A Redis fixed-window per-minute limiter (`ratelimit:<scope>:<id>:<minute>`) protects:
- `POST /api/support/ask` (`SUPPORT_RATE_LIMIT_PER_MIN=20` per user)
- `POST /api/auth/login` and `POST /api/auth/register` (`AUTH_RATE_LIMIT_PER_MIN=30` per IP)

Exceeding the limit returns `429 RATE_LIMITED` in the standard error format with a `Retry-After`
header. If Redis fails, the limiter logs a warning and fails open. Dispatch endpoints (`/api/orders`,
`/api/riders/...`) are deliberately excluded from rate limiting.

## Known limitations

- **Single-instance in-memory broker:** SSE tracking subscriptions live in process memory and do
  not fan out across multiple horizontal replicas.
- **Free tier sleeps when idle:** Render free web services spin down after inactivity; the first
  request after sleep incurs cold-start latency.
- **Redis data is disposable:** Rider locations and rate-limit counters live only in Redis and
  reset if Redis restarts (riders rebuild location state on their next 5s ping).
- **JWTs cannot be revoked before expiry:** Stateless bearer tokens remain valid until `exp`.
- **Configurable delay SLA:** `DELAY_SLA_SECONDS` is a global config threshold, not a per-order
  promised delivery timestamp stored on the order.

## Error format

Every HTTP error uses:

```json
{"error":{"code":"...","message":"...","details":null}}
```

## Trade-offs and decisions

- PostgreSQL is the database referee for idempotency and state transitions.
- Status transitions use `UPDATE ... WHERE id = ? AND status = ? RETURNING`.
- Times use timezone-aware UTC and money uses `NUMERIC(12,2)`.
- The test database uses PostgreSQL, never SQLite.

## Dispatch

```mermaid
sequenceDiagram
    participant Restaurant
    participant API
    participant DB as PostgreSQL
    participant Worker
    participant Rider

    Restaurant->>API: POST status READY
    API->>DB: Atomic order status UPDATE
    API->>DB: INSERT dispatch job ON CONFLICT DO NOTHING
    API->>DB: COMMIT
    API-->>Restaurant: READY
    Worker->>DB: Claim queued job with SKIP LOCKED
    Worker->>DB: Expire old offers and find an eligible rider
    Worker->>DB: INSERT PENDING offer
    Worker->>Rider: Rider polls or receives the offer
    Rider->>API: POST accept
    API->>DB: Claim offer
    API->>DB: Claim READY order
    API->>DB: Increment rider load
    API->>DB: COMMIT
```

The claim query considers due queued jobs and stale processing jobs, and orders candidates by
`attempts ASC, run_at ASC`. This gives new jobs priority over old no-rider retry backlog while
preserving `FOR UPDATE SKIP LOCKED` and stale-job recovery. A job with no candidate or no eligible
rider is retried after 2, 4, 8, 16, then at most 30 seconds, based on the job's attempt count.
The exhaustion check remains `attempts > DISPATCH_MAX_ATTEMPTS`, so the backoff changes
retry timing but does not change the configured attempt limit.

| Invariant | Enforcement |
|---|---|
| At most one pending offer per order | Partial unique index on `(order_id) WHERE status='PENDING'` |
| At most one accepted offer per order | Service invariant plus order compare-and-set |
| An assigned order has one matching accepted offer | Atomic accept transaction |
| Rider load matches READY/PICKED_UP assignments | Conditional increments/releases and invariant checks |
| Rider load never exceeds capacity | Conditional capacity update |

The dispatch lock order is **offers, then orders, then rider_profiles**. Status cancellation and delivery
do not touch offers. They update the order first and then release rider capacity.

### Walkthrough answers

1. **How is double assignment prevented?** A pending offer has a partial unique index, the order
   assignment is a compare-and-set on `rider_id IS NULL AND status='READY'`, rider load is a conditional
   update, and acceptance uses one transaction with offers first, then the order, then rider capacity.
2. **What happens after a rider accepts late?** The offer claim requires
   `status='PENDING' AND expires_at > now()`; an expired accept returns `OFFER_EXPIRED` without
   changing the order or rider, and the worker moves on to the next eligible rider.
3. **How do location writes scale?** Location writes remain Redis-only as described in
   "Rider location storage and offline detection"; PostgreSQL is used only for durable jobs and offers.

Postgres is the durable queue, while Redis location state is disposable. Polling is the fallback and
an in-process asyncio event wakes workers immediately. Workers disappear if a free-tier instance sleeps,
but claimed jobs remain in Postgres and resume after wake. Capacity uses pending offers as soft
accounting, then a hard conditional update at accept time.

### Bugs found by tests

- Retry backlog could starve new orders: old no-rider jobs with many attempts were selected by
  `run_at` before fresh jobs. The claim now orders by `attempts`, then `run_at`, so a new job is
  claimed before older retry backlog.
- A capacity refusal left an existing dispatch job scheduled at the offer's old expiry. The six-offer
  capacity race test exposed it; the recovery transaction now moves the active job's `run_at` to
  database `now()`.
- A cancellation racing with offer acceptance could read a stale `rider_id` and fail to release rider
  capacity. The 20-iteration accept/cancel race test exposed it; the status route now refreshes the
  compare-and-set result before releasing capacity and preserves the prior status for the audit event.
