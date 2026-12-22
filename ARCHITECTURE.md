# Tomato Live Architecture

## Overview

Tomato Live is a FastAPI backend using PostgreSQL as the authority for orders and state
transitions. HTTP routers perform validation and authentication; services contain
normalised serialization and state-machine rules; SQLAlchemy sessions execute database work.
The app keeps a 5-connection pool with up to 10 overflow connections for bursts of concurrent
API polling and dispatch-worker activity.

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

Rider pings write coordinates and last-seen time to Redis first, then synchronously publish a
location event to the in-process broker; the ping path never queries PostgreSQL. Order status
events publish only after their transaction commits, and successful offer acceptance publishes
an assignment event after commit. The broker keeps a bounded queue of 100 events per subscriber.
When a queue is full it replaces the oldest location event; transition events are retained, even
when that requires a pending critical-event backlog.

`GET /api/orders/:id/track` authenticates the customer, restaurant, assigned rider, or admin.
It accepts the Bearer header or a `token` query parameter for browser `EventSource` clients.
The stream starts with a snapshot, follows the order topic and assigned rider topic, and removes
subscriptions on disconnect. ETA uses a 20 km/h configurable average speed and the haversine
distance; READY includes the rider-to-restaurant and restaurant-to-delivery legs, while
PICKED_UP uses the rider-to-delivery leg. Keepalive comments default to a 15-second interval.

The broker is process-local and supports one deployable instance. Running multiple API instances
requires a shared pub/sub service such as Redis pub/sub so subscribers connected to every instance
receive status and location changes.

## Grounded customer support

`POST /api/support/ask` accepts an order UUID and a natural-language `question` from the order's
customer (or an admin). The support service invokes `get_order_status` and, when a rider is
assigned, `get_rider_location`; the answer and structured status/location fields come directly
from those tool results. If the order has no promised delivery time, the answer says lateness
cannot be confirmed rather than inventing a deadline or status.

The brief does not specify an AI provider, model, or canonical tool names. This implementation
uses deterministic tool-backed answers and names the tools `get_order_status` and
`get_rider_location`; it makes no external model request.

Ops can request a delay classification through the same endpoint with a question such as
`"Classify the delay reason for ops"`; only admins may use this intent. The
`classify_delay_reason` tool labels the current observed stage (for example, waiting for rider
assignment or no fresh rider location) and returns the supporting order/location facts. Because
the data model has no promised-delivery timestamp, `late_confirmed` remains false; the result is
a stage to investigate, not a claim that an SLA was missed.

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

- A capacity refusal left an existing dispatch job scheduled at the offer's old expiry. The six-offer
  capacity race test exposed it; the recovery transaction now moves the active job's `run_at` to
  database `now()`.
- A cancellation racing with offer acceptance could read a stale `rider_id` and fail to release rider
  capacity. The 20-iteration accept/cancel race test exposed it; the status route now refreshes the
  compare-and-set result before releasing capacity and preserves the prior status for the audit event.
