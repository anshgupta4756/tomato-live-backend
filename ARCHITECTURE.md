# Tomato Live Architecture

## Overview

Tomato Live is a FastAPI backend using PostgreSQL as the authority for orders and state
transitions. HTTP routers perform validation and authentication; services contain
normalised serialization and state-machine rules; SQLAlchemy sessions execute database work.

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
