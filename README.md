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
$env:TEST_DATABASE_URL="postgresql+asyncpg://tomato:tomato@localhost:5433/tomato_test"
pytest
```

## Feature status

Placeholder.

## Test logins

Placeholder.

## Live tracking API (SSE)

Placeholder.

## AI usage log (owner fills this in)

Placeholder.
