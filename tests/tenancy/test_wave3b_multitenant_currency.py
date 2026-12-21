"""SaaS wave 3b, end to end: the real app in multi-tenant mode, each tenant with its own DEFAULT_CURRENCY and
WHATSAPP_NUMBER (tenant settings), while the shared backend's environment holds other values.

Same set-up as test_wave3a_multitenant_app.py (its fakes are reused: in-memory Supabase per tenant, fake Hub
client, no network) with a fresh import of the app package in multi-tenant mode, restored afterwards. Shows that:
  * /app/configurations returns each tenant's default currency and WhatsApp number;
  * an endpoint whose X-Currency header defaults to DEFAULT_CURRENCY uses each tenant's currency when the header
    is not sent (the default is no longer fixed when the app is imported), and the sent header still wins.
"""

import importlib
import json
import sys
from types import SimpleNamespace

import httpx
import pytest
import supabase

from tests.tenancy import test_wave3a_multitenant_app as w3a

TENANTS = {"tenants": [
    {"guid": w3a.GUID_A, "status": "live", "settings_version": 1,
     "settings": {"SUPABASE_URL": w3a.URL_A, "ESIM_HUB_BASE_URL": w3a.HUB_A,
                  "DEFAULT_CURRENCY": "EUR", "WHATSAPP_NUMBER": "111"},
     "secrets": {"SUPABASE_KEY": "supabase-key-a", "ESIM_HUB_API_KEY": "hub-key-a",
                 "ESIM_HUB_TENANT_KEY": "hub-tenant-a", "RESELLER_ID": "reseller-a"}},
    {"guid": w3a.GUID_B, "status": "live", "settings_version": 1,
     "settings": {"SUPABASE_URL": w3a.URL_B, "ESIM_HUB_BASE_URL": w3a.HUB_B,
                  "DEFAULT_CURRENCY": "USD", "WHATSAPP_NUMBER": "222"},
     "secrets": {"SUPABASE_KEY": "supabase-key-b", "ESIM_HUB_API_KEY": "hub-key-b",
                 "ESIM_HUB_TENANT_KEY": "hub-tenant-b", "RESELLER_ID": "reseller-b"}},
]}


@pytest.fixture(scope="module")
def mt(tmp_path_factory):
    from fastapi.testclient import TestClient

    tenants_file = tmp_path_factory.mktemp("wave3b") / "tenants.json"
    tenants_file.write_text(json.dumps(TENANTS), encoding="utf-8")

    saved_modules = {name: sys.modules[name] for name in w3a._app_module_names()}
    if "app.tenancy" in saved_modules:
        saved_modules["app.tenancy"].set_tenant_provider(None)
        saved_modules["app.tenancy"].reset_tenant_resources()
    for name in saved_modules:
        del sys.modules[name]

    mp = pytest.MonkeyPatch()
    mp.setenv("TENANT_PROVIDER", "file")
    mp.setenv("TENANT_CONFIG_FILE", str(tenants_file))
    # the shared backend's own environment: never used for a tenant in multi-tenant mode
    mp.setenv("DEFAULT_CURRENCY", "GBP")
    mp.setenv("WHATSAPP_NUMBER", "999")
    mp.setenv("SYSTEM_CURRENCY", "USD")
    mp.delenv("TENANT_GUID", raising=False)
    mp.delenv("TENANT_HOST_CHECK_ENABLED", raising=False)
    mp.delenv("LINKAJA_ENABLED", raising=False)
    mp.setattr(supabase, "create_client", w3a.fake_create_client)
    mp.setattr(httpx, "AsyncClient", w3a.async_client_factory)
    mp.setattr(httpx, "get", w3a.fake_httpx_get)
    tenancy = None
    try:
        w3a.REC.clear()
        main = importlib.import_module("app.main")
        tenancy = importlib.import_module("app.tenancy")
        assert not tenancy.is_env_mode()
        with TestClient(main.esim_app) as client:
            yield SimpleNamespace(main=main, client=client)
    finally:
        if tenancy is not None:
            tenancy.set_tenant_provider(None)
            tenancy.reset_tenant_resources()
        mp.undo()
        for name in w3a._app_module_names():
            del sys.modules[name]
        sys.modules.update(saved_modules)


def _headers(guid, **extra):
    return {"X-Tenant-Id": guid, "x-device-id": "device-1", **extra}


def test_configurations_return_each_tenants_values(mt):
    a = w3a._config_values(mt.client.get("/api/v1/app/configurations", headers=_headers(w3a.GUID_A)))
    b = w3a._config_values(mt.client.get("/api/v1/app/configurations", headers=_headers(w3a.GUID_B)))
    assert (a["default_currency"], a["WHATSAPP_NUMBER"]) == ("EUR", "111")
    assert (b["default_currency"], b["WHATSAPP_NUMBER"]) == ("USD", "222")


def test_x_currency_default_is_each_tenants_currency(mt):
    def balance(guid, token, **extra):
        response = mt.client.get("/api/v1/wallet/user_wallet_by_user",
                                 headers=_headers(guid, Authorization=f"Bearer {token}", **extra))
        assert response.status_code == 200, response.text
        return response.json()["data"]["balance"]

    # no X-Currency header: tenant A's DEFAULT_CURRENCY is EUR (rate 2.0 in A's database), B's is USD
    assert balance(w3a.GUID_A, "token-a") == pytest.approx(20.0)
    assert balance(w3a.GUID_B, "token-b") == pytest.approx(10.0)
    # a header sent by the client still wins
    assert balance(w3a.GUID_B, "token-b", **{"X-Currency": "EUR"}) == pytest.approx(30.0)
    assert balance(w3a.GUID_A, "token-a", **{"X-Currency": "USD"}) == pytest.approx(10.0)


def test_openapi_shows_no_fixed_currency_default_in_multi_tenant_mode(mt):
    spec = mt.client.get("/openapi.json").json()
    params = spec["paths"]["/api/v1/wallet/user_wallet_by_user"]["get"]["parameters"]
    x_currency = next(p for p in params if p["name"] == "x-currency")
    assert "default" not in x_currency["schema"]  # not the shared backend's GBP
