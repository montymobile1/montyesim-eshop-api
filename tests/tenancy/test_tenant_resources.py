"""tenant_resource: one object per tenant in multi-tenant mode, no caching in env mode (as today)."""

import pytest

from app.tenancy import TenantConfig, set_tenant_provider, tenant_scope
from app.tenancy.resources import reset_tenant_resources, tenant_resource

TENANT_A = TenantConfig(guid="a", settings={"URL": "https://a"}, settings_version=1)
TENANT_A_V2 = TenantConfig(guid="a", settings={"URL": "https://a2"}, settings_version=2)
TENANT_B = TenantConfig(guid="b", settings={"URL": "https://b"}, settings_version=1)


@pytest.fixture(autouse=True)
def clean():
    set_tenant_provider(None)
    reset_tenant_resources()
    yield
    set_tenant_provider(None)
    reset_tenant_resources()


def build(tenant):
    return {"url": tenant.setting("URL")}


def test_env_mode_builds_on_every_call(monkeypatch):
    monkeypatch.setenv("URL", "https://env")
    first = tenant_resource("client", build)
    second = tenant_resource("client", build)
    assert first == second == {"url": "https://env"}
    assert first is not second


def test_one_object_per_tenant():
    with tenant_scope(TENANT_A):
        a1 = tenant_resource("client", build)
        a2 = tenant_resource("client", build)
    with tenant_scope(TENANT_B):
        b = tenant_resource("client", build)
    assert a1 is a2
    assert a1["url"] == "https://a" and b["url"] == "https://b"


def test_new_settings_version_rebuilds():
    with tenant_scope(TENANT_A):
        old = tenant_resource("client", build)
    with tenant_scope(TENANT_A_V2):
        new = tenant_resource("client", build)
    assert old is not new and new["url"] == "https://a2"


def test_reset_one_tenant():
    with tenant_scope(TENANT_A):
        a = tenant_resource("client", build)
    with tenant_scope(TENANT_B):
        b = tenant_resource("client", build)
    reset_tenant_resources("a")
    with tenant_scope(TENANT_A):
        assert tenant_resource("client", build) is not a
    with tenant_scope(TENANT_B):
        assert tenant_resource("client", build) is b


def test_is_env_mode():
    from app.tenancy import is_env_mode
    assert is_env_mode() is True

    class Other:
        def default_tenant(self):
            return None

    set_tenant_provider(Other())
    assert is_env_mode() is False
