"""SaaS step 0: the tenant interface (app/tenancy). With TENANT_PROVIDER=env nothing changes for callers."""

import threading

import pytest

from app.config.helper import MissingSecretError
from app.tenancy import (TENANT_METADATA_KEY, EnvTenantProvider, NoTenantError, TenantConfig,
                         TenantNotFoundError, TenantStatus, bind_current_tenant, current_tenant,
                         get_optional_tenant_secret, get_tenant_provider, get_tenant_secret, get_tenant_setting,
                         resolve_tenant_for_callback, set_tenant_provider, tenant_guid_from_metadata,
                         tenant_payment_metadata, tenant_scope)

TENANT_A = TenantConfig(guid="tenant-a", settings={"SUPABASE_URL": "https://a.supabase.co"},
                        secrets={"STRIPE_SECRET_KEY": "sk_a", "RESELLER_ID": "reseller-a"},
                        hosts=("API.A.example",))
TENANT_B = TenantConfig(guid="tenant-b", settings={"SUPABASE_URL": "https://b.supabase.co"},
                        secrets={"STRIPE_SECRET_KEY": "sk_b", "RESELLER_ID": "reseller-b"},
                        status=TenantStatus.SUSPENDED)


class TwoTenantProvider:
    """Multi-tenant stand-in: no default tenant."""

    def __init__(self, *tenants):
        self.tenants = {t.guid: t for t in tenants}

    def get(self, guid):
        return self.tenants.get(guid)

    def get_by_host(self, host):
        return next((t for t in self.tenants.values() if host.lower() in t.hosts), None)

    def get_by_reseller_id(self, reseller_id):
        return next((t for t in self.tenants.values() if t.reseller_id == reseller_id), None)

    def list_live(self):
        return [t for t in self.tenants.values() if t.is_live]

    def default_tenant(self):
        return None


@pytest.fixture(autouse=True)
def fresh_provider(monkeypatch):
    monkeypatch.delenv("TENANT_PROVIDER", raising=False)
    monkeypatch.delenv("TENANT_GUID", raising=False)
    set_tenant_provider(None)
    yield
    set_tenant_provider(None)


@pytest.fixture
def two_tenants():
    set_tenant_provider(TwoTenantProvider(TENANT_A, TENANT_B))


# --- single-tenant (env) mode: the current behaviour --------------------------------------------------------

def test_default_provider_is_env_with_one_live_tenant():
    provider = get_tenant_provider()
    assert isinstance(provider, EnvTenantProvider)
    assert current_tenant().guid == "env"
    assert current_tenant().is_live
    assert provider.list_live() == [current_tenant()]


def test_tenant_guid_can_be_set_by_env(monkeypatch):
    monkeypatch.setenv("TENANT_GUID", "11111111-1111-1111-1111-111111111111")
    set_tenant_provider(None)
    assert current_tenant().guid == "11111111-1111-1111-1111-111111111111"


def test_env_tenant_reads_the_environment_at_call_time(monkeypatch):
    monkeypatch.setenv("CLICK_SERVICE_ID", "123")
    assert get_tenant_setting("CLICK_SERVICE_ID") == "123"
    monkeypatch.setenv("CLICK_SERVICE_ID", "456")
    assert get_tenant_setting("CLICK_SERVICE_ID") == "456"
    monkeypatch.delenv("CLICK_SERVICE_ID")
    assert get_tenant_setting("CLICK_SERVICE_ID", "fallback") == "fallback"


def test_env_tenant_secret_and_missing_secret(monkeypatch):
    monkeypatch.setenv("CLICK_SECRET_KEY", "s3cret")
    assert get_tenant_secret("CLICK_SECRET_KEY") == "s3cret"
    monkeypatch.delenv("CLICK_SECRET_KEY")
    with pytest.raises(MissingSecretError) as err:
        get_tenant_secret("CLICK_SECRET_KEY")
    assert "CLICK_SECRET_KEY" in str(err.value)
    assert get_optional_tenant_secret("CLICK_SECRET_KEY") is None


def test_env_tenant_reseller_lookup(monkeypatch):
    monkeypatch.setenv("RESELLER_ID", "reseller-env")
    assert resolve_tenant_for_callback(reseller_id="reseller-env").guid == "env"
    with pytest.raises(TenantNotFoundError):
        resolve_tenant_for_callback(reseller_id="someone-else")


def test_callback_without_tenant_uses_env_tenant():
    # e.g. a payment created before SaaS: its metadata has no tenant_guid
    assert resolve_tenant_for_callback(tenant_guid=tenant_guid_from_metadata({"order_id": "1"})).guid == "env"


def test_payment_metadata_round_trip():
    metadata = {"order_id": "42", **tenant_payment_metadata()}
    assert metadata[TENANT_METADATA_KEY] == "env"
    assert resolve_tenant_for_callback(tenant_guid=tenant_guid_from_metadata(metadata)).guid == "env"


# --- multi-tenant mode -----------------------------------------------------------------------------------

def test_no_tenant_set_in_multi_tenant_mode_fails_loudly(two_tenants):
    with pytest.raises(NoTenantError):
        current_tenant()
    with pytest.raises(TenantNotFoundError):
        resolve_tenant_for_callback()


def test_tenant_scope_switches_and_restores(two_tenants):
    with tenant_scope(TENANT_A):
        assert get_tenant_secret("STRIPE_SECRET_KEY") == "sk_a"
        with tenant_scope(TENANT_B):
            assert get_tenant_setting("SUPABASE_URL") == "https://b.supabase.co"
            assert tenant_payment_metadata() == {TENANT_METADATA_KEY: "tenant-b"}
        assert get_tenant_secret("STRIPE_SECRET_KEY") == "sk_a"
    with pytest.raises(NoTenantError):
        current_tenant()


def test_tenant_values_do_not_fall_back_to_env(two_tenants, monkeypatch):
    monkeypatch.setenv("CLICK_SECRET_KEY", "from-env")
    with tenant_scope(TENANT_A):
        with pytest.raises(MissingSecretError):
            get_tenant_secret("CLICK_SECRET_KEY")
        assert get_tenant_setting("CLICK_SERVICE_ID") is None


def test_callback_resolution_by_metadata_and_reseller(two_tenants):
    assert resolve_tenant_for_callback(tenant_guid="tenant-b") is TENANT_B  # suspended still resolved
    assert resolve_tenant_for_callback(reseller_id="reseller-a") is TENANT_A
    with pytest.raises(TenantNotFoundError):
        resolve_tenant_for_callback(tenant_guid="unknown")


def test_list_live_skips_suspended(two_tenants):
    assert get_tenant_provider().list_live() == [TENANT_A]


def test_bound_function_keeps_its_tenant_in_another_thread(two_tenants):
    seen = {}

    def job():
        seen["key"] = get_tenant_secret("STRIPE_SECRET_KEY")

    with tenant_scope(TENANT_A):
        thread = threading.Thread(target=bind_current_tenant(job))
    thread.start()
    thread.join()
    assert seen["key"] == "sk_a"


def test_secrets_are_hidden_and_read_only():
    assert "sk_a" not in repr(TENANT_A)
    assert TENANT_A.hosts == ("api.a.example",)
    with pytest.raises(TypeError):
        TENANT_A.secrets["STRIPE_SECRET_KEY"] = "changed"
