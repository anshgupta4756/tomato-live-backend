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
        jsonb items
        numeric total
        text idempotency_key
        text request_hash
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
