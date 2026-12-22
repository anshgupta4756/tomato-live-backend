# tomato-live-backend
Backend service for Tomato Live – real-time order dispatch and live tracking.

## Prerequisites

- Python 3.12 (3.11 acceptable)
- Docker Desktop with Compose

## Local setup (Windows PowerShell)

```powershell
py -3.12 -m venv .venv
.\\.venv\\Scripts\\Activate.ps1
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
.\\.venv\\Scripts\\python.exe -m pytest
ruff check .
```

Dispatch smoke flow:

```powershell
$env:PAYMENT_WEBHOOK_SECRET="whsec_aiopen_r2_test"
python scripts/smoke_flow.py http://localhost:8000
```

Load simulator:

```powershell
$env:PAYMENT_WEBHOOK_SECRET="whsec_aiopen_r2_test"
python scripts/simulate.py http://localhost:8000 --quick
```

Options: `--riders` (default `100`), `--orders` (default `300`), `--duration` (default `100`), `--quick` (`30` riders, `90` orders, `30` seconds). The script verifies zero double assignments, zero capacity violations, and <= 1% failed requests.

## Feature status

- Authentication and role-based access for customers, restaurants, riders, and admins.
- Order creation, reads, idempotency, and legal state transitions.
- Signed, replay-protected, idempotent payment webhook; orders can be accepted only after successful payment.
- Rider location ingestion and online location lookup using Redis, with 60-second offline detection.
- PostgreSQL dispatch queue, atomic rider offers and acceptances, capacity guards, and worker recovery.

## Pool configuration

- `REDIS_MAX_CONNECTIONS` (default `30`): Redis `BlockingConnectionPool` size with a 5-second wait timeout.
- `DB_POOL_SIZE` (default `10`): SQLAlchemy async engine pool size (`pool_pre_ping=True`).
- `DB_MAX_OVERFLOW` (default `5`): SQLAlchemy async engine overflow connections.

## Test logins

No fixed test logins are provided.

## Payment webhook manual test

Create a signed webhook and print a ready-to-run `curl` command. Set the secret from your local
`.env` rather than embedding it in the script:

```powershell
python scripts/sign_webhook.py <order-id> <amount> $env:PAYMENT_WEBHOOK_SECRET
```

The script prints a command that posts to `http://localhost:8000/api/payments/webhook`.

## AI usage log (owner fills this in)

Placeholder.
