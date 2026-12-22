"""SaaS: the tenant middleware. Env mode (default): nothing changes. Multi-tenant mode: /t/{guid}/ prefix or header."""

import threading

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.tenancy import (EnvTenantProvider, TenantConfig, TenantStatus, current_tenant, get_tenant_provider,
                         set_tenant_provider)
from app.tenancy.middleware import TenantMiddleware, is_exempt_path, split_tenant_path
from app.tenancy.registry import TenantRegistry

LIVE = TenantConfig(guid="g-live")
NO_HOSTS = TenantConfig(guid="g-nohosts")
SUSPENDED = TenantConfig(guid="g-susp", status=TenantStatus.SUSPENDED)
DRAFT = TenantConfig(guid="g-draft", status=TenantStatus.DRAFT)
ARCHIVED = TenantConfig(guid="g-arch", status=TenantStatus.ARCHIVED)


class Source:
    def __init__(self, *tenants):
        self.tenants = {t.guid: t for t in tenants}

    def get(self, guid):
        return self.tenants.get(guid)

    def list_live(self):
        return [t for t in self.tenants.values() if t.is_live]

    def default_tenant(self):
        return None


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in ("TENANT_PROVIDER", "TENANT_GUID", "TENANT_HEADER"):
        monkeypatch.delenv(name, raising=False)
    set_tenant_provider(None)
    yield
    set_tenant_provider(None)


@pytest.fixture
def multi():
    set_tenant_provider(TenantRegistry(Source(LIVE, NO_HOSTS, SUSPENDED, DRAFT, ARCHIVED)))


def small_app():
    app = FastAPI()
    app.add_middleware(TenantMiddleware)

    @app.get("/api/v1/async")
    async def async_route():
        return {"guid": current_tenant().guid}

    @app.get("/api/v1/sync")
    def sync_route():
        return {"guid": current_tenant().guid, "thread": threading.current_thread().name}

    @app.post("/bi/applink/v1.0/debit/notify")
    async def notify(request: Request):
        return {"guid": current_tenant().guid, "path": request.url.path,
                "raw_path": request.scope["raw_path"].decode()}

    @app.post("/api/v1/callback/payment-webhook")
    async def callback():
        try:
            return {"guid": current_tenant().guid}
        except Exception as exc:  # no tenant: the handler finds it itself
            return {"guid": None, "error": type(exc).__name__}

    return app


@pytest.fixture
def client():
    return TestClient(small_app())


@pytest.fixture
def main_client(monkeypatch):
    """TestClient on the real app (no lifespan, nothing sent to the network); same setup as tests/admin/conftest.py."""
    import firebase_admin
    from unittest.mock import MagicMock
    if not firebase_admin._apps:
        firebase_admin._apps[firebase_admin._DEFAULT_APP_NAME] = MagicMock(name="firebase-placeholder")
    monkeypatch.setattr("app.repo.config_repo.ConfigRepo.get_first_by", lambda self, *a, **k: None)
    monkeypatch.setattr("app.repo.config_repo.ConfigRepo.insert_if_absent", lambda self, *a, **k: None,
                        raising=False)
    from app.main import esim_app
    return TestClient(esim_app, raise_server_exceptions=False)


# --- env mode: nothing changes ------------------------------------------------------------------------------

def test_env_mode_needs_no_header_and_ignores_one(client):
    assert isinstance(get_tenant_provider(), EnvTenantProvider)
    assert client.get("/api/v1/async").json() == {"guid": "env"}
    assert client.get("/api/v1/sync").json()["guid"] == "env"
    assert client.get("/api/v1/async", headers={"X-Tenant-Id": "g-unknown"}).json() == {"guid": "env"}


def test_env_mode_real_app_unchanged(main_client):
    response = main_client.get("/api/v1/does-not-exist", headers={"X-Tenant-Id": "whatever"})
    assert response.status_code == 404
    assert "tenant" not in response.text
    assert response.headers["access-control-allow-origin"] == "*"


# --- multi-tenant mode ------------------------------------------------------------------------------------

def test_live_tenant_reaches_async_and_sync_handlers(multi, client):
    assert client.get("/api/v1/async", headers={"X-Tenant-Id": "g-live"}).json() == {"guid": "g-live"}
    body = client.get("/api/v1/sync", headers={"X-Tenant-Id": "g-live"}).json()
    assert body["guid"] == "g-live"
    assert body["thread"] != threading.current_thread().name  # really ran in the thread pool


def test_concurrent_requests_keep_their_own_tenant(multi, client):
    results = {}

    def call(guid, i):
        results[i] = (guid, client.get("/api/v1/sync", headers={"X-Tenant-Id": guid}).json()["guid"])

    threads = [threading.Thread(target=call, args=(("g-live", "g-nohosts")[i % 2], i)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(sent == seen for sent, seen in results.values())


@pytest.mark.parametrize("headers, status, code", [
    ({}, 400, "tenant_required"),
    ({"X-Tenant-Id": "  "}, 400, "tenant_required"),
    ({"X-Tenant-Id": "g-unknown"}, 404, "tenant_not_found"),
    ({"X-Tenant-Id": "g-draft"}, 404, "tenant_not_found"),
    ({"X-Tenant-Id": "g-arch"}, 404, "tenant_not_found"),
    ({"X-Tenant-Id": "g-susp"}, 403, "tenant_suspended"),
])
def test_rejections(multi, client, headers, status, code):
    response = client.get("/api/v1/async", headers=headers)
    assert response.status_code == status
    body = response.json()
    assert body["status"] == "failed" and body["responseCode"] == status and body["message"] == code


def test_header_name_is_configurable_and_case_insensitive(multi, client, monkeypatch):
    monkeypatch.setenv("TENANT_HEADER", "X-Client-Guid")
    assert client.get("/api/v1/async", headers={"x-client-guid": "g-live"}).json() == {"guid": "g-live"}
    assert client.get("/api/v1/async", headers={"X-Tenant-Id": "g-live"}).status_code == 400


@pytest.mark.parametrize("path", ["/api/v1/callback/payment-webhook", "/bi/applink/v1.0/debit/notify"])
def test_callbacks_without_the_tenant_prefix_are_refused(multi, client, path):
    # Lead decision: a callback names its tenant only in its URL (/t/{tenant_guid}/...).
    response = client.post(path)
    assert response.status_code == 400 and response.json()["message"] == "tenant_required"


@pytest.mark.parametrize("path, exempt", [
    ("/api/v1/", True),
    ("/api/v1", True),
    ("/docs", True),
    ("/openapi.json", True),
    ("/redoc", True),
    ("/api/v1/callback/payment-webhook", False),
    ("/api/v1/callback/linkaja", False),
    ("/api/v1/callback/plan_status_callback", False),
    ("/api/v1/callback/bundle/sync-all", False),
    ("/bi/applink/v1.0/debit/notify", False),
    ("/api/v1/auth/login", False),
    ("/api/v1/bundles", False),
    ("/api/v1/callbackx", False),
    ("/api/v1/user/bundle", False),
])
def test_exempt_paths(path, exempt):
    assert is_exempt_path(path) is exempt


def test_env_mode_ignores_the_path_prefix(client):
    # single-tenant mode: /t/... is not special, the route does not exist (as before: 404)
    assert client.post("/t/g-live/api/v1/callback/payment-webhook").status_code == 404


@pytest.mark.parametrize("path, expected", [
    ("/t/abc/api/v1/callback/payment-webhook", ("abc", "/api/v1/callback/payment-webhook")),
    ("/t/abc/bi/applink/v1.0/debit/notify", ("abc", "/bi/applink/v1.0/debit/notify")),
    ("/t/abc", ("abc", "/")),
    ("/t//api/v1/x", (None, "/api/v1/x")),
    ("/api/v1/t/abc", (None, "/api/v1/t/abc")),
    ("/tx/abc/api", (None, "/tx/abc/api")),
])
def test_split_tenant_path(path, expected):
    assert split_tenant_path(path) == expected


def test_path_prefix_names_the_tenant_of_a_callback(multi, client):
    body = client.post("/t/g-live/api/v1/callback/payment-webhook").json()
    assert body == {"guid": "g-live"}
    body = client.post("/t/g-live/bi/applink/v1.0/debit/notify?order_id=7").json()
    assert body == {"guid": "g-live", "path": "/bi/applink/v1.0/debit/notify",
                    "raw_path": "/bi/applink/v1.0/debit/notify"}


def test_path_prefix_on_a_normal_route(multi, client):
    assert client.get("/t/g-live/api/v1/sync").json()["guid"] == "g-live"


def test_suspended_tenant_callbacks_still_served(multi, client):
    # a payment already taken must be completed for a suspended client
    assert client.post("/t/g-susp/api/v1/callback/payment-webhook").json() == {"guid": "g-susp"}
    assert client.post("/t/g-susp/bi/applink/v1.0/debit/notify").json()["guid"] == "g-susp"
    response = client.get("/t/g-susp/api/v1/async")
    assert response.status_code == 403 and response.json()["message"] == "tenant_suspended"


@pytest.mark.parametrize("guid", ["g-unknown", "g-draft", "g-arch"])
def test_path_prefix_unknown_draft_archived(multi, client, guid):
    response = client.post(f"/t/{guid}/api/v1/callback/payment-webhook")
    assert response.status_code == 404 and response.json()["message"] == "tenant_not_found"


def test_path_and_header_must_agree(multi, client):
    response = client.get("/t/g-live/api/v1/async", headers={"X-Tenant-Id": "g-nohosts"})
    assert response.status_code == 400 and response.json()["message"] == "tenant_mismatch"
    assert client.get("/t/g-live/api/v1/async", headers={"X-Tenant-Id": "g-live"}).json() == {"guid": "g-live"}


# --- the real app: order of middlewares --------------------------------------------------------------------

def test_real_app_errors_carry_cors_headers(multi, main_client):
    response = main_client.get("/api/v1/bundles", headers={"Origin": "https://shop.example"})
    assert response.status_code == 400
    assert response.json()["message"] == "tenant_required"
    assert response.headers["access-control-allow-origin"] == "*"
    assert response.headers["access-control-allow-headers"] == "*"


def test_real_app_preflight_needs_no_tenant(multi, main_client):
    response = main_client.options("/api/v1/bundles", headers={
        "Origin": "https://shop.example", "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "x-tenant-id"})
    assert response.status_code == 200


def test_real_app_live_tenant_passes(multi, main_client):
    response = main_client.get("/api/v1/does-not-exist", headers={"X-Tenant-Id": "g-live"})
    assert response.status_code == 404
    assert "tenant" not in response.text


def test_real_app_docs_need_no_tenant(multi, main_client):
    assert main_client.get("/openapi.json").status_code == 200
