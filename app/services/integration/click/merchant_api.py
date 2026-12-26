"""Click Merchant API: payment reversal (cancel), used for automatic refunds.

Source: Click documentation, Merchant API - "Payment reversal (cancel)"
(docs.click.uz/en/merchant-api/click-pass#payment-reversal-cancel), as pasted on 2026-12-26:

    DELETE https://api.click.uz/v2/merchant/payment/reversal/:service_id/:payment_id
    Headers: Accept: application/json
             Content-Type: application/json
             Auth: <merchant_user_id>:<digest>:<timestamp>
                   timestamp = 10-digit UNIX time (seconds)
                   digest    = hex sha1(timestamp + secret_key)
    Success: {"error_code": 0, "error_note": "Success", "payment_id": 1234567}
    error_code < 0 = error, explained in error_note.

Reversal conditions (from the same page), which Click enforces, not us:
  * the payment is completed (payment_status 2);
  * it is from the current month (a previous month's payment only on the 1st day);
  * it was paid with an online card (a Click Wallet balance payment cannot be reversed);
  * UZCARD may still reject it.

`payment_id` is Click's payment id. Rather than assume it equals one of the Shop API ids
(click_trans_id or click_paydoc_id), it is looked up by our own order id first, with
"Check payment status by merchant_trans_id" (Merchant API - Requests):

    GET https://api.click.uz/v2/merchant/payment/status_by_mti/:service_id/:merchant_trans_id/YYYY-MM-DD
    -> {"error_code": 0, "error_note": "Success", "payment_id": 1234567, "merchant_trans_id": "..."}

The three outcomes are kept apart on purpose:
  REVERSED  Click answered error_code 0: the money goes back.
  REJECTED  Click answered error_code < 0: not reversed (old payment, wallet payment, ...).
            Retrying will not help; a person must refund another way.
  UNKNOWN   no usable answer (timeout, network, server error, unreadable body): we do not
            know whether it was reversed. Safe to retry later: a payment can be reversed
            only once, so a retry of a reversal that did go through is refused by Click.
"""

import hashlib
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Callable, Optional

import httpx

DEFAULT_MERCHANT_API_URL = "https://api.click.uz/v2/merchant"
TIMEOUT_SECONDS = 20.0


class LookupOutcome(StrEnum):
    FOUND = "found"
    NOT_FOUND = "not_found"   # Click answered with an error: no such payment on that date
    UNKNOWN = "unknown"       # no usable answer


@dataclass(frozen=True)
class LookupResult:
    outcome: LookupOutcome
    detail: str
    payment_id: Optional[str] = None


class ReversalOutcome(StrEnum):
    REVERSED = "reversed"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ReversalResult:
    outcome: ReversalOutcome
    detail: str                         # for logs and the refund record; never holds a secret
    error_code: Optional[int] = None


def auth_header(merchant_user_id: str, secret_key: str, timestamp: Optional[int] = None) -> str:
    """`<merchant_user_id>:<sha1(timestamp + secret_key)>:<timestamp>`. Never log the result's source key."""
    ts = str(int(timestamp if timestamp is not None else time.time()))
    # sha1 is Click's choice for this header, not ours.
    digest = hashlib.sha1((ts + secret_key).encode("utf-8")).hexdigest()  # noqa: S324  # NOSONAR
    return f"{merchant_user_id}:{digest}:{ts}"


class ClickMerchantClient:
    """Calls the Merchant API. Built per use from the current tenant's values."""

    def __init__(self, *, merchant_user_id: str, secret_key: str, base_url: str = DEFAULT_MERCHANT_API_URL,
                 transport: Optional[httpx.BaseTransport] = None, clock: Callable[[], float] = time.time):
        self.__merchant_user_id = merchant_user_id
        self.__secret_key = secret_key
        self.__base_url = (base_url or DEFAULT_MERCHANT_API_URL).rstrip("/")
        self.__transport = transport  # tests pass httpx.MockTransport
        self.__clock = clock

    def __call(self, method: str, path: str):
        """(HTTP status, body dict or None, error_code or None, note) or None when there was no answer."""
        headers = {"Accept": "application/json", "Content-Type": "application/json",
                   "Auth": auth_header(self.__merchant_user_id, self.__secret_key, int(self.__clock()))}
        try:
            with httpx.Client(timeout=TIMEOUT_SECONDS, transport=self.__transport) as client:
                response = client.request(method, f"{self.__base_url}{path}", headers=headers)
        except httpx.HTTPError as exc:
            return None, type(exc).__name__
        try:
            body = response.json()
        except ValueError:
            body = None
        body = body if isinstance(body, dict) else None
        code = body.get("error_code") if body else None
        try:
            code = int(code) if code is not None else None
        except (TypeError, ValueError):
            code = None
        note = str(body.get("error_note", "")) if body else ""
        return (response.status_code, body, code, note), None

    def find_payment_id(self, service_id: str, merchant_trans_id: str, day: str) -> LookupResult:
        """Click's payment_id for our order (merchant_trans_id) paid on `day` ("YYYY-MM-DD")."""
        answer, error = self.__call("GET", f"/payment/status_by_mti/{service_id}/{merchant_trans_id}/{day}")
        if answer is None:
            return LookupResult(LookupOutcome.UNKNOWN, f"no answer from Click ({error})")
        status, body, code, note = answer
        payment_id = body.get("payment_id") if body else None
        if code == 0 and status < 400 and payment_id not in (None, ""):
            if str(body.get("merchant_trans_id", merchant_trans_id)) != merchant_trans_id:
                return LookupResult(LookupOutcome.UNKNOWN, "Click answered for another merchant_trans_id")
            return LookupResult(LookupOutcome.FOUND, f"payment {payment_id} on {day}", str(payment_id))
        if code is not None and code < 0:
            return LookupResult(LookupOutcome.NOT_FOUND, f"{code} {note}".strip())
        return LookupResult(LookupOutcome.UNKNOWN, f"unexpected answer from Click (HTTP {status})")

    def reverse_payment(self, service_id: str, payment_id: str) -> ReversalResult:
        answer, error = self.__call("DELETE", f"/payment/reversal/{service_id}/{payment_id}")
        if answer is None:
            return ReversalResult(ReversalOutcome.UNKNOWN, f"no answer from Click ({error})")
        status, _, code, note = answer

        if code == 0 and status < 400:
            return ReversalResult(ReversalOutcome.REVERSED, f"Click reversed payment {payment_id}", 0)
        if code is not None and code < 0:
            return ReversalResult(ReversalOutcome.REJECTED,
                                  f"Click refused the reversal: {code} {note}".strip(), code)
        return ReversalResult(ReversalOutcome.UNKNOWN,
                              f"unexpected answer from Click (HTTP {status})", code)
