import hashlib
import hmac
import json
import os
import sys
import threading
import time
import uuid

import httpx


def print_step(name: str, response: httpx.Response) -> None:
    if response.status_code < 400:
        print(f"PASS {name}")
        return
    print(f"FAIL {name}: {response.status_code} {response.text}")
    raise SystemExit(1)


def collect_sse_events(
    base_url: str,
    order_id: str,
    token: str,
    ready_event: threading.Event,
    events_out: list[tuple[str, dict]],
    errors_out: list[str],
) -> None:
    try:
        with httpx.Client(base_url=base_url, timeout=30.0) as sse_client:
            with sse_client.stream(
                "GET",
                f"api/orders/{order_id}/track",
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                if response.status_code != 200:
                    errors_out.append(f"SSE HTTP {response.status_code}")
                    ready_event.set()
                    return
                current_event = None
                for line in response.iter_lines():
                    if not line:
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event: "):
                        current_event = line[7:].strip()
                    elif line.startswith("data: ") and current_event is not None:
                        payload = json.loads(line[6:])
                        events_out.append((current_event, payload))
                        if current_event == "snapshot":
                            ready_event.set()
                        if current_event == "end":
                            break
    except Exception as exc:
        errors_out.append(str(exc))
        ready_event.set()


def main() -> None:
    if len(sys.argv) != 2:
        print("Usage: python scripts/smoke_flow.py BASE_URL")
        raise SystemExit(2)
    base_url = sys.argv[1].rstrip("/") + "/"
    secret = os.getenv("PAYMENT_WEBHOOK_SECRET")
    if not secret:
        print("FAIL actors: PAYMENT_WEBHOOK_SECRET is not set")
        raise SystemExit(1)

    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        actors_response = client.post(
            "api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 28.6139, "lng": 77.2090},
                "rider_capacity": 2,
            },
        )
        print_step("actors", actors_response)
        actors = actors_response.json()
        customer = actors["customers"][0]
        restaurant = actors["restaurants"][0]
        rider = actors["riders"][0]

        order_response = client.post(
            "api/orders",
            headers={
                "Authorization": f"Bearer {customer['token']}",
                "Idempotency-Key": str(uuid.uuid4()),
            },
            json={"restaurant_id": restaurant["id"], "total": 25.50},
        )
        print_step("create order", order_response)
        order = order_response.json()

        timestamp = str(int(time.time()))
        raw_body = (
            f'{{"id":"{order["id"]}-payment","type":"payment.succeeded",'
            f'"data":{{"order_id":"{order["id"]}","amount":25.50}}}}'
        ).encode()
        signature = hmac.new(
            secret.encode(),
            f"{timestamp}.{raw_body.decode()}".encode(),
            hashlib.sha256,
        ).hexdigest()
        webhook_response = client.post(
            "api/payments/webhook",
            content=raw_body,
            headers={"X-Signature": f"t={timestamp},v1={signature}"},
        )
        print_step("payment webhook", webhook_response)

        restaurant_headers = {"Authorization": f"Bearer {restaurant['token']}"}
        accepted = client.post(
            f"api/orders/{order['id']}/status",
            headers=restaurant_headers,
            json={"status": "ACCEPTED"},
        )
        print_step("restaurant accept", accepted)

        # Open SSE tracking stream before dispatch (READY).
        sse_ready = threading.Event()
        sse_events: list[tuple[str, dict]] = []
        sse_errors: list[str] = []
        sse_thread = threading.Thread(
            target=collect_sse_events,
            args=(base_url, order["id"], customer["token"], sse_ready, sse_events, sse_errors),
            daemon=True,
        )
        sse_thread.start()
        if not sse_ready.wait(timeout=5.0):
            print("FAIL sse snapshot: timed out waiting for snapshot")
            raise SystemExit(1)

        ready = client.post(
            f"api/orders/{order['id']}/status",
            headers=restaurant_headers,
            json={"status": "READY"},
        )
        print_step("restaurant ready", ready)

        rider_headers = {"Authorization": f"Bearer {rider['token']}"}
        ping = client.post(
            f"api/riders/{rider['id']}/location",
            headers=rider_headers,
            json={"lat": 28.6139, "lng": 77.2090},
        )
        print_step("rider ping", ping)

        offer = None
        for _ in range(40):
            offers = client.get(
                f"api/riders/{rider['id']}/offers",
                headers=rider_headers,
            )
            print_step("poll offers", offers)
            if offers.json()["offers"]:
                offer = offers.json()["offers"][0]
                break
            time.sleep(0.25)
        if offer is None:
            print("FAIL rider offer: no offer received")
            raise SystemExit(1)

        accepted_offer = client.post(
            f"api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
            headers=rider_headers,
        )
        print_step("accept offer", accepted_offer)

        # Send a rider ping after assignment so a live location event arrives on SSE.
        ping2 = client.post(
            f"api/riders/{rider['id']}/location",
            headers=rider_headers,
            json={"lat": 28.6145, "lng": 77.2095},
        )
        print_step("rider ping after assign", ping2)

        picked_up = client.post(
            f"api/orders/{order['id']}/status",
            headers=rider_headers,
            json={"status": "PICKED_UP"},
        )
        print_step("rider pickup", picked_up)
        delivered = client.post(
            f"api/orders/{order['id']}/status",
            headers=rider_headers,
            json={"status": "DELIVERED"},
        )
        print_step("rider deliver", delivered)

        sse_thread.join(timeout=10.0)
        if sse_errors:
            print(f"FAIL sse stream: {sse_errors}")
            raise SystemExit(1)
        event_names = {name for name, _ in sse_events}
        for required_event in ("snapshot", "assigned", "location", "end"):
            if required_event not in event_names:
                print(f"FAIL sse events: missing {required_event} in {event_names}")
                raise SystemExit(1)
        print(f"PASS sse events: {sorted(event_names)}")

        support_resp = client.post(
            "api/support/ask",
            headers={"Authorization": f"Bearer {customer['token']}"},
            json={"order_id": order["id"], "question": "Where is my order?"},
        )
        print_step("support ask", support_resp)
        support_data = support_resp.json()
        if support_data.get("status") != "DELIVERED" or support_data.get("source") not in {
            "fallback",
            "llm",
        }:
            print(f"FAIL support ask payload: {support_data}")
            raise SystemExit(1)

    print("PASS smoke flow")


if __name__ == "__main__":
    main()
