"""Automatic Click refunds: Merchant API payment reversal (DELETE /payment/reversal/{service_id}/{payment_id}).

Covered: the Auth header, the payment_id lookup by our order id (status_by_mti, trying the day of
payment and its neighbours), reading Click's answers (reversed / rejected / unknown), and the refund
service's Click path: off by default (manual review as before), definite failures reversed once,
Click's refusals sent to manual review, unknown answers left retryable, missing settings, the
customer and admin side effects. No test performs a network or database call.
"""

import hashlib
import json

import httpx
import pytest

from app.config.db import OrderRefundStatusEnum, PaymentTypeEnum
from app.exceptions import HubOrderFailedException
from app.services.integration.click import (ClickMerchantClient, ClickOrderData, ClickRefundConfig, LookupOutcome,
                                            LookupResult, ReversalOutcome, ReversalResult, auth_header,
                                            embed_order_data)
from app.services.order_refund_service import RefundResult
from tests.services.test_refund_on_hub_failure import ORDER_ID, _bundle, _order, _refund_service

CLICK_TRANS_ID = "6708783825"
CLICK_PAYMENT_ID = "1234567"   # what status_by_mti returns; deliberately not the click_trans_id
SECRET = "test-secret-not-real"


# ---------------------------------------------------------------------------- Auth header

def test_auth_header_is_user_sha1_of_timestamp_plus_secret_and_timestamp():
    digest = hashlib.sha1(f"1766740000{SECRET}".encode()).hexdigest()
    assert auth_header("4321", SECRET, 1766740000) == f"4321:{digest}:1766740000"


def test_auth_header_timestamp_has_ten_digits():
    assert len(auth_header("1", "k").split(":")[2]) == 10


# ---------------------------------------------------------------------------- client

def _client(handler, **kwargs) -> ClickMerchantClient:
    return ClickMerchantClient(merchant_user_id="4321", secret_key=SECRET,
                               transport=httpx.MockTransport(handler), clock=lambda: 1766740000, **kwargs)


def test_reversal_calls_the_documented_url_with_headers():
    seen = {}

    def handler(request: httpx.Request):
        seen.update(method=request.method, url=str(request.url), auth=request.headers["Auth"],
                    accept=request.headers["Accept"])
        return httpx.Response(200, json={"error_code": 0, "error_note": "Success", "payment_id": 6708783825})

    result = _client(handler).reverse_payment("40123", CLICK_TRANS_ID)
    assert result.outcome == ReversalOutcome.REVERSED
    assert seen["method"] == "DELETE"
    assert seen["url"] == f"https://api.click.uz/v2/merchant/payment/reversal/40123/{CLICK_TRANS_ID}"
    assert seen["auth"] == auth_header("4321", SECRET, 1766740000)
    assert seen["accept"] == "application/json"


def test_negative_error_code_is_rejected_with_click_note():
    result = _client(lambda r: httpx.Response(200, json={"error_code": -5017, "error_note": "Not allowed"})) \
        .reverse_payment("40123", CLICK_TRANS_ID)
    assert result.outcome == ReversalOutcome.REJECTED
    assert result.error_code == -5017 and "Not allowed" in result.detail


def test_rejection_with_http_error_status_is_still_rejected():
    result = _client(lambda r: httpx.Response(400, json={"error_code": -16, "error_note": "Bad"})) \
        .reverse_payment("40123", CLICK_TRANS_ID)
    assert result.outcome == ReversalOutcome.REJECTED


@pytest.mark.parametrize("response", [httpx.Response(500, text="oops"), httpx.Response(200, text="not json"),
                                      httpx.Response(200, json={"something": "else"})])
def test_unusable_answer_is_unknown(response):
    assert _client(lambda r: response).reverse_payment("40123", CLICK_TRANS_ID).outcome == ReversalOutcome.UNKNOWN


def test_network_error_is_unknown_and_hides_details():
    def handler(request):
        raise httpx.ConnectTimeout("boom")
    result = _client(handler).reverse_payment("40123", CLICK_TRANS_ID)
    assert result.outcome == ReversalOutcome.UNKNOWN
    assert SECRET not in result.detail


def test_custom_base_url_is_used():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"error_code": 0})
    _client(handler, base_url="http://localhost:8003/").reverse_payment("1", "2")
    assert seen["url"] == "http://localhost:8003/payment/reversal/1/2"


def test_lookup_calls_status_by_mti_with_order_id_and_day():
    seen = {}

    def handler(request):
        seen.update(method=request.method, url=str(request.url))
        return httpx.Response(200, json={"error_code": 0, "error_note": "Success", "payment_id": 1234567,
                                         "merchant_trans_id": ORDER_ID})
    result = _client(handler).find_payment_id("40123", ORDER_ID, "2026-12-26")
    assert result.outcome == LookupOutcome.FOUND and result.payment_id == "1234567"
    assert seen["method"] == "GET"
    assert seen["url"] == f"https://api.click.uz/v2/merchant/payment/status_by_mti/40123/{ORDER_ID}/2026-12-26"


def test_lookup_error_code_is_not_found():
    result = _client(lambda r: httpx.Response(200, json={"error_code": -16, "error_note": "Not found"})) \
        .find_payment_id("40123", ORDER_ID, "2026-12-26")
    assert result.outcome == LookupOutcome.NOT_FOUND


def test_lookup_answer_for_another_order_is_not_trusted():
    result = _client(lambda r: httpx.Response(200, json={"error_code": 0, "payment_id": 1,
                                                         "merchant_trans_id": "someone-else"})) \
        .find_payment_id("40123", ORDER_ID, "2026-12-26")
    assert result.outcome == LookupOutcome.UNKNOWN


def test_refund_config_repr_hides_the_secret():
    assert SECRET not in repr(ClickRefundConfig(enabled=True, secret_key=SECRET))


# ---------------------------------------------------------------------------- refund service

def _click_order(**overrides):
    quote = ClickOrderData(amount="10120", currency="UZS", usd_to_uzs_rate="12650", rate_source="env",
                           order_amount_minor_units=80, quoted_at="2026-12-26T10:00:00+00:00")
    values = dict(payment_type=PaymentTypeEnum.CLICK, payment_intent_code=CLICK_TRANS_ID,
                  payment_time="2026-12-26T21:30:00",
                  bundle_data=embed_order_data(_bundle().model_dump_json(), quote))
    values.update(overrides)
    return _order(**values)


class _FakeClient:
    """Lookups answer from `lookups` by day (default: found on any day); reversals answer `result`."""

    def __init__(self, result: ReversalResult, lookups=None):
        self.result, self.calls, self.lookups, self.looked_up = result, [], lookups, []

    def find_payment_id(self, service_id, merchant_trans_id, day):
        self.looked_up.append(day)
        if self.lookups is None:
            return LookupResult(LookupOutcome.FOUND, "found", CLICK_PAYMENT_ID)
        return self.lookups.get(day, LookupResult(LookupOutcome.NOT_FOUND, "-16 not found"))

    def reverse_payment(self, service_id, payment_id):
        self.calls.append((service_id, payment_id))
        return self.result


def _definite():
    return HubOrderFailedException("Payment failed", definite=True, reason="definite: refused")


def _click_refunds(result=None, enabled=True, order=None, lookups=None, **config):
    order = order or _click_order()
    service, repo, executor = _refund_service(order=order)
    client = _FakeClient(result or ReversalResult(ReversalOutcome.REVERSED, "ok", 0), lookups)
    values = dict(enabled=enabled, service_id="40123", merchant_user_id="4321", secret_key=SECRET)
    values.update(config)
    cfg = ClickRefundConfig(**values)
    service._OrderRefundService__click_refund_config = lambda: cfg
    service._OrderRefundService__click_client_factory = lambda c: client
    return service, repo, client, order


def test_click_refunds_off_flags_for_manual_review_without_calling_click():
    service, repo, client, order = _click_refunds(enabled=False)
    assert service.handle_click_hub_failure(order, _definite()) == RefundResult.MANUAL_REVIEW
    assert repo.status() == OrderRefundStatusEnum.MANUAL_REVIEW
    assert client.calls == []


def test_definite_failure_is_reversed_with_the_payment_id_click_returns():
    service, repo, client, order = _click_refunds()
    assert service.handle_click_hub_failure(order, _definite()) == RefundResult.REFUNDED
    assert client.looked_up == ["2026-12-26"]
    assert client.calls == [("40123", CLICK_PAYMENT_ID)]   # Click's id, not the stored click_trans_id
    row = repo.rows[ORDER_ID]
    assert row["status"] == OrderRefundStatusEnum.REFUNDED
    assert row["amount"] == 10120.0 and row["currency"] == "UZS"
    assert CLICK_PAYMENT_ID in row["reference"]


def test_lookup_tries_the_next_day_then_the_previous_day():
    service, _, client, order = _click_refunds(
        lookups={"2026-12-25": LookupResult(LookupOutcome.FOUND, "found", CLICK_PAYMENT_ID)})
    assert service.handle_click_hub_failure(order, _definite()) == RefundResult.REFUNDED
    assert client.looked_up == ["2026-12-26", "2026-12-27", "2026-12-25"]


def test_payment_unknown_to_click_goes_to_manual_review_without_reversing():
    service, repo, client, order = _click_refunds(lookups={})
    assert service.handle_click_hub_failure(order, _definite()) == RefundResult.MANUAL_REVIEW
    assert client.calls == []
    assert "no payment for this order" in repo.rows[ORDER_ID]["reason"]


def test_lookup_without_answer_is_failed_and_retryable():
    service, repo, client, order = _click_refunds(
        lookups={"2026-12-26": LookupResult(LookupOutcome.UNKNOWN, "timeout")})
    assert service.handle_click_hub_failure(order, _definite()) == RefundResult.FAILED
    assert client.calls == []


def test_second_failure_report_does_not_reverse_twice():
    service, _, client, order = _click_refunds()
    service.handle_click_hub_failure(order, _definite())
    assert service.handle_click_hub_failure(order, _definite()) == RefundResult.ALREADY_HANDLED
    assert len(client.calls) == 1


def test_ambiguous_failure_is_never_reversed():
    service, repo, client, order = _click_refunds()
    ambiguous = HubOrderFailedException("Payment failed", definite=False, reason="ambiguous: timeout")
    assert service.handle_click_hub_failure(order, ambiguous) == RefundResult.MANUAL_REVIEW
    assert client.calls == []


def test_click_refusal_goes_to_manual_review_with_the_reason():
    service, repo, _, order = _click_refunds(ReversalResult(ReversalOutcome.REJECTED, "Click refused: -16", -16))
    assert service.handle_click_hub_failure(order, _definite()) == RefundResult.MANUAL_REVIEW
    assert repo.status() == OrderRefundStatusEnum.MANUAL_REVIEW
    assert "current month" in repo.rows[ORDER_ID]["reason"]


def test_unknown_answer_is_failed_and_retry_reverses_once():
    service, repo, client, order = _click_refunds(ReversalResult(ReversalOutcome.UNKNOWN, "timeout"))
    assert service.handle_click_hub_failure(order, _definite()) == RefundResult.FAILED
    assert repo.status() == OrderRefundStatusEnum.FAILED
    client.result = ReversalResult(ReversalOutcome.REVERSED, "ok", 0)
    assert service.retry_failed_refund(ORDER_ID) == RefundResult.REFUNDED
    assert service.retry_failed_refund(ORDER_ID) == RefundResult.ALREADY_HANDLED
    assert len(client.calls) == 2


def test_missing_merchant_user_id_goes_to_manual_review():
    service, repo, client, order = _click_refunds(merchant_user_id="")
    assert service.handle_click_hub_failure(order, _definite()) == RefundResult.MANUAL_REVIEW
    assert "CLICK_MERCHANT_USER_ID" in repo.rows[ORDER_ID]["reason"]
    assert client.calls == []


def test_order_without_any_date_goes_to_manual_review():
    service, repo, client, order = _click_refunds(order=_click_order(payment_time=None, created_at=None))
    assert service.handle_click_hub_failure(order, _definite()) == RefundResult.MANUAL_REVIEW
    assert client.calls == [] and client.looked_up == []


def test_unexpected_error_never_raises_to_the_caller():
    service, _, client, order = _click_refunds()
    client.reverse_payment = lambda *a: (_ for _ in ()).throw(RuntimeError("bug"))
    assert service.handle_click_hub_failure(order, _definite()) == RefundResult.MANUAL_REVIEW
