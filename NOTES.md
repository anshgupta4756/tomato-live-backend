# NOTES

## Built

- Phase 1: foundation, auth, evaluation actors, orders, idempotency, and order state machine.
- Phase 2A: signed, idempotent payment webhook and payment-gated restaurant acceptance.
- Phase 2B: Redis rider-location ingestion, online rider lookup, and offline cleanup.
- Phase 3: PostgreSQL dispatch queue, atomic offers and acceptances, and rider capacity claims.
- Phase 3B: Dispatch race, lifecycle, recovery, capacity, and load-invariant tests; 30-rider/100-order stress test.
- Pre-phase-4 fix: reduced dispatch worker database round trips, balanced exact-distance offers, and added a bounded app DB pool.
- Phase 4A: SSE live tracking, Redis rider-location snapshots, bounded event broker, and ETA.
- Phase 4B: grounded `/api/support/ask` responses backed by order-status and rider-location tools.
- Phase 4C: admin-only delay classification with evidence from current order and rider-location state.
- P1: Free-tier hardening with `BlockingConnectionPool` (`REDIS_MAX_CONNECTIONS=30`, 5s timeout) and configurable Postgres pool (`DB_POOL_SIZE=10`, `DB_MAX_OVERFLOW=5`, `pool_pre_ping=True`).
- P2: Groq `LLMClient` behind `LLM_API_KEY`, `TOOL_NAMES` constants (5 read-only server-bound tools), grounding guard, `OTHER` intent & privacy 404, 9-category SLA delay classifier, `GET /api/admin/delays`, and Redis fixed-window rate limiting on auth & support.
- P3: Async load simulator (`scripts/simulate.py`) verified with `--quick` (30 riders, 90 orders, 30s) against local Docker stack with zero violations.
- P4: Updated `README.md`, `ARCHITECTURE.md`, and extended `scripts/smoke_flow.py` with SSE tracking and `/api/support/ask` assertions.
- Test count: 111 collected tests.

## Next

- P5 final audit (OpenAPI contract check, M1-M7 mapping, secrets check, final Docker smoke & simulation run).

## Load test

- Free-tier live run: 100 riders and 300 orders.
- Assigned: 294/298.
- Median time from READY to first offer: 13.4 seconds.
- p95 time from READY to first offer: 22.3 seconds.
- Zero double assignments.
- 29 network errors.

## Bugs found

- Retry backlog: old no-rider jobs with many attempts could be selected before fresh orders.
  Dispatch claims now order candidates by attempt count, then `run_at`, and no-rider jobs back off
  for 2, 4, 8, 16, then at most 30 seconds.

## Decisions

- Development uses an explicit dev JWT secret; production requires `JWT_SECRET` to be configured.
- Production also requires `PAYMENT_WEBHOOK_SECRET`; the development example uses the organiser-provided test secret.
- Compose publishes Redis on host port 6380 because port 6379 was already occupied in the development environment.
- Dispatch uses PostgreSQL as the durable queue; Redis remains disposable location state.
- Dispatch audit fixed capacity-refusal job rescheduling and stale assignment reads during cancel races.
- Dispatch worker avoids repeated pending-offer reads on the normal path, balances exact-distance ties per order, and lets unique inserts arbitrate concurrent pending offers.
- Tracking uses a single-instance in-memory broker; location events may be coalesced, but state transitions are retained.
- ETA uses haversine distance with a configurable 20 km/h average speed.
- Support uses deterministic fallback answers when `LLM_API_KEY` is unset, on LLM errors/timeouts, or when the grounding guard detects a status/ETA mismatch.
- Added `GET /api/admin/delays` as the admin delay classification endpoint returning `{"counts", "orders"}`.
- Other-customer `/api/support/ask` requests return 404 `ORDER_NOT_FOUND` (same as missing order) so order existence is not leaked.
