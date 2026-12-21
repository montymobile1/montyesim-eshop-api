"""SaaS wave 2: MM Hub callbacks find their tenant from the reseller ID (multi-tenant mode only).

The real router of app/api/v1/callback.py is mounted on a small app with a fake CallbackService, so no network,
Supabase or MM Hub is reached.
"""

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from app.schemas.response import ResponseHelper
from app.tenancy import TenantConfig, TenantStatus, current_tenant, get_tenant_provider, set_tenant_provider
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

    def get_by_host(self, host):
        return None

    def get_by_reseller_id(self, reseller_id):
        return next((t for t in self.tenants.values() if t.reseller_id == reseller_id), None)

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

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):  # same shape as app/main.py
        body = ResponseHelper.error_response(status_code=exc.status_code, title="Http Exception", error=exc.detail)
        return JSONResponse(status_code=exc.status_code, content=jsonable_encoder(body))

    return TestClient(app)


@pytest.fixture
def multi():
    set_tenant_provider(TenantRegistry(Source(A, B, SUSPENDED, ARCHIVED)))


# ---------- env mode: unchanged ----------

def test_env_mode_routes_run_as_before_without_any_resolution(client, fake, monkeypatch):
    def boom(**kwargs):
        raise AssertionError("no tenant resolution in env mode")

    monkeypatch.setattr(callback, "resolve_tenant_for_callback", boom)
    assert client.post("/api/v1/callback/plan_status_callback", json={"order_id": "o", "iccid": "i"}).status_code == 200
    assert client.post("/api/v1/callback/bundle/sync-all").status_code == 200
    assert client.post("/api/v1/callback/bundle/sync-one", json={"bundle_id": "b"}).status_code == 200
    assert client.post("/api/v1/callback/bundle/sync-one-by-id/42").status_code == 200
    assert client.post("/api/v1/callback/currency/exchange_rate",
                       json={"resellerId": "anything", "newRate": 1}).status_code == 200
    names = [c[0] for c in fake.calls]
    assert names == ["plan", "sync-all", "sync-one", "sync-one-by-id", "exchange-rate"]
    env_guid = get_tenant_provider().default_tenant().guid
    assert all(c[1] == env_guid for c in fake.calls)  # the env tenant, as before


def test_env_mode_dependency_does_not_read_the_body(monkeypatch):
    class NoBody:
        async def json(self):
            raise AssertionError("body read in env mode")

    import asyncio
    assert asyncio.run(callback.hub_tenant(NoBody())) is None


# ---------- multi-tenant mode ----------

def test_exchange_rate_runs_for_the_tenant_of_resellerId(client, fake, multi):
    r = client.post("/api/v1/callback/currency/exchange_rate", json={"resellerId": "res-b", "newRate": 2})
    assert r.status_code == 200
    assert fake.calls == [("exchange-rate", "tenant-b", {"resellerId": "res-b", "newRate": 2})]  # body re-read ok


def test_sync_one_uses_snake_case_reseller_id(client, fake, multi):
    r = client.post("/api/v1/callback/bundle/sync-one", json={"bundle_id": "b1", "reseller_id": "res-a"})
    assert r.status_code == 200
    assert fake.calls[0][:2] == ("sync-one", "tenant-a")


@pytest.mark.parametrize("query", ["resellerId=res-b", "reseller_id=res-b"])
def test_sync_all_takes_reseller_id_from_query_and_runs_sync_handler_in_scope(client, fake, multi, query):
    r = client.post(f"/api/v1/callback/bundle/sync-all?page_index=3&{query}")
    assert r.status_code == 200
    assert fake.calls == [("sync-all", "tenant-b", "3")]


def test_sync_one_by_id_and_plan_status(client, fake, multi):
    assert client.post("/api/v1/callback/bundle/sync-one-by-id/9?resellerId=res-a").status_code == 200
    assert client.post("/api/v1/callback/plan_status_callback",
                       json={"order_id": "o", "iccid": "i", "resellerId": "res-b"}).status_code == 200
    assert [c[:2] for c in fake.calls] == [("sync-one-by-id", "tenant-a"), ("plan", "tenant-b")]


def test_body_wins_over_query(client, fake, multi):
    client.post("/api/v1/callback/currency/exchange_rate?resellerId=res-a", json={"resellerId": "res-b"})
    assert fake.calls[0][1] == "tenant-b"


def test_suspended_tenant_still_gets_its_hub_callbacks(client, fake, multi):
    assert client.post("/api/v1/callback/bundle/sync-all?resellerId=res-s").status_code == 200
    assert fake.calls[0][1] == "tenant-s"


@pytest.mark.parametrize("path,kwargs", [
    ("/api/v1/callback/bundle/sync-all", {}),
    ("/api/v1/callback/bundle/sync-one-by-id/1", {}),
    ("/api/v1/callback/plan_status_callback", {"json": {"order_id": "o", "iccid": "i"}}),
    ("/api/v1/callback/currency/exchange_rate", {"json": {"resellerId": "", "newRate": 1}}),
    ("/api/v1/callback/bundle/sync-one", {"content": b"not json"}),
])
def test_missing_reseller_id_is_400_required(client, fake, multi, path, kwargs):
    r = client.post(path, **kwargs)
    assert r.status_code == 400
    assert r.json()["message"] == callback.TENANT_RESELLER_ID_REQUIRED
    assert fake.calls == []


@pytest.mark.parametrize("reseller", ["nobody", "res-x"])  # unknown, archived
def test_unknown_or_archived_reseller_is_400_unknown(client, fake, multi, reseller):
    r = client.post(f"/api/v1/callback/bundle/sync-all?resellerId={reseller}")
    assert r.status_code == 400
    assert r.json()["message"] == callback.TENANT_RESELLER_ID_UNKNOWN
    assert fake.calls == []


def test_scope_is_restored_after_the_call(client, fake, multi):
    client.post("/api/v1/callback/bundle/sync-all?resellerId=res-a")
    from app.tenancy import NoTenantError
    with pytest.raises(NoTenantError):
        current_tenant()
