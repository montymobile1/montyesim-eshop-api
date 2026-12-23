"""SaaS final end-to-end tests: payments and bundle checkout (Stripe, LinkAja and their callbacks) through the
REAL app (app.main) in multi-tenant mode.

Three tenants from a temporary tenants file (TENANT_PROVIDER=file): A and B live, C suspended. Each has its own
Supabase project (one in-memory database per tenant), its own Stripe keys (sk_a / whsec_a, ...) and, for A and
B, its own LinkAja merchant (merchant id, rate, RSA keys, notify URL with /t/{guid}/). Proves that:

  * card checkout (POST /api/v1/user/bundle/assign): the Stripe customer, PaymentIntent and ephemeral key are
    created with the calling tenant's secret key (api_key=sk_a / sk_b, the global stripe.api_key stays None),
    the order is written to that tenant's database only, the PaymentIntent metadata has exactly the
    single-tenant keys (no tenant key), and the response carries the tenant's publishable key;
  * Stripe webhook (POST /t/{guid}/api/v1/callback/payment-webhook): a payment_intent.succeeded event signed
    with whsec_a is verified with A's secret and fulfilled (eSIM Hub order with A's Hub account, order, profile
    and bundle rows) in A's database only; the same payload on B's URL is refused (bad signature) and changes
    nothing; without the /t/ prefix -> 400 tenant_required; a suspended tenant still gets its webhook;
  * wallet top-up: the intent is created with the tenant's key, and its webhook credits the tenant's wallet only;
  * concurrent A/B checkouts never use the other tenant's Stripe key or database;
  * LinkAja: payment creation uses the tenant's LinkAja config (base URL, merchant, rate, notify URL with its
    own /t/{guid}/, token signed with its own RSA key); a notify signed with the tenant's LinkAja key on
    /t/{guid}/api/v1/callback/linkaja claims and provisions the order in that tenant's database only; the same
    notify on the other tenant's URL is refused.

Faked (no network): Supabase create_client (in-memory database per project, with insert/update/upsert/delete
and the filters the repositories use), the banned-user check (httpx.get), every other httpx.AsyncClient (the
LinkAja HTTP API: answers token and payment creation, records each request), the eSIM Hub service methods
get_bundle_by_id and create_reseller_order (patched on the freshly imported EsimHubService class, they record
the Hub account of the instance), the Stripe resource methods (Customer.list/create, PaymentIntent.create,
EphemeralKey.create, Refund.create: record their kwargs), and FCMService.send_notification_to_user_from_template.
Stripe webhook signatures are REAL (HMAC with the tenant's whsec, verified by the stripe library); LinkAja
signatures are REAL RSA (keys generated when the module is imported; the notify is signed as LinkAja would).

Like test_wave3a_multitenant_app.py, this module imports a FRESH copy of the app package in multi-tenant mode and
restores the previously imported modules afterwards (provider state reset).
"""

import asyncio
import base64
import copy
import hashlib
import hmac
import importlib
import json
import random
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
import stripe
import supabase
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

REAL_ASYNC_CLIENT = httpx.AsyncClient

GUID_A, GUID_B, GUID_C = "tenant-a", "tenant-b", "tenant-c"
URL_A, URL_B, URL_C = ("https://tenant-a.supabase.example", "https://tenant-b.supabase.example",
                       "https://tenant-c.supabase.example")
KEYS = {URL_A: "supabase-key-a", URL_B: "supabase-key-b", URL_C: "supabase-key-c"}
HUB_TENANT = {GUID_A: "hub-tenant-a", GUID_B: "hub-tenant-b", GUID_C: "hub-tenant-c"}
LINKAJA_BASE = {GUID_A: "https://linkaja-a.example", GUID_B: "https://linkaja-b.example"}
API = "https://api.example"
BUNDLE_PRICE = {"hub-tenant-a": 5.0, "hub-tenant-b": 7.0, "hub-tenant-c": 9.0}  # each Hub account's price
USERS = {URL_A: {"token-a": "user-a"}, URL_B: {"token-b": "user-b"}, URL_C: {"token-c": "user-c"}}
USER_OF = {GUID_A: ("user-a", "token-a"), GUID_B: ("user-b", "token-b"), GUID_C: ("user-c", "token-c")}
URL_OF = {GUID_A: URL_A, GUID_B: URL_B, GUID_C: URL_C}


# --- RSA keys (LinkAja): per tenant, the merchant's key (signs the token request) and LinkAja's notify key ----

def _new_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _private_pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


def _public_pem(key):
    return key.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo).decode()


MERCHANT_KEY = {GUID_A: _new_key(), GUID_B: _new_key()}
LINKAJA_NOTIFY_KEY = {GUID_A: _new_key(), GUID_B: _new_key()}  # LinkAja's private key per merchant
LINKAJA_RATE = {GUID_A: "16000", GUID_B: "15000"}


def _linkaja(guid, merchant):
    settings = {
        "LINKAJA_ENABLED": "true", "LINKAJA_BASE_URL": LINKAJA_BASE[guid], "LINKAJA_CLIENT_ID": f"client-{guid}",
        "LINKAJA_MERCHANT_ID": merchant, "LINKAJA_PARTNER_ID": f"partner-{guid}", "LINKAJA_CHANNEL_ID": "95221",
        "LINKAJA_TERMINAL_ID": f"terminal-{guid}", "LINKAJA_TERMINAL_NAME": f"Terminal {guid}",
        "LINKAJA_USD_TO_IDR_RATE": LINKAJA_RATE[guid],
        "LINKAJA_NOTIFY_URL": f"{API}/t/{guid}/api/v1/callback/linkaja",
        "LINKAJA_AUTH_PATH": "/snap/v1.0/access-token/b2b", "LINKAJA_CREATE_PAYMENT_PATH": "/snap/v1.0/debit/payment",
    }
    secrets = {"LINKAJA_CLIENT_SECRET": f"client-secret-{guid}",
               "LINKAJA_PRIVATE_KEY": _private_pem(MERCHANT_KEY[guid]),
               "LINKAJA_NOTIFY_PUBLIC_KEY": _public_pem(LINKAJA_NOTIFY_KEY[guid])}
    return settings, secrets


def _tenant(guid, status, url, sk, whsec, pk, linkaja=None):
    settings = {"SUPABASE_URL": url, "ESIM_HUB_BASE_URL": f"https://hub-{guid}.example",
                "STRIPE_PUBLIC_KEY": pk, "MERCHANT_DISPLAY_NAME": f"Shop {guid}"}
    secrets = {"SUPABASE_KEY": KEYS[url], "ESIM_HUB_API_KEY": f"hub-key-{guid}",
               "ESIM_HUB_TENANT_KEY": HUB_TENANT[guid], "RESELLER_ID": f"reseller-{guid}",
               "STRIPE_SECRET_KEY": sk, "STRIPE_WEBHOOK_SECRET": whsec}
    if linkaja:
        settings.update(linkaja[0])
        secrets.update(linkaja[1])
    return {"guid": guid, "status": status, "settings_version": 1, "settings": settings, "secrets": secrets}


TENANTS = {"tenants": [
    _tenant(GUID_A, "live", URL_A, "sk_a", "whsec_a", "pk_a", _linkaja(GUID_A, "merchant-a")),
    _tenant(GUID_B, "live", URL_B, "sk_b", "whsec_b", "pk_b", _linkaja(GUID_B, "merchant-b")),
    _tenant(GUID_C, "suspended", URL_C, "sk_c", "whsec_c", "pk_c"),
]}
WEBHOOK_SECRET = {GUID_A: "whsec_a", GUID_B: "whsec_b", GUID_C: "whsec_c"}
SECRET_KEY = {GUID_A: "sk_a", GUID_B: "sk_b", GUID_C: "sk_c"}


# --- recorder and in-memory databases ---------------------------------------------------------------------

_lock = threading.RLock()


class Recorder:
    NAMES = ("created", "writes", "stripe", "hub", "linkaja", "push")

    def __init__(self):
        for name in self.NAMES:
            setattr(self, name, [])

    def add(self, name, value):
        with _lock:
            getattr(self, name).append(value)

    def clear(self):
        with _lock:
            for name in self.NAMES:
                getattr(self, name).clear()


REC = Recorder()
DATABASES: dict = {}
INT_ID_TABLES = {"user_profile_bundle"}  # bigint primary keys
COLUMN_DEFAULTS = {"user_order": {"payment_status": "pending", "order_status": "pending"}}  # as the real schema


def _bundle_json(price, code="bundle-1"):
    return json.dumps({
        "display_title": "Bundle", "display_subtitle": "1GB", "bundle_code": code,
        "bundle_category": {"type": "COUNTRY", "title": "Country", "code": "COUNTRY"}, "bundle_region": [],
        "bundle_marketing_name": "Bundle", "bundle_name": f"Bundle {code}", "count_countries": 1,
        "currency_code": "USD", "gprs_limit_display": "1 GB", "original_price": price, "price": price,
        "price_display": f"{price} USD", "unlimited": False, "validity": 7, "validity_display": "7 days",
        "countries": [], "is_stockable": True, "is_active": True})


def _seed():
    """Fresh databases: per tenant one user (users_copy) and one USD wallet of 10."""
    with _lock:
        DATABASES.clear()
        for guid, url in URL_OF.items():
            user_id = USER_OF[guid][0]
            DATABASES[url] = {
                "users_copy": [{"id": user_id, "email": f"{user_id}@example.com",
                                "metadata": {"msisdn": "", "language": "en"}}],
                "user_wallet": [{"id": f"wallet-{guid}", "user_id": user_id, "amount": 10.0, "currency": "USD"}],
            }


def _now():
    return datetime.now(timezone.utc).isoformat()


def _matches(row, filters):
    for op, key, value in filters:
        current = row.get(key)
        if op == "eq" and str(current) != str(value):
            return False
        if op == "neq" and str(current) == str(value):
            return False
        if op == "in" and str(current) not in [str(v) for v in value]:
            return False
        if op == "is" and not (current is None if str(value).lower() == "null" else str(current) == str(value)):
            return False
        if op in ("gte", "gt", "lte", "lt"):
            if current is None:
                return False
            a, b = str(current), str(value)
            if not {"gte": a >= b, "gt": a > b, "lte": a <= b, "lt": a < b}[op]:
                return False
    return True


class FakeQuery:
    def __init__(self, url, table):
        self.url, self.table, self.op, self.payload, self.filters, self.on_conflict = url, table, "select", None, [], None

    def select(self, *args, **kwargs):
        if self.op not in ("insert", "upsert", "update", "delete"):  # .insert(...).select() keeps the insert
            self.op = "select"
        return self

    def insert(self, data, **kwargs):
        self.op, self.payload = "insert", data
        return self

    def upsert(self, data, on_conflict=None, **kwargs):
        self.op, self.payload, self.on_conflict = "upsert", data, on_conflict
        return self

    def update(self, data, **kwargs):
        self.op, self.payload = "update", data
        return self

    def delete(self, **kwargs):
        self.op = "delete"
        return self

    def _add(self, op, key, value):
        self.filters.append((op, key, value))
        return self

    def eq(self, key, value):
        return self._add("eq", key, value)

    def neq(self, key, value):
        return self._add("neq", key, value)

    def gte(self, key, value):
        return self._add("gte", key, value)

    def gt(self, key, value):
        return self._add("gt", key, value)

    def lte(self, key, value):
        return self._add("lte", key, value)

    def lt(self, key, value):
        return self._add("lt", key, value)

    def in_(self, key, values):
        return self._add("in", key, list(values))

    def is_(self, key, value):
        return self._add("is", key, value)

    def filter(self, key, op, value):
        if op == "in":
            return self._add("in", key, [v.strip() for v in str(value).strip("()").split(",")])
        return self._add(op, key, value)

    def __getattr__(self, name):  # limit, offset, order, range, ...: no effect on the fake
        return lambda *args, **kwargs: self

    def execute(self):
        time.sleep(random.uniform(0, 0.002))  # let concurrent requests interleave
        with _lock:
            rows = DATABASES[self.url].setdefault(self.table, [])
            if self.op == "select":
                found = [copy.deepcopy(r) for r in rows if _matches(r, self.filters)]
                return SimpleNamespace(data=found, count=len(found))
            REC.add("writes", (self.url, self.table, self.op))
            if self.op in ("insert", "upsert"):
                items = self.payload if isinstance(self.payload, list) else [self.payload]
                out = []
                for item in items:
                    item = json.loads(json.dumps(item, default=str))
                    existing = None
                    if self.op == "upsert":
                        keys = [k.strip() for k in (self.on_conflict or "id").split(",")]
                        existing = next((r for r in rows if all(str(r.get(k)) == str(item.get(k)) for k in keys)),
                                        None)
                    if existing is not None:
                        existing.update(item)
                        out.append(copy.deepcopy(existing))
                        continue
                    item.setdefault("id", len(rows) + 1 if self.table in INT_ID_TABLES else str(uuid.uuid4()))
                    item.setdefault("created_at", _now())
                    for column, value in COLUMN_DEFAULTS.get(self.table, {}).items():
                        item.setdefault(column, value)
                    rows.append(item)
                    out.append(copy.deepcopy(item))
                return SimpleNamespace(data=out, count=len(out))
            matched = [r for r in rows if _matches(r, self.filters)]
            if self.op == "update":
                data = json.loads(json.dumps(self.payload, default=str))
                for r in matched:
                    r.update(data)
            else:
                for r in matched:
                    rows.remove(r)
            return SimpleNamespace(data=[copy.deepcopy(r) for r in matched], count=len(matched))


class FakeAuth:
    def __init__(self, url):
        self.url = url

    def get_user(self, jwt=None):
        user_id = USERS[self.url].get(jwt)
        if user_id is None:
            raise RuntimeError("invalid token for this project")
        return SimpleNamespace(user=SimpleNamespace(id=user_id, email=f"{user_id}@example.com", is_anonymous=False,
                                                    user_metadata={"email_verified": True}))


class FakeSupabase:
    def __init__(self, url, key):
        assert KEYS[url] == key, "a project was opened with another tenant's key"
        self.url = url
        self.auth = FakeAuth(url)

    def table(self, name):
        return FakeQuery(self.url, str(name))

    def rpc(self, name, params=None):
        return FakeQuery(self.url, f"rpc:{name}")


def fake_create_client(url, key, options=None):
    REC.add("created", (url, key))
    return FakeSupabase(url, key)


def fake_httpx_get(url, headers=None, timeout=None):  # banned-user check
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"banned_until": None})


# --- LinkAja HTTP API ---------------------------------------------------------------------------------------

class FakeHttpClient:
    """Every httpx.AsyncClient except the test's own ASGI client: the LinkAja API (chosen by base URL)."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def request(self, method, url, headers=None, params=None, content=None, **kwargs):
        guid = next((g for g, base in LINKAJA_BASE.items() if url.startswith(base)), None)
        if guid is None:
            raise AssertionError(f"unexpected outbound HTTP call to {url}")
        body = kwargs["json"] if kwargs.get("json") is not None else json.loads(content or b"{}")
        REC.add("linkaja", SimpleNamespace(guid=guid, url=url, headers=dict(headers or {}), body=body))
        await asyncio.sleep(random.uniform(0, 0.003))
        if url.endswith("/access-token/b2b"):
            payload = {"responseCode": "2007300", "accessToken": f"token-of-{guid}", "expiresIn": "900"}
        else:
            ref = f"ref-{guid}-{body['partnerReferenceNo']}"
            payload = {"responseCode": "2005400", "referenceNo": ref,
                       "appRedirectUrl": f"{LINKAJA_BASE[guid]}/pay/{ref}"}
        return SimpleNamespace(status_code=200, json=lambda: payload, headers={"content-type": "application/json"})


def async_client_factory(*args, **kwargs):
    if "transport" in kwargs:  # the test's own ASGI client
        return REAL_ASYNC_CLIENT(*args, **kwargs)
    return FakeHttpClient(*args, **kwargs)


# --- fresh multi-tenant app -----------------------------------------------------------------------------------

def _app_module_names():
    return [name for name in sys.modules if name == "app" or name.startswith("app.")]


@pytest.fixture(scope="module")
def mt(tmp_path_factory):
    """A fresh app.main imported in multi-tenant mode, started (lifespan) with TestClient."""
    from fastapi.testclient import TestClient

    tenants_file = tmp_path_factory.mktemp("final_payments") / "tenants.json"
    tenants_file.write_text(json.dumps(TENANTS), encoding="utf-8")

    saved_modules = {name: sys.modules[name] for name in _app_module_names()}
    if "app.tenancy" in saved_modules:  # leave the previously imported (single-tenant) app clean
        saved_modules["app.tenancy"].set_tenant_provider(None)
        saved_modules["app.tenancy"].reset_tenant_resources()
    for name in saved_modules:
        del sys.modules[name]

    saved_api_key = stripe.api_key
    mp = pytest.MonkeyPatch()
    mp.setenv("TENANT_PROVIDER", "file")
    mp.setenv("TENANT_CONFIG_FILE", str(tenants_file))
    mp.setenv("SYSTEM_CURRENCY", "USD")
    mp.setenv("ENVIRONMENT", "DEV")
    mp.setenv("LINKAJA_RECONCILE_ENABLED", "false")  # no background reconciliation job during the tests
    # the shared backend's own Stripe values: never used for a tenant in multi-tenant mode
    mp.setenv("STRIPE_SECRET_KEY", "sk_shared_backend")
    mp.setenv("STRIPE_WEBHOOK_SECRET", "whsec_shared_backend")
    mp.setenv("STRIPE_PUBLIC_KEY", "pk_shared_backend")
    for name in ("TENANT_GUID", "TENANT_HOST_CHECK_ENABLED", "LINKAJA_ENABLED", "STRIPE_AUTOMATIC_TAX"):
        mp.delenv(name, raising=False)
    mp.setattr(supabase, "create_client", fake_create_client)  # bound by app.config.config at its import
    mp.setattr(httpx, "AsyncClient", async_client_factory)
    mp.setattr(httpx, "get", fake_httpx_get)
    tenancy = None
    try:
        _seed()
        main = importlib.import_module("app.main")
        tenancy = importlib.import_module("app.tenancy")
        assert not tenancy.is_env_mode()
        hub_module = importlib.import_module("app.services.integration.esim_hub_service")
        push_module = importlib.import_module("app.config.push_notification_manager")
        task_module = importlib.import_module("app.services.task_executor")
        home_schemas = importlib.import_module("app.schemas.home")

        async def fake_get_bundle_by_id(self, bundle_id, currency_code=None):
            tenant_key = self._EsimHubService__tenant_key
            REC.add("hub", ("get_bundle_by_id", tenant_key, bundle_id))
            return home_schemas.BundleDTO.model_validate_json(_bundle_json(BUNDLE_PRICE[tenant_key], bundle_id))

        async def fake_create_reseller_order(self, bundle_code, order_id, user, **kwargs):
            tenant_key = self._EsimHubService__tenant_key
            REC.add("hub", ("create_reseller_order", tenant_key, order_id))
            return SimpleNamespace(orderId=f"hub-order-{tenant_key}", iccid=f"iccid-{tenant_key}",
                                   validityData="7", smdpAdress="smdp.example", activationCode="LPA:1$x",
                                   allowTopup=True)

        def fake_push(self, *args, user_id=None, **kwargs):
            REC.add("push", (tenancy.current_tenant().guid, user_id))

        mp.setattr(hub_module.EsimHubService, "get_bundle_by_id", fake_get_bundle_by_id)
        mp.setattr(hub_module.EsimHubService, "create_reseller_order", fake_create_reseller_order)
        mp.setattr(push_module.FCMService, "send_notification_to_user_from_template", fake_push)
        with TestClient(main.esim_app) as client:
            yield SimpleNamespace(main=main, tenancy=tenancy, client=client, tasks=task_module.TaskExecutor)
    finally:
        if tenancy is not None:
            tenancy.set_tenant_provider(None)
            tenancy.reset_tenant_resources()
        mp.undo()
        stripe.api_key = saved_api_key
        for name in _app_module_names():
            del sys.modules[name]
        sys.modules.update(saved_modules)


@pytest.fixture(autouse=True)
def fresh_state(mt):
    _seed()
    REC.clear()
    yield
    _wait_for_tasks(mt)


def _wait_for_tasks(mt, timeout=10.0):
    """Background work (TaskExecutor queue) of the webhook / notify: wait until it is done."""
    queue = mt.tasks._queue
    if queue is None:
        return
    deadline = time.time() + timeout
    while queue.unfinished_tasks and time.time() < deadline:
        time.sleep(0.01)
    assert not queue.unfinished_tasks, "background tasks did not finish"


# --- Stripe fakes ---------------------------------------------------------------------------------------------

@pytest.fixture
def fake_stripe(monkeypatch):
    counter = iter(range(1, 10_000))

    def recorder(name, result):
        def call(*args, **kwargs):
            REC.add("stripe", (name, dict(kwargs)))
            return result(*args, **kwargs)
        return call

    def customer_list(*args, **kwargs):
        return {"data": [SimpleNamespace(id=f"cus_{kwargs.get('api_key')}")]}

    def payment_intent(*args, **kwargs):
        return SimpleNamespace(id=f"pi_{next(counter)}_{kwargs.get('api_key')}", customer=kwargs["customer"],
                               client_secret="pi_secret", livemode=False, amount=kwargs["amount"])

    monkeypatch.setattr(stripe.Customer, "list", recorder("Customer.list", customer_list))
    monkeypatch.setattr(stripe.Customer, "create", recorder("Customer.create",
                                                            lambda **kw: SimpleNamespace(id="cus_new")))
    monkeypatch.setattr(stripe.PaymentIntent, "create", recorder("PaymentIntent.create", payment_intent))
    monkeypatch.setattr(stripe.EphemeralKey, "create", recorder("EphemeralKey.create",
                                                                lambda **kw: SimpleNamespace(secret="ek_secret")))
    monkeypatch.setattr(stripe.Refund, "create", recorder("Refund.create", lambda **kw: SimpleNamespace(id="re_1")))
    return REC.stripe


# --- helpers --------------------------------------------------------------------------------------------------

def _headers(guid, **extra):
    user_id, token = USER_OF[guid]
    return {"X-Tenant-Id": guid, "x-device-id": "device-1", "Authorization": f"Bearer {token}",
            "X-Currency": "USD", **extra}


def _assign_body(payment_type="Card", bundle_code="bundle-1"):
    return {"bundle_code": bundle_code, "related_search": {"region": None, "countries": []}, "promo_code": None,
            "affiliate_code": None, "payment_type": payment_type}


def _rows(url, table):
    with _lock:
        return copy.deepcopy(DATABASES[url].get(table, []))


def _written_projects():
    return {url for url, _, _ in REC.writes}


def _stripe_event(order, event_type="payment_intent.succeeded", pi_id="pi_test_1"):
    meta = {"order_id": order["id"], "user_id": order["user_id"], "device_id": "device-1",
            "bundle_code": order.get("bundle_id"), "order_type": order["order_type"], "env": "DEV",
            "rule_id": "0", "amount": str(int(order["amount"]))}
    return json.dumps({"id": f"evt_{uuid.uuid4().hex}", "object": "event", "type": event_type,
                       "data": {"object": {"id": pi_id, "object": "payment_intent", "metadata": meta}}}).encode()


def _stripe_signature(payload: bytes, secret: str) -> str:
    timestamp = int(time.time())
    signed = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={signed}"


def _post_webhook(mt, path, payload, secret):
    return mt.client.post(path, content=payload, headers={"stripe-signature": _stripe_signature(payload, secret),
                                                          "content-type": "application/json"})


def _seed_card_order(guid, order_id=None):
    url, user_id = URL_OF[guid], USER_OF[guid][0]
    price = BUNDLE_PRICE[HUB_TENANT[guid]]
    order = {"id": order_id or str(uuid.uuid4()), "user_id": user_id, "bundle_id": "bundle-1",
             "order_type": "Assign", "amount": int(price * 100), "modified_amount": int(price * 100),
             "currency": "USD", "bundle_data": _bundle_json(price), "searched_countries": "{}",
             "payment_type": "Card", "payment_status": "pending", "order_status": "pending",
             "payment_intent_code": "pi_test_1", "created_at": _now()}
    with _lock:
        DATABASES[url].setdefault("user_order", []).append(order)
    return order


def _checkout(mt, guid, payment_type="Card"):
    return mt.client.post("/api/v1/user/bundle/assign", json=_assign_body(payment_type), headers=_headers(guid))


# =============================================================================================================
# 1. Card checkout
# =============================================================================================================

@pytest.mark.parametrize("guid", [GUID_A, GUID_B])
def test_card_checkout_uses_the_tenant_stripe_key_and_database(mt, fake_stripe, guid):
    other = GUID_B if guid == GUID_A else GUID_A
    response = _checkout(mt, guid)
    assert response.status_code == 200, response.text
    data = response.json()["data"]

    # Stripe: every call with this tenant's secret key, never the other's, never the shared backend's
    assert [name for name, _ in fake_stripe] == ["Customer.list", "PaymentIntent.create", "EphemeralKey.create"]
    assert {kwargs.get("api_key") for _, kwargs in fake_stripe} == {SECRET_KEY[guid]}
    assert stripe.api_key is None  # no global key in multi-tenant mode

    # metadata: exactly the single-tenant shape (no tenant key: the webhook URL names the tenant)
    intent = next(kwargs for name, kwargs in fake_stripe if name == "PaymentIntent.create")
    price_cents = int(BUNDLE_PRICE[HUB_TENANT[guid]] * 100)  # the bundle from this tenant's Hub account
    assert set(intent["metadata"]) == {"order_id", "user_id", "device_id", "bundle_code", "order_type", "env",
                                       "promo_code", "rule_id", "amount"}
    assert not any("tenant" in key.lower() for key in intent["metadata"])
    assert intent["metadata"]["user_id"] == USER_OF[guid][0] and intent["metadata"]["amount"] == price_cents
    assert intent["amount"] == price_cents and intent["currency"] == "USD"
    assert REC.hub == [("get_bundle_by_id", HUB_TENANT[guid], "bundle-1")]

    # the order lives in this tenant's database only
    orders = _rows(URL_OF[guid], "user_order")
    assert [o["id"] for o in orders] == [data["order_id"]] == [intent["metadata"]["order_id"]]
    assert orders[0]["payment_intent_code"].endswith(SECRET_KEY[guid]) and orders[0]["payment_status"] == "pending"
    assert _rows(URL_OF[other], "user_order") == [] and _rows(URL_C, "user_order") == []
    assert _written_projects() == {URL_OF[guid]}

    # the response carries this tenant's Stripe publishable key and display name
    assert data["publishable_key"] == f"pk_{guid[-1]}" and data["merchant_display_name"] == f"Shop {guid}"
    assert data["customer_id"] == f"cus_{SECRET_KEY[guid]}"


def test_card_checkout_for_a_suspended_tenant_is_refused(mt, fake_stripe):
    response = _checkout(mt, GUID_C)
    assert response.status_code == 403 and "tenant_suspended" in response.text
    assert fake_stripe == [] and _rows(URL_C, "user_order") == []


async def _concurrent_checkouts(app, rounds):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async def call(guid):
            response = await client.post("/api/v1/user/bundle/assign", json=_assign_body(), headers=_headers(guid))
            assert response.status_code == 200, response.text
            return guid, response.json()["data"]

        calls = [call(guid) for _ in range(rounds) for guid in (GUID_A, GUID_B)]
        random.shuffle(calls)
        return await asyncio.gather(*calls)


def test_concurrent_checkouts_never_share_a_stripe_key_or_database(mt, fake_stripe):
    results = asyncio.run(_concurrent_checkouts(mt.main.esim_app, rounds=8))
    assert len(results) == 16
    orders = {guid: {o["id"] for o in _rows(URL_OF[guid], "user_order")} for guid in (GUID_A, GUID_B)}
    for guid, data in results:
        assert data["order_id"] in orders[guid]
        assert data["publishable_key"] == f"pk_{guid[-1]}"
    assert len(orders[GUID_A]) == 8 and len(orders[GUID_B]) == 8 and not orders[GUID_A] & orders[GUID_B]
    # each PaymentIntent was created with the key of the tenant whose database holds its order
    intents = [kwargs for name, kwargs in fake_stripe if name == "PaymentIntent.create"]
    assert len(intents) == 16
    for kwargs in intents:
        owner = GUID_A if kwargs["metadata"]["order_id"] in orders[GUID_A] else GUID_B
        assert kwargs["metadata"]["order_id"] in orders[owner]
        assert kwargs["api_key"] == SECRET_KEY[owner]
        assert kwargs["amount"] == int(BUNDLE_PRICE[HUB_TENANT[owner]] * 100)
    assert {kwargs["api_key"] for name, kwargs in fake_stripe} == {"sk_a", "sk_b"}


# =============================================================================================================
# 2. Stripe webhook
# =============================================================================================================

def test_webhook_signed_by_tenant_is_fulfilled_in_its_database_only(mt, fake_stripe):
    order = _seed_card_order(GUID_A)
    payload = _stripe_event(order)
    response = _post_webhook(mt, f"/t/{GUID_A}/api/v1/callback/payment-webhook", payload, "whsec_a")
    assert response.status_code == 200, response.text
    _wait_for_tasks(mt)

    stored = _rows(URL_A, "user_order")[0]
    assert stored["payment_status"] == "success" and stored["order_status"] == "success"
    assert stored["esim_order_id"] == "hub-order-hub-tenant-a"
    profiles = _rows(URL_A, "user_profile")
    assert [(p["iccid"], p["user_order_id"]) for p in profiles] == [("iccid-hub-tenant-a", order["id"])]
    assert [b["user_order_id"] for b in _rows(URL_A, "user_profile_bundle")] == [order["id"]]
    assert _rows(URL_A, "user_order_refund") == []  # fulfilled, not flagged for a refund
    # the eSIM was ordered with A's Hub account, the push went to A's user, inside A
    assert [(name, key) for name, key, _ in REC.hub] == [("create_reseller_order", "hub-tenant-a")]
    assert REC.push == [(GUID_A, "user-a")]
    # nothing written in B's or C's database
    assert _written_projects() == {URL_A}
    assert _rows(URL_B, "user_profile") == [] and _rows(URL_C, "user_profile") == []


def test_webhook_signed_for_a_on_b_url_is_rejected_and_changes_nothing(mt, fake_stripe):
    order = _seed_card_order(GUID_A)
    # the same order id also exists in B's database: B must not fulfil it either
    _seed_card_order(GUID_B, order_id=order["id"])
    payload = _stripe_event(order)
    response = _post_webhook(mt, f"/t/{GUID_B}/api/v1/callback/payment-webhook", payload, "whsec_a")
    assert response.status_code == 400 and "Invalid signature" in response.text
    _wait_for_tasks(mt)
    assert REC.writes == [] and REC.hub == [] and REC.push == []
    assert _rows(URL_A, "user_order")[0]["payment_status"] == "pending"
    assert _rows(URL_B, "user_order")[0]["payment_status"] == "pending"


def test_webhook_signed_with_the_shared_backend_secret_is_rejected(mt, fake_stripe):
    order = _seed_card_order(GUID_A)
    payload = _stripe_event(order)
    response = _post_webhook(mt, f"/t/{GUID_A}/api/v1/callback/payment-webhook", payload, "whsec_shared_backend")
    assert response.status_code == 400
    _wait_for_tasks(mt)
    assert REC.writes == []


@pytest.mark.parametrize("headers", [{}, {"X-Tenant-Id": ""}])
def test_webhook_without_tenant_prefix_is_refused(mt, fake_stripe, headers):
    order = _seed_card_order(GUID_A)
    payload = _stripe_event(order)
    response = mt.client.post("/api/v1/callback/payment-webhook", content=payload,
                              headers={"stripe-signature": _stripe_signature(payload, "whsec_a"), **headers})
    assert response.status_code == 400 and "tenant_required" in response.text
    _wait_for_tasks(mt)
    assert REC.writes == [] and REC.hub == []


def test_webhook_for_unknown_tenant_is_404(mt, fake_stripe):
    order = _seed_card_order(GUID_A)
    payload = _stripe_event(order)
    response = _post_webhook(mt, "/t/tenant-unknown/api/v1/callback/payment-webhook", payload, "whsec_a")
    assert response.status_code == 404 and "tenant_not_found" in response.text


def test_suspended_tenant_still_gets_its_webhook(mt, fake_stripe):
    order = _seed_card_order(GUID_C)
    payload = _stripe_event(order)
    response = _post_webhook(mt, f"/t/{GUID_C}/api/v1/callback/payment-webhook", payload, "whsec_c")
    assert response.status_code == 200, response.text
    _wait_for_tasks(mt)
    stored = _rows(URL_C, "user_order")[0]
    assert stored["payment_status"] == "success" and stored["esim_order_id"] == "hub-order-hub-tenant-c"
    assert [(name, key) for name, key, _ in REC.hub] == [("create_reseller_order", "hub-tenant-c")]
    assert _written_projects() == {URL_C}


def test_payment_failed_webhook_only_touches_the_tenant_order(mt, fake_stripe):
    order_a = _seed_card_order(GUID_A)
    _seed_card_order(GUID_B, order_id=order_a["id"])
    payload = _stripe_event(order_a, event_type="payment_intent.payment_failed")
    response = _post_webhook(mt, f"/t/{GUID_A}/api/v1/callback/payment-webhook", payload, "whsec_a")
    assert response.status_code == 200, response.text
    _wait_for_tasks(mt)
    assert REC.hub == [] and REC.writes == []  # a failed payment provisions nothing, in no tenant
    assert _rows(URL_B, "user_order")[0]["payment_status"] == "pending"


def test_checkout_then_webhook_end_to_end_for_both_tenants(mt, fake_stripe):
    """The order created by A's checkout is fulfilled by A's webhook, B's by B's, interleaved."""
    created = {guid: _checkout(mt, guid).json()["data"]["order_id"] for guid in (GUID_A, GUID_B)}
    intents = {kwargs["api_key"]: kwargs for name, kwargs in fake_stripe if name == "PaymentIntent.create"}
    REC.clear()
    for guid in (GUID_B, GUID_A):
        metadata = {k: v for k, v in intents[SECRET_KEY[guid]]["metadata"].items() if v is not None}
        payload = json.dumps({"id": f"evt_{guid}", "object": "event", "type": "payment_intent.succeeded",
                              "data": {"object": {"id": f"pi_{guid}", "object": "payment_intent",
                                                  "metadata": metadata}}}).encode()
        response = _post_webhook(mt, f"/t/{guid}/api/v1/callback/payment-webhook", payload, WEBHOOK_SECRET[guid])
        assert response.status_code == 200, response.text
    _wait_for_tasks(mt)
    for guid in (GUID_A, GUID_B):
        (order,) = _rows(URL_OF[guid], "user_order")
        assert order["id"] == created[guid] and order["payment_status"] == "success"
        assert order["esim_order_id"] == f"hub-order-{HUB_TENANT[guid]}"
    assert sorted(key for _, key, _ in REC.hub) == ["hub-tenant-a", "hub-tenant-b"]
    assert sorted(REC.push) == [(GUID_A, "user-a"), (GUID_B, "user-b")]


# =============================================================================================================
# 4. Wallet top-up
# =============================================================================================================

def test_wallet_top_up_intent_and_webhook_stay_in_the_tenant(mt, fake_stripe):
    response = mt.client.post("/api/v1/wallet/top-up", json={"amount": 20}, headers=_headers(GUID_B))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["publishable_key"] == "pk_b"
    assert {kwargs["api_key"] for _, kwargs in fake_stripe} == {"sk_b"}
    intent = next(kwargs for name, kwargs in fake_stripe if name == "PaymentIntent.create")
    assert set(intent["metadata"]) == {"user_id", "user_wallet_id", "order_id", "env"}
    assert intent["metadata"]["user_wallet_id"] == f"wallet-{GUID_B}"
    (order,) = _rows(URL_B, "user_order")
    assert order["id"] == data["order_id"] and order["order_type"] == "Wallet_Top_Up"
    assert _rows(URL_A, "user_order") == []

    # the top-up webhook (signed with B's secret on B's URL) credits B's wallet only
    REC.clear()
    payload = json.dumps({"id": "evt_top_up", "object": "event", "type": "payment_intent.succeeded",
                          "data": {"object": {"id": order["payment_intent_code"], "object": "payment_intent",
                                              "metadata": intent["metadata"]}}}).encode()
    response = _post_webhook(mt, f"/t/{GUID_B}/api/v1/callback/payment-webhook", payload, "whsec_b")
    assert response.status_code == 200, response.text
    _wait_for_tasks(mt)
    assert _rows(URL_B, "user_wallet")[0]["amount"] == pytest.approx(30.0)
    assert _rows(URL_B, "user_order")[0]["payment_status"] == "success"
    assert [t["amount"] for t in _rows(URL_B, "user_wallet_transaction")] == [pytest.approx(20.0)]
    assert _rows(URL_A, "user_wallet")[0]["amount"] == pytest.approx(10.0)
    assert _rows(URL_A, "user_wallet_transaction") == []
    assert _written_projects() == {URL_B}


# =============================================================================================================
# 3. LinkAja
# =============================================================================================================

def _linkaja_checkout(mt, guid):
    response = _checkout(mt, guid, payment_type="LinkAja")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _verify_rsa(public_key, signature_b64, message: str):
    public_key.verify(base64.b64decode(signature_b64), message.encode(), padding.PKCS1v15(), hashes.SHA256())


@pytest.mark.parametrize("guid", [GUID_A, GUID_B])
def test_linkaja_payment_uses_the_tenant_config(mt, guid):
    other = GUID_B if guid == GUID_A else GUID_A
    data = _linkaja_checkout(mt, guid)
    order_id = data["order_id"]
    assert data["payment_status"] == "PENDING"
    assert data["payment_url"] == f"{LINKAJA_BASE[guid]}/pay/ref-{guid}-{order_id}"

    calls = list(REC.linkaja)
    assert {c.guid for c in calls} == {guid}  # only this tenant's LinkAja base URL was called
    create = calls[-1]
    tokens = [c for c in calls if c.url.endswith("/access-token/b2b")]
    for token in tokens:  # (the token may be cached from an earlier test: then no token request)
        assert token.headers["X-CLIENT-KEY"] == f"client-{guid}"
        # signed with this tenant's merchant RSA key: verifies with its public key, not the other tenant's
        message = f"client-{guid}|{token.headers['X-TIMESTAMP']}"
        _verify_rsa(MERCHANT_KEY[guid].public_key(), token.headers["X-SIGNATURE"], message)
        with pytest.raises(Exception):
            _verify_rsa(MERCHANT_KEY[other].public_key(), token.headers["X-SIGNATURE"], message)
    assert create.url == f"{LINKAJA_BASE[guid]}/snap/v1.0/debit/payment"
    assert create.headers["Authorization"] == f"Bearer token-of-{guid}"
    assert create.headers["X-PARTNER-ID"] == f"partner-{guid}"
    body = create.body
    expected_idr = f"{int(BUNDLE_PRICE[HUB_TENANT[guid]] * int(LINKAJA_RATE[guid]))}.00"
    assert body["merchantId"] == f"merchant-{guid[-1]}" and body["terminalId"] == f"terminal-{guid}"
    assert body["amount"] == {"value": expected_idr, "currency": "IDR"}
    assert body["urlParams"][0]["url"] == f"{API}/t/{guid}/api/v1/callback/linkaja?order_id={order_id}"

    (order,) = _rows(URL_OF[guid], "user_order")
    assert order["id"] == order_id and order["payment_type"] == "LinkAja"
    assert order["payment_intent_code"] == f"ref-{guid}-{order_id}"
    assert json.loads(order["bundle_data"])["linkaja_payment"]["amount"] == expected_idr
    assert _rows(URL_OF[other], "user_order") == []
    assert _written_projects() == {URL_OF[guid]}


def _notify(order_id, guid, amount, status="00", merchant=None):
    return json.dumps({
        "originalPartnerReferenceNo": order_id, "originalReferenceNo": f"ref-{guid}-{order_id}",
        "merchantId": merchant or f"merchant-{guid[-1]}", "latestTransactionStatus": status,
        "amount": {"value": amount, "currency": "IDR"},
        "additionalInfo": {"approvalCode": f"approval-{guid}"}}).encode()


def _linkaja_signed_headers(signer_guid, endpoint_url, body):
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    body_hash = hashlib.sha256(body).hexdigest()
    signature = LINKAJA_NOTIFY_KEY[signer_guid].sign(f"POST:{endpoint_url}:{body_hash}:{timestamp}".encode(),
                                                     padding.PKCS1v15(), hashes.SHA256())
    return {"X-TIMESTAMP": timestamp, "X-SIGNATURE": base64.b64encode(signature).decode(),
            "content-type": "application/json"}


def _linkaja_amount(guid, order_id):
    (order,) = [o for o in _rows(URL_OF[guid], "user_order") if o["id"] == order_id]
    return json.loads(order["bundle_data"])["linkaja_payment"]["amount"]


@pytest.mark.parametrize("path", ["/t/{guid}/api/v1/callback/linkaja", "/t/{guid}/bi/applink/v1.0/debit/notify"])
def test_linkaja_notify_is_processed_for_the_url_tenant_only(mt, path):
    order_id = _linkaja_checkout(mt, GUID_A)["order_id"]
    amount = _linkaja_amount(GUID_A, order_id)
    REC.clear()
    body = _notify(order_id, GUID_A, amount)
    url = path.format(guid=GUID_A)
    # Signed by A's LinkAja key over the path LinkAja called, /t/{guid}/ included (the default "path"
    # EndpointUrl form): the middleware keeps the original path for this check.
    response = mt.client.post(f"{url}?order_id={order_id}", content=body,
                              headers=_linkaja_signed_headers(GUID_A, url, body))
    assert response.status_code == 200, response.text
    assert response.json() == {"responseCode": "2005600", "responseMessage": "Successful",
                               "approvalCode": f"approval-{GUID_A}"}
    _wait_for_tasks(mt)
    (order,) = _rows(URL_A, "user_order")
    assert order["payment_status"] == "success" and order["order_status"] == "success"
    assert order["esim_order_id"] == "hub-order-hub-tenant-a"
    assert [(name, key) for name, key, _ in REC.hub] == [("create_reseller_order", "hub-tenant-a")]
    assert _written_projects() == {URL_A}


def test_linkaja_notify_of_a_on_b_url_is_rejected(mt):
    order_id = _linkaja_checkout(mt, GUID_A)["order_id"]
    amount = _linkaja_amount(GUID_A, order_id)
    REC.clear()
    body = _notify(order_id, GUID_A, amount)
    response = mt.client.post(f"/t/{GUID_B}/api/v1/callback/linkaja?order_id={order_id}", content=body,
                              headers=_linkaja_signed_headers(GUID_A, f"/t/{GUID_B}/api/v1/callback/linkaja", body))
    assert response.status_code == 401 and response.json()["responseCode"] == "4015600"  # B's key: bad signature
    _wait_for_tasks(mt)
    assert REC.writes == [] and REC.hub == []
    assert _rows(URL_A, "user_order")[0]["payment_status"] == "pending"


def test_linkaja_notify_signed_by_b_for_an_order_of_a_is_unknown_in_b(mt):
    """Even correctly signed for B (B's key, B's merchant), an order of A is not found in B's database."""
    order_id = _linkaja_checkout(mt, GUID_A)["order_id"]
    amount = _linkaja_amount(GUID_A, order_id)
    REC.clear()
    body = _notify(order_id, GUID_B, amount)
    response = mt.client.post(f"/t/{GUID_B}/api/v1/callback/linkaja?order_id={order_id}", content=body,
                              headers=_linkaja_signed_headers(GUID_B, f"/t/{GUID_B}/api/v1/callback/linkaja", body))
    assert response.status_code == 404 and response.json()["responseCode"] == "4045601"
    _wait_for_tasks(mt)
    assert REC.writes == [] and _rows(URL_A, "user_order")[0]["payment_status"] == "pending"


def test_linkaja_notify_without_tenant_prefix_is_refused(mt):
    order_id = _linkaja_checkout(mt, GUID_A)["order_id"]
    REC.clear()
    body = _notify(order_id, GUID_A, _linkaja_amount(GUID_A, order_id))
    for path in ("/api/v1/callback/linkaja", "/bi/applink/v1.0/debit/notify"):
        response = mt.client.post(path, content=body, headers=_linkaja_signed_headers(GUID_A, path, body))
        assert response.status_code == 400 and "tenant_required" in response.text
    assert REC.writes == []


def test_linkaja_notify_signed_over_the_stripped_path_is_rejected(mt):
    """Fixed bug: the signature binds the URL LinkAja called (/t/{guid}/...). A signature over the routed path
    without the prefix (what was checked before the fix) no longer matches."""
    order_id = _linkaja_checkout(mt, GUID_A)["order_id"]
    REC.clear()
    body = _notify(order_id, GUID_A, _linkaja_amount(GUID_A, order_id))
    response = mt.client.post(f"/t/{GUID_A}/api/v1/callback/linkaja?order_id={order_id}", content=body,
                              headers=_linkaja_signed_headers(GUID_A, "/api/v1/callback/linkaja", body))
    assert response.status_code == 401 and response.json()["responseCode"] == "4015600"
    _wait_for_tasks(mt)
    assert REC.writes == []


def test_linkaja_notify_signed_over_the_prefixed_path_is_accepted(mt):
    order_id = _linkaja_checkout(mt, GUID_A)["order_id"]
    body = _notify(order_id, GUID_A, _linkaja_amount(GUID_A, order_id))
    url = f"/t/{GUID_A}/api/v1/callback/linkaja"
    response = mt.client.post(f"{url}?order_id={order_id}", content=body,
                              headers=_linkaja_signed_headers(GUID_A, url, body))
    assert response.status_code == 200, response.text
