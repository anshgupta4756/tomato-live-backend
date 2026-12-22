# NOTES

## Built

- Phase 1: foundation, auth, evaluation actors, orders, idempotency, and order state machine.
- Phase 2A: signed, idempotent payment webhook and payment-gated restaurant acceptance.
- Phase 2B: Redis rider-location ingestion, online rider lookup, and offline cleanup.
- Phase 3: PostgreSQL dispatch queue, atomic offers and acceptances, and rider capacity claims.
- Phase 3B: Dispatch race, lifecycle, recovery, capacity, and load-invariant tests; 30-rider/100-order stress test.
- Pre-phase-4 fix: reduced dispatch worker database round trips and retired queued jobs after acceptance.

## Next

- Dispatch, live order tracking, and AI support remain outside this phase.

## Decisions

- Development uses an explicit dev JWT secret; production requires `JWT_SECRET` to be configured.
- Production also requires `PAYMENT_WEBHOOK_SECRET`; the development example uses the organiser-provided test secret.
- Compose publishes Redis on host port 6380 because port 6379 was already occupied in the development environment.
- Dispatch uses PostgreSQL as the durable queue; Redis remains disposable location state.
- Dispatch audit fixed capacity-refusal job rescheduling and stale assignment reads during cancel races.
- Dispatch worker avoids repeated pending-offer reads on the normal path; insert conflicts handle concurrent pending offers.
