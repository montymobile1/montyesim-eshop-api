"""SaaS wave 2: Stripe per tenant (app/config/utils.py, callback_service.py, order_refund_service.py, user_service.py).

Multi-tenant mode: every Stripe call carries the current tenant's secret key (api_key=...), the global key is
not set, PaymentIntents / Checkout Sessions carry the tenant GUID in their metadata, and the webhook finds the
tenant from that metadata, then verifies the signature with that tenant's signing secret.
Env mode (TENANT_PROVIDER=env, the default): exactly the requests sent before (no api_key, same metadata).
No network: every Stripe call is mocked.
"""

import ast
import hashlib
import hmac
import importlib
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import stripe
from fastapi import HTTPException

from app.config import utils as stripe_utils
from app.config.helper import MissingSecretError
from app.services.callback_service import CallbackService
from app.tenancy import (TENANT_METADATA_KEY, TenantConfig, current_tenant, reset_tenant_resources,
                         set_tenant_provider, tenant_scope)

TENANT_A = TenantConfig(guid="tenant-a", settings={"STRIPE_PUBLIC_KEY": "pk_a", "STRIPE_AUTOMATIC_TAX": "false"},
                        secrets={"STRIPE_SECRET_KEY": "sk_a", "STRIPE_WEBHOOK_SECRET": "whsec_a"})
TENANT_B = TenantConfig(guid="tenant-b", settings={"STRIPE_PUBLIC_KEY": "pk_b"},
                        secrets={"STRIPE_SECRET_KEY": "sk_b", "STRIPE_WEBHOOK_SECRET": "whsec_b"})
TENANT_NO_KEYS = TenantConfig(guid="tenant-no-keys")

ROOT = Path(__file__).resolve().parents[2]


class TwoTenantProvider:
    """Multi-tenant stand-in: no default tenant."""

    def __init__(self, *tenants):
        self.tenants = {t.guid: t for t in tenants}

    def get(self, guid):
        return self.tenants.get(guid)

    def get_by_host(self, host):
        return None

    def get_by_reseller_id(self, reseller_id):
        return None

    def list_live(self):
        return [t for t in self.tenants.values() if t.is_live]

    def default_tenant(self):
        return None


@pytest.fixture(autouse=True)
def fresh_provider(monkeypatch):
    monkeypatch.delenv("TENANT_PROVIDER", raising=False)
    monkeypatch.delenv("TENANT_GUID", raising=False)
    set_tenant_provider(None)
    reset_tenant_resources()
    yield
    set_tenant_provider(None)
    reset_tenant_resources()


@pytest.fixture
def multi_tenant():
    set_tenant_provider(TwoTenantProvider(TENANT_A, TENANT_B, TENANT_NO_KEYS))


def _order(**kw):
    values = dict(id="order-1", amount=1000, modified_amount=None, bundle_id="bundle-1", order_type="assign")
    values.update(kw)
    return SimpleNamespace(**values)


@pytest.fixture
def fake_stripe():
    customer = SimpleNamespace(id="cus_1")
    with patch.object(stripe.Customer, "list", return_value={"data": [customer]}) as list_, \
            patch.object(stripe.Customer, "create", return_value=customer) as create_customer, \
            patch.object(stripe.PaymentIntent, "create", return_value=SimpleNamespace(id="pi_1")) as create_pi, \
            patch.object(stripe.checkout.Session, "create", return_value=SimpleNamespace(id="cs_1")) as session, \
            patch.object(stripe.EphemeralKey, "create", return_value=SimpleNamespace(secret="ek")) as ephemeral:
        yield SimpleNamespace(list=list_, create_customer=create_customer, create_pi=create_pi, session=session,
                              ephemeral=ephemeral)


# --- request options / metadata helpers -------------------------------------------------------------------

def test_env_mode_request_options_are_empty_and_metadata_unchanged():
    metadata = {"order_id": "1"}
    assert stripe_utils.stripe_request_options() == {}
    assert stripe_utils.with_tenant_metadata(metadata) is metadata


def test_multi_tenant_request_options_use_the_current_tenant_key(multi_tenant):
    with tenant_scope(TENANT_A):
        assert stripe_utils.stripe_request_options() == {"api_key": "sk_a"}
        assert stripe_utils.with_tenant_metadata({"order_id": "1"}) == {"order_id": "1",
                                                                         TENANT_METADATA_KEY: "tenant-a"}
    with tenant_scope(TENANT_B):
        assert stripe_utils.stripe_request_options() == {"api_key": "sk_b"}


def test_multi_tenant_missing_key_fails_instead_of_using_another_key(multi_tenant):
    with tenant_scope(TENANT_NO_KEYS):
        with pytest.raises(MissingSecretError):
            stripe_utils.stripe_request_options()


def test_automatic_tax_flag_per_tenant(multi_tenant, monkeypatch):
    monkeypatch.setenv("STRIPE_AUTOMATIC_TAX", "true")  # the shared backend's env is not read
    with tenant_scope(TENANT_A):
        assert stripe_utils.is_stripe_automatic_tax_enabled() is False
    with tenant_scope(TenantConfig(guid="t", settings={"STRIPE_AUTOMATIC_TAX": "yes"})):
        assert stripe_utils.is_stripe_automatic_tax_enabled() is True


def test_env_mode_automatic_tax_reads_the_environment(monkeypatch):
    monkeypatch.setenv("STRIPE_AUTOMATIC_TAX", "TRUE")
    assert stripe_utils.is_stripe_automatic_tax_enabled() is True
    monkeypatch.delenv("STRIPE_AUTOMATIC_TAX")
    assert stripe_utils.is_stripe_automatic_tax_enabled() is False


def test_global_key_is_not_set_in_multi_tenant_mode(multi_tenant):
    """Re-importing utils in multi-tenant mode leaves stripe.api_key empty (a forgotten call fails)."""
    saved = stripe.api_key
    try:
        importlib.reload(stripe_utils)
        assert stripe.api_key is None
        set_tenant_provider(None)  # back to env mode
        importlib.reload(stripe_utils)
        assert stripe.api_key == stripe_utils.STRIPE_SECRET_KEY
    finally:
        stripe.api_key = saved


# --- payment creation ---------------------------------------------------------------------------------------

def test_env_mode_payment_intent_request_unchanged(fake_stripe, monkeypatch):
    monkeypatch.delenv("STRIPE_AUTOMATIC_TAX", raising=False)
    metadata = {"order_id": "order-1", "env": "DEV"}
    stripe_utils.create_payment_intent(_order(), "a@b.c", metadata=metadata, rate=1.0, currency="usd")
    fake_stripe.list.assert_called_once_with(email="a@b.c")
    kwargs = fake_stripe.create_pi.call_args.kwargs
    assert "api_key" not in kwargs
    assert kwargs["metadata"] is metadata
    assert TENANT_METADATA_KEY not in kwargs["metadata"]


def test_multi_tenant_payment_intent_uses_tenant_key_and_metadata(fake_stripe, multi_tenant):
    with tenant_scope(TENANT_A):
        stripe_utils.create_payment_intent(_order(), "a@b.c", metadata={"order_id": "order-1"}, rate=1.0,
                                           currency="usd")
    fake_stripe.list.assert_called_once_with(email="a@b.c", api_key="sk_a")
    kwargs = fake_stripe.create_pi.call_args.kwargs
    assert kwargs["api_key"] == "sk_a"
    assert kwargs["metadata"] == {"order_id": "order-1", TENANT_METADATA_KEY: "tenant-a"}


def test_multi_tenant_wallet_top_up_intent(fake_stripe, multi_tenant):
    with tenant_scope(TENANT_B):
        stripe_utils.create_wallet_top_up_intent("a@b.c", 500, "usd", metadata={"user_wallet_id": "w"})
    kwargs = fake_stripe.create_pi.call_args.kwargs
    assert kwargs["api_key"] == "sk_b"
    assert kwargs["metadata"] == {"user_wallet_id": "w", TENANT_METADATA_KEY: "tenant-b"}


def test_multi_tenant_ephemeral_key(fake_stripe, multi_tenant):
    with tenant_scope(TENANT_A):
        stripe_utils.create_payment_ephemeral("cus_1")
    fake_stripe.ephemeral.assert_called_once_with(customer="cus_1", stripe_version="2024-09-30.acacia",
                                                  api_key="sk_a")


def _checkout(**kw):
    return stripe_utils.create_hosted_checkout_session(
        user_email="a@b.c", amount=1000, currency="usd", product_name="Bundle", metadata={"order_id": "o1"},
        success_url="https://s", cancel_url="https://c", expires_at=123, idempotency_key="mcp-card-o1", **kw)


def test_env_mode_checkout_session_unchanged(fake_stripe):
    _checkout()
    kwargs = fake_stripe.session.call_args.kwargs
    assert "api_key" not in kwargs
    assert kwargs["metadata"] == {"order_id": "o1"}
    assert kwargs["payment_intent_data"]["metadata"] == {"order_id": "o1"}


def test_multi_tenant_checkout_session_carries_tenant(fake_stripe, multi_tenant):
    with tenant_scope(TENANT_B):
        _checkout()
    kwargs = fake_stripe.session.call_args.kwargs
    expected = {"order_id": "o1", TENANT_METADATA_KEY: "tenant-b"}
    assert kwargs["api_key"] == "sk_b"
    assert kwargs["metadata"] == expected
    assert kwargs["payment_intent_data"]["metadata"] == expected  # the webhook reads the PaymentIntent


def test_concurrent_tenants_never_share_a_key(fake_stripe, multi_tenant):
    seen = {}
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def pay(tenant):
        with tenant_scope(tenant):
            barrier.wait()
            for _ in range(20):
                stripe_utils.create_payment_intent(_order(), f"{tenant.guid}@x", metadata={}, rate=1.0,
                                                   currency="usd")

    def record(**kwargs):
        with lock:
            seen.setdefault(kwargs["metadata"][TENANT_METADATA_KEY], set()).add(kwargs["api_key"])
        return SimpleNamespace(id="pi")

    fake_stripe.create_pi.side_effect = record
    threads = [threading.Thread(target=pay, args=(t,)) for t in (TENANT_A, TENANT_B)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert seen == {"tenant-a": {"sk_a"}, "tenant-b": {"sk_b"}}


# --- every Stripe call in the payment code passes the request options -------------------------------------

STRIPE_FILES = ["app/config/utils.py", "app/services/callback_service.py", "app/services/order_refund_service.py",
                "app/services/user_service.py", "app/services/mcp_card_service.py"]


def _stripe_calls(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            root = node.func
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name) and root.id == "stripe":
                yield node


@pytest.mark.parametrize("relative", STRIPE_FILES)
def test_every_stripe_call_passes_the_tenant_options(relative):
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    for call in _stripe_calls(tree):
        if call.func.attr == "construct_event":
            continue  # signature check only, no request to Stripe (env mode keeps today's exact call)
        spread = [kw.value for kw in call.keywords if kw.arg is None]
        assert any(isinstance(v, ast.Call) and getattr(v.func, "id", None) == "stripe_request_options"
                   for v in spread), f"{relative}:{call.lineno} calls Stripe without **stripe_request_options()"


# --- webhook ------------------------------------------------------------------------------------------------

def _event(metadata, event_type="payment_intent.succeeded"):
    return json.dumps({"id": "evt_1", "object": "event", "type": event_type,
                       "data": {"object": {"id": "pi_1", "object": "payment_intent", "metadata": metadata}}})


def _sign(payload: str, secret: str) -> str:
    timestamp = int(time.time())
    signature = hmac.new(secret.encode(), f"{timestamp}.{payload}".encode(), hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={signature}"


class FakeRequest:
    def __init__(self, payload: str, signature: str):
        self._payload = payload.encode()
        self.headers = {"stripe-signature": signature}

    async def body(self):
        return self._payload


@pytest.fixture
def webhook_service():
    service = object.__new__(CallbackService)
    tasks = []
    handled = []
    service._CallbackService__task_executor = SimpleNamespace(add_task=lambda task: tasks.append(task) or True)

    def handle(event):
        handled.append((current_tenant().guid, event.get("type")))

    service._CallbackService__handle_payment_webhook_data = handle
    return SimpleNamespace(service=service, tasks=tasks, handled=handled)


def _call(service, payload, signature):
    import asyncio
    return asyncio.run(service.handle_payment_webhook(FakeRequest(payload, signature)))


def test_webhook_verified_with_the_tenant_secret_and_handled_in_its_scope(webhook_service, multi_tenant):
    payload = _event({"order_id": "o1", TENANT_METADATA_KEY: "tenant-a"})
    _call(webhook_service.service, payload, _sign(payload, "whsec_a"))
    assert len(webhook_service.tasks) == 1
    webhook_service.tasks[0]()  # the executor thread has no tenant: the task carries it
    assert webhook_service.handled == [("tenant-a", "payment_intent.succeeded")]


def test_webhook_signed_by_another_tenant_is_rejected(webhook_service, multi_tenant):
    payload = _event({TENANT_METADATA_KEY: "tenant-a"})
    with pytest.raises(HTTPException) as error:
        _call(webhook_service.service, payload, _sign(payload, "whsec_b"))
    assert error.value.status_code == 400 and error.value.detail == "Invalid signature"
    assert webhook_service.tasks == []


def test_webhook_unknown_tenant_is_rejected(webhook_service, multi_tenant):
    payload = _event({TENANT_METADATA_KEY: "nobody"})
    with pytest.raises(HTTPException) as error:
        _call(webhook_service.service, payload, _sign(payload, "whsec_a"))
    assert error.value.status_code == 400 and error.value.detail == "Unknown tenant"


def test_webhook_handled_event_without_tenant_is_rejected(webhook_service, multi_tenant):
    payload = _event({"order_id": "o1"})
    with pytest.raises(HTTPException) as error:
        _call(webhook_service.service, payload, _sign(payload, "whsec_a"))
    assert error.value.detail == "Unknown tenant"


def test_webhook_ignored_event_without_tenant_is_acknowledged(webhook_service, multi_tenant):
    payload = _event({}, event_type="charge.succeeded")
    _call(webhook_service.service, payload, "t=1,v1=bad")
    assert webhook_service.tasks == []


def test_webhook_invalid_json_is_rejected(webhook_service, multi_tenant):
    with pytest.raises(HTTPException) as error:
        _call(webhook_service.service, "not json", "t=1,v1=x")
    assert error.value.detail == "Invalid payload"


def test_webhook_tenant_without_signing_secret(webhook_service, multi_tenant):
    payload = _event({TENANT_METADATA_KEY: "tenant-no-keys"})
    with pytest.raises(HTTPException) as error:
        _call(webhook_service.service, payload, "t=1,v1=x")
    assert error.value.status_code == 500


def test_env_mode_webhook_uses_the_global_secret_exactly_as_before(webhook_service):
    from app.services import callback_service as module
    payload = _event({"order_id": "o1"})
    event = {"type": "payment_intent.succeeded"}
    with patch.object(module.stripe.Webhook, "construct_event", return_value=event) as construct:
        _call(webhook_service.service, payload, "sig")
    construct.assert_called_once_with(payload.encode(), "sig", module.STRIPE_WEBHOOK_SECRET)
    assert len(webhook_service.tasks) == 1


# --- refunds / cancel -------------------------------------------------------------------------------------

def test_multi_tenant_order_refund_service_is_per_tenant(multi_tenant):
    service = object.__new__(CallbackService)
    service._CallbackService__order_refund_service = None
    with patch("app.services.callback_service.OrderRefundService", side_effect=lambda: MagicMock()):
        with tenant_scope(TENANT_A):
            first = service._CallbackService__refunds()
            assert service._CallbackService__refunds() is first
        with tenant_scope(TENANT_B):
            assert service._CallbackService__refunds() is not first
