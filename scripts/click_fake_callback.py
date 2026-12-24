"""Play Click locally: send signed Prepare / Complete requests to OUR backend.

Click has no payment sandbox, so this script stands in for it while developing.
It builds each request exactly as Click does (form-encoded, md5 signature with
the Secret Key) and prints our backend's reply.

It only ever talks to the backend URL you give it (default http://localhost:8001)
and never to Click. Use it against a local or QA backend, never production.

Setup: in the backend .env, CLICK_ENABLED=true, CLICK_SERVICE_ID=<digits>,
CLICK_SECRET_KEY=<anything>. The script reads the same .env, so the signature
matches. Then create a Click order from the app (or the API) and copy its
order id and the UZS amount from the payment link (`amount=` parameter).

Examples:
    python scripts/click_fake_callback.py --order-id <uuid> --amount 10120
    python scripts/click_fake_callback.py --order-id <uuid> --amount 10120 --scenario bad-signature
    python scripts/click_fake_callback.py --order-id <uuid> --amount 10120 --scenario duplicate

Scenarios:
    ok              Prepare then Complete: expect 0 and 0; the order becomes paid
    prepare-only    only Prepare: expect 0; the order stays pending
    bad-signature   Prepare signed with a wrong key: expect -1
    wrong-amount    Prepare with amount + 1: expect -2
    unknown-order   Prepare for a random order id: expect -5
    duplicate       Prepare, Complete, Complete again: expect 0, 0, -4
    click-error     Prepare, then Complete with error=-5017 (payment failed at Click):
                    expect 0, -9; the order becomes failed
"""

import argparse
import hashlib
import json
import os
import random
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(ROOT / ".env")


def sign(fields: dict, secret: str) -> str:
    parts = [fields["click_trans_id"], fields["service_id"], secret, fields["merchant_trans_id"]]
    if fields["action"] == "1":
        parts.append(fields["merchant_prepare_id"])
    parts += [fields["amount"], fields["action"], fields["sign_time"]]
    return hashlib.md5("".join(parts).encode("utf-8")).hexdigest()  # noqa: S324  # NOSONAR (Click's algorithm)


def send(base_url: str, path: str, fields: dict, secret: str, label: str) -> dict:
    fields = {**fields, "sign_string": sign(fields, secret)}
    data = urllib.parse.urlencode(fields).encode()
    request = urllib.request.Request(f"{base_url.rstrip('/')}{path}", data=data, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    print(f"\n--> {label}: POST {path}  action={fields['action']} amount={fields['amount']} "
          f"error={fields['error']}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # NOSONAR: local/QA backend only
            body = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        body = {"http_error": exc.code, "body": exc.read().decode(errors="replace")}
    except urllib.error.URLError as exc:
        sys.exit(f"Cannot reach {base_url}: {exc.reason}. Is the backend running?")
    print(f"<-- {json.dumps(body)}")
    return body


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(description="Send fake, correctly signed Click callbacks to our backend.")
    parser.add_argument("--order-id", required=True, help="our order id (merchant_trans_id)")
    parser.add_argument("--amount", required=True, help="UZS amount exactly as in the payment link")
    parser.add_argument("--base-url", default="http://localhost:8001")
    parser.add_argument("--scenario", default="ok",
                        choices=["ok", "prepare-only", "bad-signature", "wrong-amount", "unknown-order",
                                 "duplicate", "click-error"])
    args = parser.parse_args()

    secret = (os.getenv("CLICK_SECRET_KEY") or "").strip()
    service_id = (os.getenv("CLICK_SERVICE_ID") or "").strip()
    if not secret or not service_id.isdigit():
        sys.exit("Set CLICK_SECRET_KEY and a numeric CLICK_SERVICE_ID in the backend .env first.")

    click_trans_id = str(random.randint(10**9, 10**10))  # NOSONAR: a fake id, not security-related
    base = {
        "click_trans_id": click_trans_id,
        "service_id": service_id,
        "click_paydoc_id": str(random.randint(10**9, 10**10)),  # NOSONAR
        "merchant_trans_id": args.order_id,
        "amount": args.amount,
        "error": "0",
        "error_note": "Success",
        "sign_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    prepare = {**base, "action": "0"}
    complete = {**base, "action": "1", "merchant_prepare_id": click_trans_id}
    url = args.base_url
    scenario = args.scenario

    if scenario == "bad-signature":
        send(url, "/api/v1/callback/click/prepare", prepare, secret + "-wrong", "Prepare (wrong key)")
    elif scenario == "wrong-amount":
        send(url, "/api/v1/callback/click/prepare", {**prepare, "amount": str(int(float(args.amount)) + 1)},
             secret, "Prepare (wrong amount)")
    elif scenario == "unknown-order":
        send(url, "/api/v1/callback/click/prepare", {**prepare, "merchant_trans_id": str(uuid.uuid4())},
             secret, "Prepare (unknown order)")
    else:
        result = send(url, "/api/v1/callback/click/prepare", prepare, secret, "Prepare")
        if scenario == "prepare-only" or result.get("error") != 0:
            return
        if scenario == "click-error":
            send(url, "/api/v1/callback/click/complete",
                 {**complete, "error": "-5017", "error_note": "Insufficient funds"}, secret,
                 "Complete (Click reports a failed payment)")
            return
        send(url, "/api/v1/callback/click/complete", complete, secret, "Complete")
        if scenario == "duplicate":
            send(url, "/api/v1/callback/click/complete", complete, secret, "Complete again (duplicate)")


if __name__ == "__main__":
    main()
