import hashlib
import hmac
import os
import sys
import time

import httpx


def print_step(name: str, response: httpx.Response) -> None:
    if response.status_code < 400:
        print(f"PASS {name}")
        return
    print(f"FAIL {name}: {response.status_code} {response.text}")
    raise SystemExit(1)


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
            headers={"Authorization": f"Bearer {customer['token']}"},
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

    print("PASS smoke flow")


if __name__ == "__main__":
    main()
