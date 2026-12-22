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

## Next

- No remaining Phase 4 scope from this prompt.

## Decisions

- Development uses an explicit dev JWT secret; production requires `JWT_SECRET` to be configured.
- Production also requires `PAYMENT_WEBHOOK_SECRET`; the development example uses the organiser-provided test secret.
- Compose publishes Redis on host port 6380 because port 6379 was already occupied in the development environment.
- Dispatch uses PostgreSQL as the durable queue; Redis remains disposable location state.
- Dispatch audit fixed capacity-refusal job rescheduling and stale assignment reads during cancel races.
- Dispatch worker avoids repeated pending-offer reads on the normal path, balances exact-distance ties per order, and lets unique inserts arbitrate concurrent pending offers.
- Tracking uses a single-instance in-memory broker; location events may be coalesced, but state transitions are retained.
- ETA uses haversine distance with a configurable 20 km/h average speed.
- Support uses deterministic tool results because no provider, model, or canonical tool names are specified.
- Delay classification reports an observed stage and evidence, not SLA lateness, because no promised delivery time is stored.
