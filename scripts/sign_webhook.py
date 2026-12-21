import argparse
import hashlib
import hmac
import json
import os
import shlex
import time
import uuid


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a signed payment webhook curl command.")
    parser.add_argument("order_id")
    parser.add_argument("amount")
    parser.add_argument("secret")
    args = parser.parse_args()

    timestamp = int(time.time())
    payload = {
        "id": f"evt_{uuid.uuid4()}",
        "type": "payment.succeeded",
        "data": {"order_id": args.order_id, "amount": float(args.amount)},
    }
    raw_body = json.dumps(payload, separators=(",", ":"))
    signature = hmac.new(
        args.secret.encode("utf-8"),
        f"{timestamp}.{raw_body}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    command = [
        "curl.exe" if os.name == "nt" else "curl",
        "-X",
        "POST",
        "http://localhost:8000/api/payments/webhook",
        "-H",
        f"X-Signature: t={timestamp},v1={signature}",
        "-H",
        "Content-Type: application/json",
        "--data-binary",
        raw_body,
    ]
    if os.name == "nt":
        print(" ".join("'" + part.replace("'", "''") + "'" for part in command))
    else:
        print(" ".join(shlex.quote(part) for part in command))


if __name__ == "__main__":
    main()
