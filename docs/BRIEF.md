# Tomato Live: Round 2 brief (India AI Open, Software Engineer (Backend), Build level)
 
> Part 1 is the organisers' problem statement, copied verbatim. Do not edit it.
> Part 2 is the contest rules from the portal. Part 3 is OUR interpretation of what the brief leaves open. Part 3 is not from the organisers and may change when they answer our questions.
 
---
 
## Part 1: Problem statement (verbatim)
 
Tomato Live: order dispatch and live tracking backend
 
### Overview
Tomato does 50,000 orders a day in one city. When food is ready, the nearest free rider must be assigned within seconds. No order may go to two riders, no rider may take more than they can carry, and customers must see the rider move live with an ETA. Build the backend. A frontend is optional; the API is what we test.
 
### Architecture expected
Order API, an async dispatch worker driven by a queue (never inside the HTTP request), rider location ingestion (pings every 5 seconds), and a realtime gateway (WebSocket or SSE) for tracking. One deployable with clear modules is fine.
 
### Required contract
POST /api/orders (with an Idempotency-Key header), POST /api/orders/:id/status, POST /api/riders/:id/location, POST /api/riders/:id/offers/:offerId/accept, GET /api/orders/:id, and GET /api/orders/:id/track (SSE) or a WebSocket channel documented in the README. OpenAPI docs at /docs.
 
Test hooks our automated tests use (keep them exactly):
 
POST /api/eval/actors with {"riders": n, "restaurants": n, "customers": n, "near": {"lat", "lng"}, "rider_capacity": 2} returns {"riders": [{"id", "token", "capacity"}], "restaurants": [{"id", "token"}], "customers": [{"id", "token"}]}. Enable it with an env flag on your deployment.
GET /api/riders/:id/offers returns {"offers": [{"offer_id", "order_id"}]} for that rider.
Payment webhook at POST /api/payments/webhook, body {"id", "type": "payment.succeeded", "data": {"order_id", "amount"}}, header X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>. Set the webhook secret on your deployment to whsec_aiopen_r2_test so our tests can sign events.
Order JSON includes id, status and total.
Your GitHub repo must be public, created after the brief unlocks.
 
### Core requirements
Mandatory
 
M1 Auth and roles: customer, restaurant, rider, admin (JWT), input validation, one consistent error format.
 
M2 Order state machine: only legal transitions (PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED, with cancellation rules). Idempotent order creation.
 
M3 Rider locations: high-frequency pings stored efficiently (Redis GEO, PostGIS or similar). Riders silent for 60 seconds go offline.
 
M4 Dispatch: when an order is READY, offer it to the nearest available rider in a radius. Accept within 30 seconds or it moves to the next rider. Safe under parallel dispatch: never two riders for one order, never more than capacity for one rider.
 
M5 Live tracking: customers subscribe to their order and get rider location and status in real time, with an ETA that updates.
 
M6 Payments: a mock provider sends a signed webhook. Verify the signature, process it idempotently, and only accept the order after payment succeeds.
 
M7 AI support: POST /api/support/ask answers "where is my order?" and "why is it late?" from real order data through tool calls, never inventing a status. Also classify delay reasons for ops.
 
Good to have
 
G1 Integration tests for dispatch races.
 
G2 A simulator script that creates 200 orders and 100 moving riders.
 
Bonus
Batching 2 orders on one route to one rider. Surge-aware assignment. Rate limiting.
 
### Evaluation checklist
 
| Area | What we look for | Points |
|---|---|---|
| API design and auth | Roles, validation, errors, docs | 10 |
| State machine and idempotency | Illegal transitions rejected, no duplicate orders | 15 |
| Location store | Efficient writes, nearest-rider queries, offline detection | 10 |
| Dispatch under concurrency | Our simulator: 100 riders, 300 orders in 2 minutes, zero double assignment | 20 |
| Realtime tracking and ETA | Events arrive, ETA sensible | 15 |
| Payment webhook | Forged and replayed webhooks rejected | 10 |
| AI support | Grounded answers, no invented status | 10 |
| Engineering | Tests, deployment, docs | 10 |
| Bonus | Any bonus feature, working live | +30 |
 
Walkthrough will ask about: how you prevent double assignment, what happens when a rider accepts after the timeout, and how location writes scale.
 
### Before you submit (from the submission form)
- Repo is public, with commits across the 5 days
- No secrets in the repo or its history
- Live link works in an incognito window
- README.md: setup, .env.example, test logins, feature status, AI usage log
- ARCHITECTURE.md: diagram, data model, trade-offs
- Required endpoints and tool names kept exactly
 
---
 
## Part 2: Contest rules (from the portal, FAQ and email)
 
- Solo only. Any stack, any AI tool, but the owner must understand every line.
- Window: 21 Dec 12:00 AM to 27 Dec 11:59 PM IST. Late submissions are not accepted. Links lock on submit.
- Scoring: 100 core points plus up to 30 bonus, capped at 100. Final score is 50% project (automated tests on the LIVE link) and 50% AI walkthrough (20 minutes, starts after submit, begins from the 3-line summary). Ranked within the level.
- Each requirement scores on its own. Mandatory items count only if they work on the live link.
- The live link must work without the owner present and stay up until 31 Jan.
- Repo must be fresh (created after 21 Dec 12 AM), public, commits spread over the days.
 
---
 
## Part 3: Our interpretation of what the brief leaves open (NOT from the organisers)
 
The brief does not give request bodies for most endpoints, so we are deliberately LENIENT in what we accept and STRICT in what we return. Anything marked (ask) has been put to the organisers.
 
1. **IDs.** All actor and order ids are UUID strings. restaurant_id and rider_id are simply the id of the restaurant/rider user. A malformed id on a path returns 404, not 422.
2. **Auth.** `Authorization: Bearer <JWT>`. The JWT carries `sub` (user id), `role`, `exp`. Tokens returned by /api/eval/actors are valid for 7 days.
3. **Statuses.** PLACED, ACCEPTED, READY, PICKED_UP, DELIVERED, CANCELLED. Status values are accepted case-insensitively and always returned upper-case.
4. **POST /api/orders body (ask).** `restaurant_id` (required), `items` (list of `{name, price, quantity}`; also accept `unit_price` for price and `qty` for quantity), optional `total`, optional delivery location as `delivery` / `delivery_location` / `location` = `{lat, lng}` (also accept `latitude`/`longitude`). Total = provided `total` if present, otherwise the sum of price x quantity. If neither is possible, 422. If no delivery location is given, use the customer's stored location. Unknown extra fields are ignored.
5. **POST /api/orders/:id/status body (ask).** `{"status": "ACCEPTED"}`.
6. **POST /api/riders/:id/location body (ask).** `{"lat": .., "lng": ..}` (also accept `latitude`/`longitude`).
7. **Money.** `total` and `amount` are plain JSON numbers (not strings). Stored as NUMERIC(12,2). A webhook `amount` matches if it equals the order total numerically.
8. **Error format.** Every error, from every endpoint, has the same shape:
   `{"error": {"code": "ILLEGAL_TRANSITION", "message": "human readable", "details": null}}`
   For validation errors `details` is a list of `{"field": "...", "message": "..."}`.
9. **Idempotency.** `Idempotency-Key` header is optional but honoured. Keys are scoped per customer. Same key + same body returns the same order (status 201, plus header `Idempotent-Replayed: true`). Same key + different body returns 409 IDEMPOTENCY_KEY_REUSED. No key means every call creates a new order.
10. **Who may change status.** Restaurant (owner of the order): ACCEPTED, READY, and cancel. Rider (the assigned rider only): PICKED_UP, DELIVERED. Customer (owner): cancel while PLACED or ACCEPTED. Admin: any legal transition. Restaurant cancel allowed from PLACED, ACCEPTED, READY. Nobody may cancel once PICKED_UP. DELIVERED and CANCELLED are final. Repeating the current status is an illegal transition (409).
11. **Payment gate.** An order has `payment_status` (PENDING, PAID, FAILED). Moving PLACED to ACCEPTED requires PAID, otherwise 409 PAYMENT_REQUIRED.
12. **Eval hook.** /api/eval/actors needs no auth, exists only when env ENABLE_EVAL_HOOKS=true (otherwise 404), creates NEW actors on every call, places riders within about 1.5 km, restaurants within 1 km and customers within 3 km of `near`.
13. **Concurrency stance.** The database is the referee. Claims are single atomic statements (compare-and-set / conditional update / unique constraint), never check-then-act in Python.
14. **Order of checks for status changes.** 404 (no such order), then 403 (wrong role or not your order), then 409 (illegal transition / payment required).
 
### Open questions for the organisers (portal chat)
1. Exact request body of POST /api/orders (field names for restaurant, items, delivery location, total)?
2. Exact body of POST /api/orders/:id/status and POST /api/riders/:id/location?
3. What are the "tool names" that must be kept exactly (AI support)?
4. Can small utility code I wrote myself before the brief be reused if everything else is fresh?
5. When does the AI walkthrough start after submitting, and does the test run warm up a sleeping app first?
 
