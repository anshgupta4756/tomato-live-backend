# NOTES

## Built

- Checkpoint A foundation and test setup.
- Checkpoint B: users, JWT authentication, admin seeding, and eval actors.
- Checkpoint C: order creation, idempotency, and order reads.
- Checkpoint D: order state machine and architecture documentation.

## Next

- Checkpoint C: orders and idempotency.

## Decisions

- Development uses an explicit dev JWT secret; production requires `JWT_SECRET` to be configured.
