"""Tests for the Click payment integration, step 2: the Prepare / Complete callbacks.

Covered: the md5 signature, reading Click's form, authentication (fail closed),
Prepare and Complete decisions with Click's answer codes, Click's "only 0 / -4 / -9
after the money is withdrawn" rule, the HTTP reply shape, provisioning and its
failure flagging, the order status on read, and the claim-owned columns.

No test performs a network or database call.
"""

import asyncio
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest

from app.config.constants import ErrorMessages
from app.config.db import OrderStatusEnum, PaymentTypeEnum, UserOrderType
from app.exceptions import CustomException, OrderFulfilmentFailedException
from app.models.user import UserOrderModel
from app.services import click_status_on_read
from app.services.click_callback_service import ClickCallbackService
from app.services.integration.click import (
    CLAIM_OWNED_ORDER_FIELDS,
    ClickConfig,
    ClickOrderData,
    ClickShopCode,
    ClickShopError,
    embed_order_data,
    embed_top_up_iccid,
    form_fields,
    is_valid_signature,
    parse_callback_form,
    sign_string,
)
from tests.mocks import get_bundle_mock

SECRET = "test-secret-not-real"
SERVICE_ID = "40123"
ORDER_ID = "7f3c1d2e-5a6b-4c8d-9e0f-112233445566"
CLICK_TRANS_ID = "2045871"
AMOUNT = "139024"


# ---------------------------------------------------------------------------- helpers

def _config(**overrides) -> ClickConfig:
    values = dict(enabled=True, service_id=SERVICE_ID, merchant_id="678", secret_key=SECRET,
                  return_url="https://shop.example/plans?order_id={order_id}")
    values.update(overrides)
    return ClickConfig(**values)


def _bundle_data(top_up_iccid=None) -> str:
    quote = ClickOrderData(amount=AMOUNT, currency="UZS", usd_to_uzs_rate="12650", rate_source="env",
                           order_amount_minor_units=1099, quoted_at="2026-12-23T10:00:00+00:00")
    data = embed_order_data(get_bundle_mock().model_dump_json(), quote)
    return embed_top_up_iccid(data, top_up_iccid) if top_up_iccid else data


def _order(**overrides) -> UserOrderModel:
    values = dict(id=ORDER_ID, user_id="user-1", amount=10.99, currency="USD",
                  payment_type=PaymentTypeEnum.CLICK, payment_status=OrderStatusEnum.PENDING,
                  order_status=OrderStatusEnum.PENDING, bundle_data=_bundle_data(),
                  payment_intent_code=None, order_type=UserOrderType.ASSIGN)
    values.update(overrides)
    return UserOrderModel(**values)


def _fields(action="0", secret=SECRET, **overrides) -> dict:
    fields = {"click_trans_id": CLICK_TRANS_ID, "service_id": SERVICE_ID, "click_paydoc_id": "998877",
              "merchant_trans_id": ORDER_ID, "amount": AMOUNT, "action": action, "error": "0",
              "error_note": "Success", "sign_time": "2026-12-23 10:15:00"}
    if action == "1":
        fields["merchant_prepare_id"] = CLICK_TRANS_ID
    fields.update(overrides)
    fields["sign_string"] = sign_string(
        click_trans_id=fields["click_trans_id"], service_id=fields["service_id"], secret_key=secret,
        merchant_trans_id=fields["merchant_trans_id"], amount=fields["amount"], action=fields["action"],
        sign_time=fields["sign_time"], merchant_prepare_id=fields.get("merchant_prepare_id"))
    return fields


class _Request:
    """Stands in for a Starlette request: only the raw body is read."""

    def __init__(self, fields=None, raw=None):
        self._raw = raw if raw is not None else urlencode(fields or {}).encode()

    async def body(self):
        return self._raw


class _Executor:
    def __init__(self, accept=True):
        self.tasks, self.accept = [], accept

    def add_task(self, task):
        if self.accept:
            self.tasks.append(task)
        return self.accept


def _service(order=None, update_result=(("row",),), config=None, executor=None, bundle_service=None,
             refunds=None):
    repo = MagicMock()
    repo.get_by_id.return_value = order
    repo.update_by.return_value = list(update_result) if update_result else None
    service = ClickCallbackService(user_order_repo=repo, bundle_service=bundle_service or MagicMock(),
                                   task_executor=executor or _Executor(),
                                   order_refund_service=refunds or MagicMock(),
                                   config_provider=lambda: config or _config())
    return service, repo


def _prepare(service, fields):
    return asyncio.run(service.handle_prepare(_Request(fields)))


def _complete(service, fields):
    return asyncio.run(service.handle_complete(_Request(fields)))


def _body(response) -> dict:
    assert response.status_code == 200  # Click reads `error`, never the HTTP status
    return json.loads(response.body)


# ---------------------------------------------------------------------------- 2a signature

def test_prepare_signature_is_md5_of_the_documented_fields_in_order():
    expected = hashlib.md5(f"{CLICK_TRANS_ID}{SERVICE_ID}{SECRET}{ORDER_ID}{AMOUNT}0"
                           f"2026-12-23 10:15:00".encode()).hexdigest()
    assert sign_string(click_trans_id=CLICK_TRANS_ID, service_id=SERVICE_ID, secret_key=SECRET,
                       merchant_trans_id=ORDER_ID, amount=AMOUNT, action="0",
                       sign_time="2026-12-23 10:15:00") == expected


def test_complete_signature_adds_merchant_prepare_id_after_the_order_id():
    expected = hashlib.md5(f"{CLICK_TRANS_ID}{SERVICE_ID}{SECRET}{ORDER_ID}555{AMOUNT}1"
                           f"2026-12-23 10:15:00".encode()).hexdigest()
    assert sign_string(click_trans_id=CLICK_TRANS_ID, service_id=SERVICE_ID, secret_key=SECRET,
                       merchant_trans_id=ORDER_ID, amount=AMOUNT, action="1", sign_time="2026-12-23 10:15:00",
                       merchant_prepare_id="555") == expected


def test_prepare_signature_ignores_merchant_prepare_id():
    common = dict(click_trans_id="1", service_id="2", secret_key="k", merchant_trans_id="o", amount="3",
                  action="0", sign_time="t")
    assert sign_string(**common) == sign_string(**common, merchant_prepare_id="999")


def test_amount_is_signed_as_received_not_reformatted():
    common = dict(click_trans_id="1", service_id="2", secret_key="k", merchant_trans_id="o", action="0",
                  sign_time="t")
    assert sign_string(amount="139024", **common) != sign_string(amount="139024.0", **common)


def test_signature_comparison_is_case_insensitive_and_rejects_empty():
    digest = hashlib.md5(b"x").hexdigest()
    assert is_valid_signature(digest.upper(), digest)
    assert not is_valid_signature("", digest)
    assert not is_valid_signature(digest, "")
    assert not is_valid_signature(digest[:-1] + "0" if digest[-1] != "0" else digest[:-1] + "1", digest)


# ---------------------------------------------------------------------------- 2b reading the form

def test_form_fields_reads_urlencoded_body_and_rejects_garbage():
    assert form_fields(b"a=1&b=x%20y")["b"] == "x y"
    assert form_fields(b"") == {}
    assert form_fields(b"\xff\xfe") == {}
    assert form_fields(b"a=" + b"x" * 10000) == {}


@pytest.mark.parametrize("missing", ["click_trans_id", "service_id", "merchant_trans_id", "amount", "action",
                                     "sign_time", "sign_string"])
def test_missing_field_is_minus_8(missing):
    fields = _fields()
    del fields[missing]
    with pytest.raises(ClickShopError) as exc:
        parse_callback_form(fields)
    assert exc.value.code == ClickShopCode.ERROR_IN_REQUEST_FROM_CLICK


@pytest.mark.parametrize("field,value", [("click_trans_id", "12a"), ("service_id", "-1"), ("amount", "abc"),
                                         ("amount", "NaN"), ("action", "x"), ("error", "bad")])
def test_malformed_field_is_minus_8(field, value):
    with pytest.raises(ClickShopError) as exc:
        parse_callback_form({**_fields(), field: value})
    assert exc.value.code == ClickShopCode.ERROR_IN_REQUEST_FROM_CLICK


def test_complete_without_merchant_prepare_id_is_minus_8():
    fields = _fields(action="1")
    del fields["merchant_prepare_id"]
    with pytest.raises(ClickShopError) as exc:
        parse_callback_form(fields)
    assert exc.value.code == ClickShopCode.ERROR_IN_REQUEST_FROM_CLICK


def test_parsed_request_keeps_raw_text_and_hides_signature_from_logs():
    request = parse_callback_form({**_fields(), "amount": "139024.00"})
    assert request.amount == "139024.00"
    assert "sign_string" not in request.log_fields()


# ---------------------------------------------------------------------------- authentication

@pytest.mark.parametrize("config", [_config(enabled=False), _config(secret_key="")])
def test_disabled_or_keyless_click_answers_minus_1_and_reads_no_order(config):
    service, repo = _service(order=_order(), config=config)
    assert _body(_prepare(service, _fields()))["error"] == -1
    repo.get_by_id.assert_not_called()
    repo.update_by.assert_not_called()


def test_wrong_signature_answers_minus_1_and_touches_nothing():
    service, repo = _service(order=_order())
    assert _body(_prepare(service, _fields(secret="someone-else")))["error"] == -1
    repo.get_by_id.assert_not_called()


def test_tampered_amount_breaks_the_signature():
    service, _ = _service(order=_order())
    fields = _fields()
    fields["amount"] = "1"
    assert _body(_prepare(service, fields))["error"] == -1


def test_other_service_id_answers_minus_8():
    service, repo = _service(order=_order())
    assert _body(_prepare(service, _fields(service_id="99999")))["error"] == -8
    repo.get_by_id.assert_not_called()


def test_complete_sent_to_the_prepare_url_answers_minus_3():
    service, _ = _service(order=_order())
    assert _body(_prepare(service, _fields(action="1")))["error"] == -3


def test_unknown_action_answers_minus_3():
    service, _ = _service(order=_order())
    assert _body(_prepare(service, _fields(action="7")))["error"] == -3


# ---------------------------------------------------------------------------- Prepare

def test_prepare_success_stores_click_trans_id_and_answers_with_it():
    service, repo = _service(order=_order())
    body = _body(_prepare(service, _fields()))
    assert body == {"click_trans_id": int(CLICK_TRANS_ID), "merchant_trans_id": ORDER_ID,
                    "error": 0, "error_note": "Success", "merchant_prepare_id": int(CLICK_TRANS_ID)}
    where, data = repo.update_by.call_args.kwargs["where"], repo.update_by.call_args.kwargs["data"]
    assert where == {"id": ORDER_ID, "payment_status": OrderStatusEnum.PENDING}
    assert data["payment_intent_code"] == CLICK_TRANS_ID
    assert "payment_status" not in data  # Prepare never marks anything paid


def test_prepare_accepts_amount_with_decimals():
    service, _ = _service(order=_order())
    assert _body(_prepare(service, _fields(amount="139024.00")))["error"] == 0


@pytest.mark.parametrize("order_id", ["not-a-uuid", str(uuid.uuid4())])
def test_prepare_unknown_order_answers_minus_5(order_id):
    service, repo = _service(order=None)
    assert _body(_prepare(service, _fields(merchant_trans_id=order_id)))["error"] == -5
    repo.update_by.assert_not_called()


def test_prepare_for_a_card_order_answers_minus_5():
    service, repo = _service(order=_order(payment_type=PaymentTypeEnum.CARD))
    assert _body(_prepare(service, _fields()))["error"] == -5
    repo.update_by.assert_not_called()


def test_prepare_for_a_paid_order_answers_minus_4():
    service, _ = _service(order=_order(payment_status=OrderStatusEnum.SUCCESS))
    assert _body(_prepare(service, _fields()))["error"] == -4


def test_prepare_for_a_failed_order_answers_minus_9():
    service, _ = _service(order=_order(payment_status=OrderStatusEnum.FAILURE))
    assert _body(_prepare(service, _fields()))["error"] == -9


def test_prepare_wrong_amount_answers_minus_2():
    service, repo = _service(order=_order())
    assert _body(_prepare(service, _fields(amount="139025")))["error"] == -2
    repo.update_by.assert_not_called()


def test_prepare_without_stored_quote_answers_minus_2():
    service, _ = _service(order=_order(bundle_data=get_bundle_mock().model_dump_json()))
    assert _body(_prepare(service, _fields()))["error"] == -2


def test_prepare_with_click_error_answers_minus_9_and_leaves_order_pending():
    service, repo = _service(order=_order())
    assert _body(_prepare(service, _fields(error="-5017")))["error"] == -9
    repo.update_by.assert_not_called()


def test_prepare_losing_the_race_answers_minus_9():
    service, _ = _service(order=_order(), update_result=None)
    assert _body(_prepare(service, _fields()))["error"] == -9


def test_database_error_answers_minus_7():
    service, repo = _service(order=_order())
    repo.get_by_id.side_effect = RuntimeError("db down")
    assert _body(_prepare(service, _fields()))["error"] == -7


def test_unreadable_body_answers_minus_8():
    service, _ = _service(order=_order())
    response = asyncio.run(service.handle_prepare(_Request(raw=b"")))
    assert _body(response)["error"] == -8


# ---------------------------------------------------------------------------- Complete

def _prepared_order(**overrides) -> UserOrderModel:
    return _order(payment_intent_code=CLICK_TRANS_ID, **overrides)


def test_complete_success_claims_once_answers_0_and_queues_provisioning():
    executor = _Executor()
    service, repo = _service(order=_prepared_order(), executor=executor)
    body = _body(_complete(service, _fields(action="1")))
    assert body["error"] == 0 and body["merchant_confirm_id"] == int(CLICK_TRANS_ID)
    where, data = repo.update_by.call_args.kwargs["where"], repo.update_by.call_args.kwargs["data"]
    assert where == {"id": ORDER_ID, "payment_status": OrderStatusEnum.PENDING}
    assert data["payment_status"] == OrderStatusEnum.SUCCESS
    assert "order_status" not in data  # BundleService owns it
    assert len(executor.tasks) == 1


def test_complete_runs_provisioning_on_its_own_thread_when_the_queue_is_full(monkeypatch):
    started = []
    monkeypatch.setattr("app.services.click_callback_service.threading.Thread",
                        lambda **kw: SimpleNamespace(start=lambda: started.append(kw["name"])))
    service, _ = _service(order=_prepared_order(), executor=_Executor(accept=False))
    assert _body(_complete(service, _fields(action="1")))["error"] == 0
    assert started == ["click-provision"]


def test_duplicate_complete_answers_minus_4_and_does_not_provision_again():
    executor = _Executor()
    service, repo = _service(order=_prepared_order(payment_status=OrderStatusEnum.SUCCESS), executor=executor)
    assert _body(_complete(service, _fields(action="1")))["error"] == -4
    repo.update_by.assert_not_called()
    assert executor.tasks == []


def test_concurrent_complete_that_loses_the_claim_answers_minus_4():
    executor = _Executor()
    service, repo = _service(order=_prepared_order(), update_result=None, executor=executor)
    repo.get_by_id.side_effect = [_prepared_order(), _prepared_order(payment_status=OrderStatusEnum.SUCCESS)]
    assert _body(_complete(service, _fields(action="1")))["error"] == -4
    assert executor.tasks == []


def test_complete_with_click_error_marks_the_order_failed_and_answers_minus_9():
    service, repo = _service(order=_prepared_order())
    assert _body(_complete(service, _fields(action="1", error="-5017")))["error"] == -9
    data = repo.update_by.call_args.kwargs["data"]
    assert data["payment_status"] == OrderStatusEnum.FAILURE
    assert repo.update_by.call_args.kwargs["where"]["payment_status"] == OrderStatusEnum.PENDING


@pytest.mark.parametrize("order,fields", [
    (_order(), _fields(action="1")),                                          # Prepare never accepted
    (_prepared_order(), _fields(action="1", merchant_prepare_id="111")),      # wrong merchant_prepare_id
    (_prepared_order(), _fields(action="1", amount="1")),                     # amount differs
    (_prepared_order(payment_status=OrderStatusEnum.FAILURE), _fields(action="1")),
    (None, _fields(action="1")),                                              # order disappeared
])
def test_complete_refusals_after_payment_are_always_minus_9(order, fields):
    """Click's rule: after the money is withdrawn only 0, -4 or -9 may be answered."""
    executor = _Executor()
    service, _ = _service(order=order, executor=executor)
    assert _body(_complete(service, fields))["error"] == -9
    assert executor.tasks == []


def test_complete_with_bad_signature_still_answers_minus_1():
    service, repo = _service(order=_prepared_order())
    assert _body(_complete(service, _fields(action="1", secret="wrong")))["error"] == -1
    repo.update_by.assert_not_called()


# ---------------------------------------------------------------------------- provisioning

def test_provision_assign_buys_the_bundle_as_a_click_payment():
    bundles = MagicMock()
    bundles.buy_bundle = AsyncMock(return_value="ok")
    service, _ = _service(bundle_service=bundles)
    assert asyncio.run(service.provision(_prepared_order())) == "ok"
    assert bundles.buy_bundle.call_args.kwargs["payment_type"] == PaymentTypeEnum.CLICK


def test_provision_top_up_uses_the_stored_iccid():
    bundles = MagicMock()
    bundles.top_up_bundle = AsyncMock(return_value="ok")
    service, _ = _service(bundle_service=bundles)
    order = _prepared_order(order_type=UserOrderType.BUNDLE_TOP_UP, bundle_data=_bundle_data("8910"))
    asyncio.run(service.provision(order))
    assert bundles.top_up_bundle.call_args.kwargs["iccid"] == "8910"


def test_provision_top_up_without_iccid_is_flagged_for_review():
    refunds = MagicMock()
    service, _ = _service(refunds=refunds)
    with pytest.raises(CustomException):
        asyncio.run(service.provision(_prepared_order(order_type=UserOrderType.BUNDLE_TOP_UP)))
    assert refunds.flag_hub_failure_for_review.call_args.kwargs["payment_type"] == PaymentTypeEnum.CLICK


def test_provision_failure_result_is_flagged_for_review():
    bundles, refunds = MagicMock(), MagicMock()
    failure = OrderFulfilmentFailedException(details="Payment failed", definite=True, reason="hub refused")
    bundles.buy_bundle = AsyncMock(return_value=failure)
    service, _ = _service(bundle_service=bundles, refunds=refunds)
    assert asyncio.run(service.provision(_prepared_order())) is failure
    assert refunds.flag_hub_failure_for_review.call_args.kwargs["failure"] is failure


def test_claim_owned_columns_are_not_written_back_for_click_orders():
    from app.services.bundle_service import BundleService
    data = BundleService._BundleService__order_update_data(_prepared_order(), PaymentTypeEnum.CLICK)
    assert not CLAIM_OWNED_ORDER_FIELDS & set(data)


# ---------------------------------------------------------------------------- status on read

def _created(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def test_status_on_read_applies_only_to_enabled_click_orders(monkeypatch):
    monkeypatch.setenv("CLICK_ENABLED", "true")
    assert click_status_on_read.applies_to(_order())
    assert not click_status_on_read.applies_to(_order(payment_type=PaymentTypeEnum.CARD))
    monkeypatch.setenv("CLICK_ENABLED", "false")
    assert not click_status_on_read.applies_to(_order())


def test_recent_pending_order_answers_202():
    response = click_status_on_read.check(_order(created_at=_created(2)))
    assert response.status_code == 202


def test_paid_order_still_provisioning_answers_202():
    response = click_status_on_read.check(_order(payment_status=OrderStatusEnum.SUCCESS, created_at=_created(60)))
    assert response.status_code == 202


def test_old_pending_order_is_not_completed_and_nothing_is_written(monkeypatch):
    monkeypatch.setenv("CLICK_PAYMENT_TIMEOUT_MINUTES", "30")
    with pytest.raises(CustomException) as exc:
        click_status_on_read.check(_order(created_at=_created(31)))
    assert exc.value.name == ErrorMessages.CLICK_PAYMENT_NOT_COMPLETED


@pytest.mark.parametrize("payment,order_status", [(OrderStatusEnum.SUCCESS, OrderStatusEnum.SUCCESS),
                                                  (OrderStatusEnum.FAILURE, OrderStatusEnum.FAILURE)])
def test_final_orders_take_the_usual_path(payment, order_status):
    assert click_status_on_read.check(_order(payment_status=payment, order_status=order_status,
                                             created_at=_created(5))) is None


def test_timeout_setting_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("CLICK_PAYMENT_TIMEOUT_MINUTES", "abc")
    assert click_status_on_read.timeout_minutes() == click_status_on_read.DEFAULT_TIMEOUT_MINUTES


# ---------------------------------------------------------------------------- routes

def test_callback_routes_are_registered():
    """Read from the source: importing app.api.v1.callback builds services that reach the database."""
    import ast
    from pathlib import Path
    tree = ast.parse(Path("app/api/v1/callback.py").read_text(encoding="utf-8"))
    routes = {(dec.func.attr, dec.args[0].value, node.name)
              for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
              for dec in node.decorator_list
              if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.args}
    assert ("post", "/click/prepare", "click_prepare") in routes
    assert ("post", "/click/complete", "click_complete") in routes


# ---------------------------------------------------------------------------- return URL ending

def test_return_url_should_end_with_an_empty_parameter():
    from app.services.integration.click import is_open_ended
    assert is_open_ended("https://h/plans?order_id={order_id}&transaction_id=")
    assert not is_open_ended("https://h/plans?order_id={order_id}")
    assert not is_open_ended("https://h/plans?order_id={order_id}=")


def test_value_appended_by_click_leaves_order_id_intact():
    from urllib.parse import parse_qs, urlsplit
    from app.services.integration.click.payment_link import page_url_for_order
    page = page_url_for_order("https://h/plans?order_id={order_id}&transaction_id=", ORDER_ID) + "2045871"
    query = parse_qs(urlsplit(page).query)
    assert query["order_id"] == [ORDER_ID]
    assert query["transaction_id"] == ["2045871"]
