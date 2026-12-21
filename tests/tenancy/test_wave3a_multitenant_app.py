"""SaaS wave 3a, end to end: the real app (app.main) in multi-tenant mode with two tenants.

TENANT_PROVIDER=file with a temporary tenants file. Supabase (create_client), the eSIM Hub HTTP client and the
banned-user check (httpx.get) are replaced by fakes that answer from one in-memory "project" per tenant, so no
network is reached. Shows that:
  * app.main imports and starts (lifespan) without any tenant;
  * the same endpoint called for tenant A then tenant B reads A's database / Hub account, then B's;
  * concurrent requests for A and B do not mix.

Other test files import app modules in single-tenant mode first, and those modules hold objects built then. So
this module imports a FRESH copy of the app package in multi-tenant mode (the previously imported app modules
are put aside and restored afterwards, with the provider state reset): only one import of app.main.
"""

import asyncio
import importlib
import json
import random
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
import supabase

REAL_ASYNC_CLIENT = httpx.AsyncClient

GUID_A, GUID_B = "tenant-a", "tenant-b"
URL_A, URL_B = "https://tenant-a.supabase.example", "https://tenant-b.supabase.example"
HUB_A, HUB_B = "https://hub-a.example", "https://hub-b.example"

TENANTS = {"tenants": [
    {"guid": GUID_A, "status": "live", "settings_version": 1,
     "settings": {"SUPABASE_URL": URL_A, "ESIM_HUB_BASE_URL": HUB_A},
     "secrets": {"SUPABASE_KEY": "supabase-key-a", "ESIM_HUB_API_KEY": "hub-key-a",
                 "ESIM_HUB_TENANT_KEY": "hub-tenant-a", "RESELLER_ID": "reseller-a"}},
    {"guid": GUID_B, "status": "live", "settings_version": 1,
     "settings": {"SUPABASE_URL": URL_B, "ESIM_HUB_BASE_URL": HUB_B},
     "secrets": {"SUPABASE_KEY": "supabase-key-b", "ESIM_HUB_API_KEY": "hub-key-b",
                 "ESIM_HUB_TENANT_KEY": "hub-tenant-b", "RESELLER_ID": "reseller-b"}},
]}

KEYS = {URL_A: "supabase-key-a", URL_B: "supabase-key-b"}

# One in-memory database per tenant project.
DATABASES = {
    URL_A: {
        "app_config": [{"id": 1, "key": "LOGIN_TYPE", "value": "login-of-a"}],
        "user_wallet": [{"id": "wallet-a", "user_id": "user-a", "amount": 10.0, "currency": "USD"}],
        "currency": [{"id": 1, "name": "EUR", "default_currency": "USD", "rate": 2.0}],
    },
    URL_B: {
        "app_config": [{"id": 1, "key": "LOGIN_TYPE", "value": "login-of-b"}],
        "user_wallet": [{"id": "wallet-b", "user_id": "user-b", "amount": 10.0, "currency": "USD"}],
        "currency": [{"id": 1, "name": "EUR", "default_currency": "USD", "rate": 3.0}],
    },
}
# Access token -> user, per project: a token of tenant A is unknown in tenant B's project.
USERS = {URL_A: {"token-a": "user-a"}, URL_B: {"token-b": "user-b"}}

_log_lock = threading.Lock()


class Recorder:
    def __init__(self):
        self.created = []      # (url, key) passed to create_client
        self.queries = []      # (url, table)
        self.auth = []         # (url, jwt)
        self.banned = []       # (url, apikey) of the banned-user check
        self.hub = []          # (url, Api-Key, Tenant)

    def add(self, name, value):
        with _log_lock:
            getattr(self, name).append(value)

    def clear(self):
        for name in ("created", "queries", "auth", "banned", "hub"):
            getattr(self, name).clear()


REC = Recorder()


class FakeQuery:
    def __init__(self, url, table):
        self.url, self.table, self.where = url, table, {}

    def eq(self, key, value):
        self.where[key] = value
        return self

    def __getattr__(self, name):  # select, limit, offset, order, ...: no effect on the fake
        return lambda *args, **kwargs: self

    def execute(self):
        REC.add("queries", (self.url, self.table))
        time.sleep(random.uniform(0, 0.003))  # let concurrent requests interleave
        rows = [row for row in DATABASES[self.url].get(self.table, [])
                if all(str(row.get(k)) == str(v) for k, v in self.where.items())]
        return SimpleNamespace(data=[dict(r) for r in rows], count=len(rows))


class FakeAuth:
    def __init__(self, url):
        self.url = url

    def get_user(self, jwt=None):
        REC.add("auth", (self.url, jwt))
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


def fake_httpx_get(url, headers=None, timeout=None):
    project = next(u for u in DATABASES if url.startswith(u))
    REC.add("banned", (project, (headers or {}).get("apikey")))
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"banned_until": None})


class FakeHubClient:
    """httpx.AsyncClient as used by EsimHubService: answers the FAQ content with the caller's tenant key in it."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def request(self, method, url, headers=None, params=None, json=None):
        REC.add("hub", (url, headers.get("Api-Key"), headers.get("Tenant")))
        await asyncio.sleep(random.uniform(0, 0.005))  # let concurrent requests interleave
        detail = lambda name: {"name": name, "description": "", "languageCode": "en"}  # noqa: E731
        item = {"tag": "FAQ", "contentDetails": [detail(f"question for {headers.get('Tenant')}")],
                "contentCategory": {"tag": "FAQ", "contentCategoryDetails": [detail("c")]},
                "children": [{"contentDetails": [detail(f"answer from {url.split('/catalog')[0]}")]}]}
        return SimpleNamespace(status_code=200, json=lambda: {"success": True, "data": {"items": [item]}})


def async_client_factory(*args, **kwargs):
    # The test's own ASGI client (transport=...) is real; every other AsyncClient is the eSIM Hub's.
    if "transport" in kwargs:
        return REAL_ASYNC_CLIENT(*args, **kwargs)
    return FakeHubClient(*args, **kwargs)


def _app_module_names():
    return [name for name in sys.modules if name == "app" or name.startswith("app.")]


@pytest.fixture(scope="module")
def mt(tmp_path_factory):
    """A fresh app.main imported in multi-tenant mode, started (lifespan) with TestClient."""
    from fastapi.testclient import TestClient

    tenants_file = tmp_path_factory.mktemp("wave3a") / "tenants.json"
    tenants_file.write_text(json.dumps(TENANTS), encoding="utf-8")

    saved_modules = {name: sys.modules[name] for name in _app_module_names()}
    if "app.tenancy" in saved_modules:  # leave the previously imported (single-tenant) app clean
        saved_modules["app.tenancy"].set_tenant_provider(None)
        saved_modules["app.tenancy"].reset_tenant_resources()
    for name in saved_modules:
        del sys.modules[name]

    mp = pytest.MonkeyPatch()
    mp.setenv("TENANT_PROVIDER", "file")
    mp.setenv("TENANT_CONFIG_FILE", str(tenants_file))
    mp.setenv("SYSTEM_CURRENCY", "USD")
    mp.delenv("TENANT_GUID", raising=False)
    mp.delenv("TENANT_HOST_CHECK_ENABLED", raising=False)
    mp.delenv("LINKAJA_ENABLED", raising=False)
    mp.setattr(supabase, "create_client", fake_create_client)  # bound by app.config.config at its import
    mp.setattr(httpx, "AsyncClient", async_client_factory)
    mp.setattr(httpx, "get", fake_httpx_get)
    tenancy = None
    try:
        REC.clear()
        main = importlib.import_module("app.main")
        tenancy = importlib.import_module("app.tenancy")
        assert not tenancy.is_env_mode()
        imported = list(REC.created)
        with TestClient(main.esim_app) as client:
            started = list(REC.created)
            yield SimpleNamespace(main=main, tenancy=tenancy, client=client, created_at_import=imported,
                                  created_at_startup=started)
    finally:
        if tenancy is not None:
            tenancy.set_tenant_provider(None)
            tenancy.reset_tenant_resources()
        mp.undo()
        for name in _app_module_names():
            del sys.modules[name]
        sys.modules.update(saved_modules)


def _headers(guid, **extra):
    return {"X-Tenant-Id": guid, "x-device-id": "device-1", **extra}


def _config_values(response):
    return {item["key"]: item["value"] for item in response.json()["data"]}


def test_app_imports_and_starts_without_any_tenant(mt):
    assert mt.created_at_import == [] and mt.created_at_startup == []  # no tenant database opened at startup
    assert mt.main.esim_app.state.scheduler_service is not None
    # a request without a tenant is refused by the middleware, not by a crash
    response = mt.client.get("/api/v1/app/configurations", headers={"x-device-id": "device-1"})
    assert response.status_code == 400


def test_same_endpoint_reads_each_tenant_database(mt):
    REC.clear()
    a = mt.client.get("/api/v1/app/configurations", headers=_headers(GUID_A))
    b = mt.client.get("/api/v1/app/configurations", headers=_headers(GUID_B))
    assert a.status_code == 200 and b.status_code == 200
    assert _config_values(a)["LOGIN_TYPE"] == "login-of-a" and _config_values(a)["SUPABASE_BASE_URL"] == URL_A
    assert _config_values(b)["LOGIN_TYPE"] == "login-of-b" and _config_values(b)["SUPABASE_BASE_URL"] == URL_B
    assert {url for url, _ in REC.queries} == {URL_A, URL_B}
    assert set(REC.created) <= {(URL_A, "supabase-key-a"), (URL_B, "supabase-key-b")}


def test_same_endpoint_calls_the_hub_with_each_tenant_account(mt):
    REC.clear()
    a = mt.client.get("/api/v1/app/faq", headers=_headers(GUID_A))
    b = mt.client.get("/api/v1/app/faq", headers=_headers(GUID_B))
    assert a.json()["data"] == [{"question": "question for hub-tenant-a", "answer": f"answer from {HUB_A}"}]
    assert b.json()["data"] == [{"question": "question for hub-tenant-b", "answer": f"answer from {HUB_B}"}]
    assert [(url.split("/catalog")[0], key, tenant) for url, key, tenant in REC.hub] == [
        (HUB_A, "hub-key-a", "hub-tenant-a"), (HUB_B, "hub-key-b", "hub-tenant-b")]


def test_authenticated_endpoint_uses_each_tenant_project(mt):
    REC.clear()
    a = mt.client.get("/api/v1/wallet/user_wallet_by_user",
                      headers=_headers(GUID_A, Authorization="Bearer token-a", **{"X-Currency": "EUR"}))
    b = mt.client.get("/api/v1/wallet/user_wallet_by_user",
                      headers=_headers(GUID_B, Authorization="Bearer token-b", **{"X-Currency": "EUR"}))
    assert a.status_code == 200, a.text
    assert b.status_code == 200, b.text
    assert a.json()["data"]["balance"] == pytest.approx(20.0)  # A's wallet x A's EUR rate
    assert b.json()["data"]["balance"] == pytest.approx(30.0)  # B's wallet x B's EUR rate
    assert REC.auth == [(URL_A, "token-a"), (URL_B, "token-b")]
    assert REC.banned == [(URL_A, "supabase-key-a"), (URL_B, "supabase-key-b")]
    # tenant A's token is not accepted for tenant B (checked against B's project)
    refused = mt.client.get("/api/v1/wallet/user_wallet_by_user",
                            headers=_headers(GUID_B, Authorization="Bearer token-a"))
    assert refused.status_code == 401


def test_health_check_without_tenant_checks_every_tenant(mt):
    REC.clear()
    response = mt.client.get("/api/v1/")
    assert response.status_code == 200
    assert response.json()["supabase"] == "ok"
    assert response.json()["tenants"] == {"live": 2, "supabase_ok": 2, "supabase_failed": 0}
    assert {url for url, _ in REC.queries} == {URL_A, URL_B}


async def _concurrent_requests(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async def call(guid, kind):
            if kind == "faq":
                response = await client.get("/api/v1/app/faq", headers=_headers(guid))
                return guid, kind, response.json()["data"][0]["question"]
            if kind == "config":
                response = await client.get("/api/v1/app/configurations", headers=_headers(guid))
                return guid, kind, _config_values(response)["LOGIN_TYPE"]
            token = "token-a" if guid == GUID_A else "token-b"
            response = await client.get("/api/v1/wallet/user_wallet_by_user",
                                        headers=_headers(guid, Authorization=f"Bearer {token}",
                                                         **{"X-Currency": "EUR"}))
            return guid, kind, response.json()["data"]["balance"]

        calls = [call(guid, kind) for _ in range(6) for kind in ("faq", "config", "wallet")
                 for guid in (GUID_A, GUID_B)]
        random.shuffle(calls)
        return await asyncio.gather(*calls)


def test_concurrent_requests_for_two_tenants_do_not_mix(mt):
    REC.clear()
    expected = {
        (GUID_A, "faq"): "question for hub-tenant-a", (GUID_B, "faq"): "question for hub-tenant-b",
        (GUID_A, "config"): "login-of-a", (GUID_B, "config"): "login-of-b",
        (GUID_A, "wallet"): 20.0, (GUID_B, "wallet"): 30.0,
    }
    results = asyncio.run(_concurrent_requests(mt.main.esim_app))
    assert len(results) == 36
    for guid, kind, value in results:
        assert value == expected[(guid, kind)], (guid, kind, value)
    hub_accounts = {(url.split("/catalog")[0], key, tenant) for url, key, tenant in REC.hub}
    assert hub_accounts == {(HUB_A, "hub-key-a", "hub-tenant-a"), (HUB_B, "hub-key-b", "hub-tenant-b")}
    assert set(REC.auth) == {(URL_A, "token-a"), (URL_B, "token-b")}
