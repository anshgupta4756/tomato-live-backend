import argparse
import asyncio
import hashlib
import hmac
import json
import math
import os
import random
import sys
import time
from collections import Counter, defaultdict
from typing import Any
from uuid import uuid4

import httpx


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(pct / 100 * len(ordered)) - 1))
    return ordered[index]


def sign_webhook(secret: str, raw_body: bytes) -> str:
    timestamp = str(int(time.time()))
    signed_payload = f"{timestamp}.{raw_body.decode()}".encode()
    signature = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={signature}"


class SimStats:
    def __init__(self) -> None:
        self.total_requests = 0
        self.non_2xx: Counter[int] = Counter()
        self.network_errors = 0
        self.created_orders: list[tuple[str, str]] = []
        self.ready_at: dict[str, float] = {}
        self.first_offer_at: dict[str, float] = {}
        self.accepted_at: dict[str, float] = {}
        self.delivered_orders: set[str] = set()
        self.order_riders: dict[str, set[str]] = defaultdict(set)
        self.rider_load: Counter[str] = Counter()
        self.rider_max_load: Counter[str] = Counter()
        self.capacity_violations: list[str] = []
        self.double_assignments: list[str] = []


async def tracked_request(
    client: httpx.AsyncClient,
    stats: SimStats,
    method: str,
    url: str,
    **kwargs: Any,
) -> httpx.Response | None:
    stats.total_requests += 1
    try:
        response = await client.request(method, url, **kwargs)
    except httpx.HTTPError:
        stats.network_errors += 1
        return None
    if response.status_code < 200 or response.status_code >= 300:
        stats.non_2xx[response.status_code] += 1
    return response


async def run_order_lifecycle(
    client: httpx.AsyncClient,
    stats: SimStats,
    secret: str,
    customer: dict[str, Any],
    restaurant: dict[str, Any],
    delay_before_create: float,
    semaphore: asyncio.Semaphore,
) -> None:
    await asyncio.sleep(delay_before_create)
    async with semaphore:
        cust_headers = {
            "Authorization": f"Bearer {customer['token']}",
            "Idempotency-Key": str(uuid4()),
        }
        create_resp = await tracked_request(
            client,
            stats,
            "POST",
            "/api/orders",
            headers=cust_headers,
            json={"restaurant_id": restaurant["id"], "total": 25.50},
        )
        if create_resp is None or create_resp.status_code != 201:
            return
        order_id = create_resp.json()["id"]
        stats.created_orders.append((order_id, customer["token"]))

        raw_body = json.dumps(
            {
                "id": f"{order_id}-pay",
                "type": "payment.succeeded",
                "data": {"order_id": order_id, "amount": 25.50},
            },
            separators=(",", ":"),
        ).encode()
        pay_resp = await tracked_request(
            client,
            stats,
            "POST",
            "/api/payments/webhook",
            content=raw_body,
            headers={
                "X-Signature": sign_webhook(secret, raw_body),
                "Content-Type": "application/json",
            },
        )
        if pay_resp is None or pay_resp.status_code >= 300:
            return

        rest_headers = {"Authorization": f"Bearer {restaurant['token']}"}
        acc_resp = await tracked_request(
            client,
            stats,
            "POST",
            f"/api/orders/{order_id}/status",
            headers=rest_headers,
            json={"status": "ACCEPTED"},
        )
        if acc_resp is None or acc_resp.status_code >= 300:
            return

        await asyncio.sleep(random.uniform(1.5, 2.5))
        ready_resp = await tracked_request(
            client,
            stats,
            "POST",
            f"/api/orders/{order_id}/status",
            headers=rest_headers,
            json={"status": "READY"},
        )
        if ready_resp is not None and ready_resp.status_code < 300:
            stats.ready_at[order_id] = time.monotonic()


async def deliver_order(
    client: httpx.AsyncClient,
    stats: SimStats,
    rider_id: str,
    rider_token: str,
    order_id: str,
) -> None:
    headers = {"Authorization": f"Bearer {rider_token}"}
    try:
        await asyncio.sleep(random.uniform(0.3, 0.8))
        await tracked_request(
            client,
            stats,
            "POST",
            f"/api/orders/{order_id}/status",
            headers=headers,
            json={"status": "PICKED_UP"},
        )
        await asyncio.sleep(random.uniform(0.3, 0.8))
        deliv = await tracked_request(
            client,
            stats,
            "POST",
            f"/api/orders/{order_id}/status",
            headers=headers,
            json={"status": "DELIVERED"},
        )
        if deliv is not None and deliv.status_code < 300:
            stats.delivered_orders.add(order_id)
    finally:
        stats.rider_load[rider_id] -= 1


async def run_rider(
    client: httpx.AsyncClient,
    stats: SimStats,
    rider: dict[str, Any],
    base_lat: float,
    base_lng: float,
    stop_event: asyncio.Event,
) -> None:
    rider_id = rider["id"]
    capacity = int(rider.get("capacity", 2))
    headers = {"Authorization": f"Bearer {rider['token']}"}
    lat = base_lat + random.uniform(-0.005, 0.005)
    lng = base_lng + random.uniform(-0.005, 0.005)
    last_ping = 0.0
    delivery_tasks: list[asyncio.Task] = []

    while not stop_event.is_set() or stats.rider_load[rider_id] > 0:
        now = time.monotonic()
        if now - last_ping >= 5.0:
            lat += random.uniform(-0.0002, 0.0002)
            lng += random.uniform(-0.0002, 0.0002)
            await tracked_request(
                client,
                stats,
                "POST",
                f"/api/riders/{rider_id}/location",
                headers=headers,
                json={"lat": lat, "lng": lng},
            )
            last_ping = now

        if not stop_event.is_set():
            offers_resp = await tracked_request(
                client,
                stats,
                "GET",
                f"/api/riders/{rider_id}/offers",
                headers=headers,
            )
            if offers_resp is not None and offers_resp.status_code == 200:
                for offer in offers_resp.json().get("offers", []):
                    order_id = offer["order_id"]
                    offer_id = offer["offer_id"]
                    stats.first_offer_at.setdefault(order_id, time.monotonic())
                    acc = await tracked_request(
                        client,
                        stats,
                        "POST",
                        f"/api/riders/{rider_id}/offers/{offer_id}/accept",
                        headers=headers,
                    )
                    if acc is not None and acc.status_code == 200:
                        stats.accepted_at[order_id] = time.monotonic()
                        stats.order_riders[order_id].add(rider_id)
                        if len(stats.order_riders[order_id]) > 1:
                            stats.double_assignments.append(order_id)
                        stats.rider_load[rider_id] += 1
                        if stats.rider_load[rider_id] > stats.rider_max_load[rider_id]:
                            stats.rider_max_load[rider_id] = stats.rider_load[rider_id]
                        if stats.rider_load[rider_id] > capacity:
                            stats.capacity_violations.append(
                                f"{rider_id} load={stats.rider_load[rider_id]} cap={capacity}"
                            )
                        delivery_tasks.append(
                            asyncio.create_task(
                                deliver_order(client, stats, rider_id, rider["token"], order_id)
                            )
                        )
        await asyncio.sleep(1.0)

    if delivery_tasks:
        await asyncio.gather(*delivery_tasks, return_exceptions=True)


async def main_async(args: argparse.Namespace) -> int:
    secret = os.getenv("PAYMENT_WEBHOOK_SECRET")
    if not secret:
        print("ERROR: PAYMENT_WEBHOOK_SECRET must be set", file=sys.stderr)
        return 2

    base_url = args.base_url.rstrip("/")
    base_lat, base_lng = 28.6139, 77.2090
    stats = SimStats()
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=50)
    start_time = time.monotonic()

    async with httpx.AsyncClient(base_url=base_url, timeout=15.0, limits=limits) as client:
        actors_resp = await tracked_request(
            client,
            stats,
            "POST",
            "/api/eval/actors",
            json={
                "riders": args.riders,
                "restaurants": 5,
                "customers": 50,
                "near": {"lat": base_lat, "lng": base_lng},
                "rider_capacity": 2,
            },
        )
        if actors_resp is None or actors_resp.status_code != 200:
            print("ERROR: Failed to create eval actors", file=sys.stderr)
            return 1

        actors = actors_resp.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]

        stop_riders = asyncio.Event()
        rider_tasks = [
            asyncio.create_task(run_rider(client, stats, r, base_lat, base_lng, stop_riders))
            for r in riders
        ]
        # Give riders a moment to send their initial location ping.
        await asyncio.sleep(1.0)

        semaphore = asyncio.Semaphore(25)
        order_tasks = [
            asyncio.create_task(
                run_order_lifecycle(
                    client,
                    stats,
                    secret,
                    random.choice(customers),
                    random.choice(restaurants),
                    (i / max(1, args.orders)) * args.duration,
                    semaphore,
                )
            )
            for i in range(args.orders)
        ]
        await asyncio.gather(*order_tasks)

        # Wait for deliveries to finish (up to 60s).
        deadline = time.monotonic() + 60.0
        while (
            len(stats.delivered_orders) < len(stats.created_orders)
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.5)

        stop_riders.set()
        await asyncio.gather(*rider_tasks, return_exceptions=True)

        # Cross-check orders via GET /api/orders/:id
        for order_id, token in stats.created_orders:
            resp = await tracked_request(
                client,
                stats,
                "GET",
                f"/api/orders/{order_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp is not None and resp.status_code == 200:
                data = resp.json()
                rid = data.get("rider_id")
                if rid and rid not in stats.order_riders[order_id]:
                    stats.order_riders[order_id].add(rid)
                    if len(stats.order_riders[order_id]) > 1:
                        stats.double_assignments.append(order_id)

    total_time = max(0.001, time.monotonic() - start_time)
    offer_latencies = [
        stats.first_offer_at[oid] - stats.ready_at[oid]
        for oid in stats.ready_at
        if oid in stats.first_offer_at
    ]
    accept_latencies = [
        stats.accepted_at[oid] - stats.ready_at[oid]
        for oid in stats.ready_at
        if oid in stats.accepted_at
    ]
    failed_requests = sum(stats.non_2xx.values()) + stats.network_errors
    fail_rate = failed_requests / max(1, stats.total_requests)

    print("=== Simulation Report ===")
    print(f"Orders created:   {len(stats.created_orders)}")
    print(f"Orders assigned:  {len(stats.accepted_at)}")
    print(f"Orders delivered: {len(stats.delivered_orders)}")
    if offer_latencies:
        print(
            "READY -> first offer (s): "
            f"p50={percentile(offer_latencies, 50):.2f} "
            f"p95={percentile(offer_latencies, 95):.2f} "
            f"max={max(offer_latencies):.2f}"
        )
    if accept_latencies:
        print(
            "READY -> accepted (s):    "
            f"p50={percentile(accept_latencies, 50):.2f} "
            f"p95={percentile(accept_latencies, 95):.2f} "
            f"max={max(accept_latencies):.2f}"
        )
    rps = stats.total_requests / total_time
    print(f"Requests/sec:     {rps:.2f} (total={stats.total_requests})")
    print(f"Non-2xx counts:   {dict(stats.non_2xx)}")
    print(f"Network errors:   {stats.network_errors}")
    print(f"Double assigns:   {len(stats.double_assignments)}")
    print(f"Capacity viols:   {len(stats.capacity_violations)}")

    if stats.double_assignments or stats.capacity_violations or fail_rate > 0.01:
        print(
            f"FAIL: violations or failure rate {fail_rate:.2%} > 1%",
            file=sys.stderr,
        )
        return 1
    print("PASS: zero violations and failure rate <= 1%")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Tomato Live load simulator")
    parser.add_argument("base_url", help="Target API base URL, e.g. http://localhost:8000")
    parser.add_argument("--riders", type=int, default=100, help="Number of riders (default 100)")
    parser.add_argument("--orders", type=int, default=300, help="Number of orders (default 300)")
    parser.add_argument(
        "--duration",
        type=float,
        default=100.0,
        help="Seconds over which orders are created (default 100)",
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Quick mode: 30 riders, 90 orders, 30 seconds",
    )
    args = parser.parse_args()
    if args.quick:
        args.riders = 30
        args.orders = 90
        args.duration = 30.0
    return args


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async(parse_args())))
