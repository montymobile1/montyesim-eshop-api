"""SaaS: MM Hub callbacks run for the tenant named by their URL (multi-tenant mode only).

Lead decision: each client registers its callback URLs with the tenant in them, e.g.
/t/{tenant_guid}/api/v1/callback/plan_status_callback. The middleware (app/tenancy/middleware.py) strips the
prefix and runs the request inside that tenant; there is no reseller-ID lookup. A callback without the prefix is
refused (400 tenant_required). Env mode: the routes run exactly as before.

The real router of app/api/v1/callback.py is mounted behind the real middleware on a small app with a fake
CallbackService, so no network, Supabase or MM Hub is reached.
"""

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from app.schemas.response import ResponseHelper
from app.tenancy import (NoTenantError, TenantConfig, TenantStatus, current_tenant, get_tenant_provider,
                         set_tenant_provider)
from app.tenancy.middleware import TenantMiddleware
from app.tenancy.registry import TenantRegistry

A = TenantConfig(guid="tenant-a", secrets={"RESELLER_ID": "res-a"})
B = TenantConfig(guid="tenant-b", secrets={"RESELLER_ID": "res-b"})
SUSPENDED = TenantConfig(guid="tenant-s", status=TenantStatus.SUSPENDED, secrets={"RESELLER_ID": "res-s"})
ARCHIVED = TenantConfig(guid="tenant-x", status=TenantStatus.ARCHIVED, secrets={"RESELLER_ID": "res-x"})


class Source:
    def __init__(self, *tenants):
        self.tenants = {t.guid: t for t in tenants}

    def get(self, guid):
        return self.tenants.get(guid)

    def list_live(self):
        return [t for t in self.tenants.values() if t.is_live]

    def default_tenant(self):
        return None


class FakeService:
    """Records, for each call, the tenant current inside the service and the body it read."""

    def __init__(self):
        self.calls = []

    def _record(self, name, body=None):
        self.calls.append((name, current_tenant().guid, body))

    async def handle_plan_event_callback(self, callback_request: Request):
        self._record("plan", await callback_request.json())

    def handle_sync_all_bundles(self, page_index=1):
        self._record("sync-all", page_index)
        return ResponseHelper.success_response()

    async def handle_sync_one_bundle(self, request: Request):
        self._record("sync-one", await request.json())
        return ResponseHelper.success_response()

    def handle_sync_one_bundle_by_id(self, request: Request, id: str):
        self._record("sync-one-by-id", id)
        return ResponseHelper.success_response()

    async def handle_exchange_rate_update(self, request: Request):
        self._record("exchange-rate", await request.json())
        return ResponseHelper.success_response()


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in ("TENANT_PROVIDER", "TENANT_GUID"):
        monkeypatch.delenv(name, raising=False)
    set_tenant_provider(None)
    yield
    set_tenant_provider(None)


def import_v1_module(name):
    """Import app.api.v1.<name> without reaching the database: app/api/v1/__init__.py imports every router,
    whose services read app_config when they are built (same stub as tests/tenancy/test_middleware.py)."""
    import importlib
    import firebase_admin
    from unittest.mock import MagicMock, patch
    if not firebase_admin._apps:
        firebase_admin._apps[firebase_admin._DEFAULT_APP_NAME] = MagicMock(name="firebase-placeholder")
    with patch("app.repo.config_repo.ConfigRepo.get_first_by", lambda self, *a, **k: None), \
            patch("app.repo.config_repo.ConfigRepo.insert_if_absent", lambda self, *a, **k: None, create=True):
        return importlib.import_module(f"app.api.v1.{name}")


callback = None


@pytest.fixture(autouse=True)
def callback_module():
    global callback
    callback = import_v1_module("callback")
    return callback


@pytest.fixture
def fake(monkeypatch):
    service = FakeService()
    monkeypatch.setattr(callback, "service", service)
    return service


@pytest.fixture
def client(fake):
    app = FastAPI()
    app.include_router(callback.router, prefix="/api/v1/callback")
    app.add_middleware(TenantMiddleware)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):  # same shape as app/main.py
        body = ResponseHelper.error_response(status_code=exc.status_code, title="Http Exception", error=exc.detail)
        return JSONResponse(status_code=exc.status_code, content=jsonable_encoder(body))

    return TestClient(app)


@pytest.fixture
def multi():
    set_tenant_provider(TenantRegistry(Source(A, B, SUSPENDED, ARCHIVED)))


HUB_CALLS = [
    ("plan_status_callback", {"json": {"order_id": "o", "iccid": "i"}}, "plan"),
    ("bundle/sync-all?page_index=3", {}, "sync-all"),
    ("bundle/sync-one", {"json": {"bundle_id": "b1"}}, "sync-one"),
    ("bundle/sync-one-by-id/9", {}, "sync-one-by-id"),
    ("currency/exchange_rate", {"json": {"newRate": 2}}, "exchange-rate"),
]


# ---------- env mode: unchanged ----------

def test_env_mode_routes_run_as_before(client, fake):
    for path, kwargs, _ in HUB_CALLS:
        assert client.post(f"/api/v1/callback/{path}", **kwargs).status_code == 200
    assert [c[0] for c in fake.calls] == [name for _, _, name in HUB_CALLS]
    env_guid = get_tenant_provider().default_tenant().guid
    assert all(c[1] == env_guid for c in fake.calls)  # the env tenant, as before


def test_hub_routes_have_no_reseller_lookup():
    assert not hasattr(callback, "hub_tenant")


# ---------- multi-tenant mode ----------

@pytest.mark.parametrize("path,kwargs,name", HUB_CALLS)
def test_each_hub_callback_runs_for_the_tenant_in_its_url(client, fake, multi, path, kwargs, name):
    r = client.post(f"/t/tenant-b/api/v1/callback/{path}", **kwargs)
    assert r.status_code == 200
    assert fake.calls[0][:2] == (name, "tenant-b")


def test_body_is_read_again_by_the_service(client, fake, multi):
    client.post("/t/tenant-a/api/v1/callback/currency/exchange_rate", json={"resellerId": "res-b", "newRate": 2})
    # The reseller ID in the body no longer picks the tenant: the URL does.
    assert fake.calls == [("exchange-rate", "tenant-a", {"resellerId": "res-b", "newRate": 2})]


def test_sync_all_sync_handler_runs_in_scope(client, fake, multi):
    assert client.post("/t/tenant-a/api/v1/callback/bundle/sync-all?page_index=3").status_code == 200
    assert fake.calls == [("sync-all", "tenant-a", "3")]


def test_suspended_tenant_still_gets_its_hub_callbacks(client, fake, multi):
    assert client.post("/t/tenant-s/api/v1/callback/bundle/sync-all").status_code == 200
    assert fake.calls[0][1] == "tenant-s"


@pytest.mark.parametrize("path,kwargs,name", HUB_CALLS)
def test_callback_without_the_tenant_prefix_is_400_required(client, fake, multi, path, kwargs, name):
    r = client.post(f"/api/v1/callback/{path}?resellerId=res-a", **kwargs)
    assert r.status_code == 400
    assert r.json()["message"] == "tenant_required"
    assert fake.calls == []


@pytest.mark.parametrize("guid", ["nobody", "tenant-x"])  # unknown, archived
def test_unknown_or_archived_tenant_is_404(client, fake, multi, guid):
    r = client.post(f"/t/{guid}/api/v1/callback/bundle/sync-all")
    assert r.status_code == 404
    assert r.json()["message"] == "tenant_not_found"
    assert fake.calls == []


def test_scope_is_restored_after_the_call(client, fake, multi):
    client.post("/t/tenant-a/api/v1/callback/bundle/sync-all")
    with pytest.raises(NoTenantError):
        current_tenant()
