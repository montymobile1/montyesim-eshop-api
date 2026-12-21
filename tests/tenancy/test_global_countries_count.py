"""GLOBAL_COUNTRIES_COUNT is converted to a number (empty or invalid -> 50), per client in multi-tenant mode."""

import pytest

from app.services.home_service import global_countries_count
from app.tenancy import TenantConfig, set_tenant_provider, tenant_scope


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("GLOBAL_COUNTRIES_COUNT", raising=False)
    set_tenant_provider(None)
    yield
    set_tenant_provider(None)


@pytest.mark.parametrize("value, expected", [
    (None, 50),       # not set: unchanged behaviour
    ("", 50),         # empty (as in .env.example): used to raise, now the default
    ("  ", 50),
    ("30", 30),       # set: used to raise TypeError on land bundles, now a number
    (" 12 ", 12),
    ("abc", 50),      # invalid: default
])
def test_env_mode(monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv("GLOBAL_COUNTRIES_COUNT", value)
    result = global_countries_count()
    assert result == expected and isinstance(result, int)


class Provider:
    def __init__(self, *tenants):
        self.tenants = {t.guid: t for t in tenants}

    def get(self, guid):
        return self.tenants.get(guid)

    def get_by_reseller_id(self, reseller_id):
        return None

    def list_live(self):
        return list(self.tenants.values())

    def default_tenant(self):
        return None


def test_per_client_in_multi_tenant_mode(monkeypatch):
    monkeypatch.setenv("GLOBAL_COUNTRIES_COUNT", "99")  # shared env is not used for clients
    a = TenantConfig(guid="a", settings={"GLOBAL_COUNTRIES_COUNT": "20"})
    b = TenantConfig(guid="b")
    set_tenant_provider(Provider(a, b))
    with tenant_scope(a):
        assert global_countries_count() == 20
    with tenant_scope(b):
        assert global_countries_count() == 50
