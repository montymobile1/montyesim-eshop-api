"""SaaS wave 3a: objects built once (at import) work for every tenant in multi-tenant mode.

  * repositories resolve their Supabase client / table from the current tenant on each use;
  * esim_hub_service_instance() / dcb_service_instance() return a stand-in (app.tenancy.proxy) that runs every
    call on the current tenant's real instance;
  * single-tenant (env) mode: exactly as before (client built in the repository constructor, real instances).
"""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from app.config import config as config_module
from app.repo import base_repo
from app.repo.base_repo import BaseRepository
from app.services.integration.dcb_service import DCBService
from app.services.integration.esim_hub_service import EsimHubService
from app.tenancy import (NoTenantError, TenantConfig, reset_tenant_resources, set_tenant_provider, tenant_resource,
                         tenant_scope)
from app.tenancy.proxy import TenantBoundProxy, tenant_bound

A = TenantConfig(guid="tenant-a", settings={"SUPABASE_URL": "https://a.supabase.co", "ESIM_HUB_BASE_URL": "https://hub-a"},
                 secrets={"SUPABASE_KEY": "key-a", "ESIM_HUB_API_KEY": "hub-key-a", "ESIM_HUB_TENANT_KEY": "ht-a"})
B = TenantConfig(guid="tenant-b", settings={"SUPABASE_URL": "https://b.supabase.co", "ESIM_HUB_BASE_URL": "https://hub-b"},
                 secrets={"SUPABASE_KEY": "key-b", "ESIM_HUB_API_KEY": "hub-key-b", "ESIM_HUB_TENANT_KEY": "ht-b"})


class MultiProvider:
    def __init__(self, *tenants):
        self.tenants = {t.guid: t for t in tenants}

    def get(self, guid):
        return self.tenants.get(guid)

    def get_by_host(self, host):
        return None

    def get_by_reseller_id(self, reseller_id):
        return None

    def list_live(self):
        return list(self.tenants.values())

    def default_tenant(self):
        return None


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("TENANT_PROVIDER", "TENANT_GUID"):
        monkeypatch.delenv(name, raising=False)
    set_tenant_provider(None)
    reset_tenant_resources()
    yield
    set_tenant_provider(None)
    reset_tenant_resources()


@pytest.fixture
def multi():
    set_tenant_provider(MultiProvider(A, B))


@pytest.fixture
def fake_create_client(monkeypatch):
    """create_client records (url, key) and returns a MagicMock client tagged with its url."""
    made = []

    def create(url, key, options=None):
        client = MagicMock(name=f"client:{url}")
        client.url = url
        client.table.side_effect = lambda name: ("table", url, name)
        made.append((url, key))
        return client

    monkeypatch.setattr(config_module, "create_client", create)
    return made


# --- proxy ------------------------------------------------------------------------------------------------------

class Thing:
    def __init__(self, guid):
        self.guid = guid
        self.counter = 0

    def who(self):
        return self.guid

    async def who_async(self):
        await asyncio.sleep(0)
        return self.guid


def test_proxy_needs_no_tenant_to_be_built_and_refuses_to_guess(multi):
    proxy = tenant_bound("thing", lambda tenant: Thing(tenant.guid))
    with pytest.raises(NoTenantError):
        proxy.who()
    assert isinstance(proxy, TenantBoundProxy)  # outside any tenant: just the proxy
    assert "thing" in repr(proxy)


def test_proxy_forwards_to_the_current_tenant_object(multi):
    built = []
    proxy = tenant_bound("thing", lambda tenant: built.append(tenant.guid) or Thing(tenant.guid))
    with tenant_scope(A):
        assert proxy.who() == "tenant-a"
        assert asyncio.run(proxy.who_async()) == "tenant-a"
        assert isinstance(proxy, Thing)
        proxy.counter = 5  # set on tenant A's object only
    with tenant_scope(B):
        assert proxy.who() == "tenant-b"
        assert asyncio.run(proxy.who_async()) == "tenant-b"
        assert proxy.counter == 0
    with tenant_scope(A):
        assert proxy.counter == 5
        assert proxy.tenant_target() is tenant_resource("thing", lambda t: None)
    assert built == ["tenant-a", "tenant-b"]  # one object per tenant


def test_proxy_method_read_in_one_tenant_stays_bound_to_it(multi):
    proxy = tenant_bound("thing", lambda tenant: Thing(tenant.guid))
    with tenant_scope(A):
        method = proxy.who
    with tenant_scope(B):
        assert method() == "tenant-a"  # a bound method: resolve inside the request, never keep it across tenants
        assert proxy.who() == "tenant-b"


async def _interleaved(proxy):
    async def run(tenant):
        with tenant_scope(tenant):
            results = []
            for _ in range(20):
                results.append(await proxy.who_async())
            return set(results)

    return await asyncio.gather(run(A), run(B), run(A), run(B))


def test_proxy_concurrent_tasks_do_not_mix(multi):
    proxy = tenant_bound("thing", lambda tenant: Thing(tenant.guid))
    assert asyncio.run(_interleaved(proxy)) == [{"tenant-a"}, {"tenant-b"}, {"tenant-a"}, {"tenant-b"}]


# --- factories --------------------------------------------------------------------------------------------------

def test_env_mode_factories_return_real_instances(monkeypatch):
    monkeypatch.setenv("ESIM_HUB_BASE_URL", "https://hub-env")
    monkeypatch.setenv("ESIM_HUB_API_KEY", "k-env")
    hub = config_module.esim_hub_service_instance()
    assert type(hub) is EsimHubService
    assert hub._EsimHubService__base_url == "https://hub-env"
    with patch.object(config_module, "get_config", return_value="NONE") as get_config:
        dcb = config_module.dcb_service_instance()
    assert type(dcb) is DCBService
    get_config.assert_called_once_with("DEFAULT_DCB_PROVIDER", "NONE")  # read when the factory is called


def test_multi_tenant_hub_factory_is_lazy_and_per_tenant(multi):
    hub = config_module.esim_hub_service_instance()  # no tenant: nothing read
    assert type(hub) is TenantBoundProxy
    for tenant, t in ((A, "a"), (B, "b")):
        with tenant_scope(tenant):
            assert isinstance(hub, EsimHubService)
            assert hub._EsimHubService__base_url == f"https://hub-{t}"
            assert hub._EsimHubService__api_key == f"hub-key-{t}"
            assert hub._EsimHubService__tenant_key == f"ht-{t}"


def test_multi_tenant_dcb_provider_is_chosen_per_tenant_on_first_use(multi):
    providers = {"tenant-a": "MONTY", "tenant-b": "NONE"}
    reads = []

    def get_config(key, default=None):
        from app.tenancy import current_tenant
        reads.append((current_tenant().guid, key))
        return providers[current_tenant().guid] if key == "DEFAULT_DCB_PROVIDER" else default

    with patch.object(config_module, "get_config", side_effect=get_config):
        dcb = config_module.dcb_service_instance()
        assert reads == []  # nothing read at construction (import time)
        with tenant_scope(A):
            assert type(dcb.tenant_target()).__name__ == "MontyDCBService"
        with tenant_scope(B):
            assert type(dcb.tenant_target()) is DCBService
            assert isinstance(dcb, DCBService)
    assert reads == [("tenant-a", "DEFAULT_DCB_PROVIDER"), ("tenant-b", "DEFAULT_DCB_PROVIDER")]


# --- repositories -----------------------------------------------------------------------------------------------

def test_env_mode_repository_builds_its_client_in_the_constructor(fake_create_client):
    repo = BaseRepository("currency", MagicMock())
    assert fake_create_client == [("https://dummy.supabase.co", config_module.SUPABASE_KEY)]
    assert "client" in repo.__dict__ and "table" in repo.__dict__  # stored on the instance, as before
    assert repo.table == ("table", "https://dummy.supabase.co", "currency")
    assert repo.client is repo.__dict__["client"]


def test_env_mode_repository_constructor_uses_the_patchable_supabase_client(monkeypatch):
    client = MagicMock(name="db")
    monkeypatch.setattr(base_repo, "supabase_client", lambda: client)
    repo = BaseRepository("currency", MagicMock())
    assert repo.client is client
    client.table.assert_called_once_with("currency")


def test_multi_tenant_repository_built_without_tenant_uses_each_tenant_database(multi, fake_create_client):
    repo = BaseRepository("currency", MagicMock())  # e.g. at import: no client is built
    assert fake_create_client == []
    with pytest.raises(NoTenantError):
        repo.table
    with tenant_scope(A):
        assert repo.table == ("table", "https://a.supabase.co", "currency")
        assert repo.client.url == "https://a.supabase.co"
    with tenant_scope(B):
        assert repo.table == ("table", "https://b.supabase.co", "currency")
    with tenant_scope(A):
        repo.table
    # one shared (session-free) client per tenant
    assert fake_create_client == [("https://a.supabase.co", "key-a"), ("https://b.supabase.co", "key-b")]


def test_multi_tenant_repository_attribute_set_by_a_test_still_wins(multi):
    repo = BaseRepository("currency", MagicMock())
    repo.table = "mocked"
    assert repo.table == "mocked"


def test_admin_repository_resolves_per_tenant(multi, fake_create_client):
    from app.repo.admin.base import AdminBaseRepository
    repo = AdminBaseRepository("promotion")
    with tenant_scope(B):
        assert repo.client.url == "https://b.supabase.co"
        assert repo.table == ("table", "https://b.supabase.co", "promotion")
    assert repo.table_name == "promotion"


def test_multi_tenant_dcb_reads_the_provider_from_the_tenant_database_without_deadlock(multi, monkeypatch):
    """The DCB factory runs inside tenant_resource and reads app_config through a repository, whose client is
    itself a tenant resource (shared_supabase_client): the nested use must not block."""
    import threading
    from types import SimpleNamespace

    class Query:
        def __init__(self, url):
            self.url = url

        def __getattr__(self, name):
            return lambda *a, **k: self

        def execute(self):
            provider = "MONTY" if self.url == "https://a.supabase.co" else "NONE"
            return SimpleNamespace(data=[{"id": 1, "key": "DEFAULT_DCB_PROVIDER", "value": provider}])

    monkeypatch.setattr(config_module, "create_client",
                        lambda url, key, options=None: SimpleNamespace(table=lambda name: Query(url)))
    dcb = config_module.dcb_service_instance()
    result = {}

    def run():
        with tenant_scope(A):
            result["a"] = type(dcb.tenant_target()).__name__
        with tenant_scope(B):
            result["b"] = type(dcb.tenant_target()).__name__

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive(), "dcb_service_instance() deadlocked inside tenant_resource"
    assert result == {"a": "MontyDCBService", "b": "DCBService"}
