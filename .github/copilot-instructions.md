# Project rules for Tomato Live (read before every task)

The full problem statement is in `docs/BRIEF.md`. If this file ever conflicts with the brief's "Required contract" or "Test hooks", the brief wins. Part 3 of the brief lists our interpretation of anything the brief leaves open; follow it.

## What this project is
A FastAPI backend for food-order dispatch and live tracking. It is graded by automated tests against the LIVE deployed URL, then by a 20-minute interview where the owner (a student) must explain the code. So: correctness under concurrency first, then clarity. Boring, readable code beats clever code.

## Stack (do not swap)
Python 3.12 (3.11 acceptable), FastAPI, SQLAlchemy 2.x async + asyncpg, Alembic migrations, PostgreSQL, Redis via redis-py asyncio (from phase 2), PyJWT, bcrypt (use the `bcrypt` package directly, not passlib), pydantic v2 + pydantic-settings, pytest + pytest-asyncio + httpx. One deployable app with clear modules, packaged with Docker. Free hosting: 512 MB RAM, may sleep, so keep memory small.

## Hard rules (never break these)
1. **Exact names.** Endpoint paths, header names, JSON field names and env var names from the brief are used exactly as written. Never rename, version or "improve" them.
2. **One error format everywhere:** `{"error": {"code": "...", "message": "...", "details": null}}`. This includes 404, 405, 422 validation errors and 500s. Never leak stack traces.
3. **The database is the referee.** Any "claim" (take an order, take a rider slot, accept an offer, change status, process a webhook once) must be ONE atomic statement: compare-and-set `UPDATE ... WHERE <expected state> RETURNING`, a conditional `UPDATE`, `INSERT ... ON CONFLICT`, or a unique constraint. Never "SELECT then decide in Python then UPDATE".
4. **Never do dispatch or other slow work inside an HTTP request.** Requests enqueue; the worker processes.
5. **No SQLite anywhere**, not even in tests. SQLite hides concurrency bugs. Tests use a separate real PostgreSQL database.
6. **No secrets in code or git.** Everything secret comes from environment variables. `.env` is git-ignored; `.env.example` has placeholders only. The one allowed fixed value is the webhook secret the organisers specified, and it must still come from the env var (default only in `.env.example`).
7. **Money** is NUMERIC(12,2) in the DB and a plain JSON number in responses. **Times** are timezone-aware UTC (TIMESTAMPTZ), serialised as ISO-8601.
8. **IDs** are UUID strings. Malformed ids on paths give 404.
9. **Be lenient in what you accept, strict in what you return** where the brief is silent (see brief Part 3).

## Scope rules
- Build only what the current phase prompt lists. No extra endpoints, no extra features, no frontends, no "nice to have" additions. Bonus features are not allowed until a prompt says so.
- Do not add a new dependency without listing it and the reason in your checkpoint report. Pin versions in requirements files.
- Never change a test just to make it pass. If a test is wrong, say why before changing it.
- If something is ambiguous, pick the simplest interpretation consistent with `docs/BRIEF.md` and list it under "Decisions" in your report. Do not silently guess.

## Code style (the owner must be able to explain every file)
- Layering: routers (HTTP only) call services (business rules) which use models/SQL. No generic repository layers, no abstract base classes, no metaprogramming, no clever decorators.
- Type hints everywhere. Small functions. Names that say what they do.
- Write a short comment explaining WHY above every piece of concurrency, security, idempotency or state-machine logic (what race it prevents, what attack it stops). Skip comments that only repeat the code.
- Run `ruff check .` and keep it clean.

## Testing rules
- Every module ships with tests in the same checkpoint. Include the unhappy paths and at least one concurrency test for anything that claims or updates shared state (use `asyncio.gather` with many parallel requests against the real test DB).
- The test suite must refuse to run if the database name does not contain `test`.
- Tests must not call external networks (LLM, payment, etc.). Mock at the boundary.

## Git and docs
- After each checkpoint passes its tests, run `git add -A` and `git commit -m "<conventional-commit message>". Never push, never force, never rewrite history, never commit `.env`.
- Never fabricate content for README sections you cannot know (test logins, AI usage log, feature status beyond what exists). The owner writes the AI usage log.
- Keep `NOTES.md` current: what is built, what is next, decisions made.
