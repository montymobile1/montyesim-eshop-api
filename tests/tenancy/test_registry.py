"""SaaS: the caching registry in front of a tenant source (cache-aside, TTL, not-found cache, locks)."""

import threading
import time

import pytest

from app.tenancy import TenantConfig, set_tenant_provider, tenant_resource, tenant_scope
from app.tenancy import resources
from app.tenancy.registry import MISSING, TenantRegistry

A = TenantConfig(guid="g-a", hosts=("api.a.example",), secrets={"RESELLER_ID": "res-a"})
B = TenantConfig(guid="g-b", secrets={"RESELLER_ID": "res-b"})


class CountingSource:
    def __init__(self, *tenants, delay=0.0):
        self.tenants = {t.guid: t for t in tenants}
        self.calls = {"get": 0, "host": 0, "reseller": 0, "live": 0}
        self.delay = delay
        self._lock = threading.Lock()

    def _count(self, kind):
        with self._lock:
            self.calls[kind] += 1
        if self.delay:
            time.sleep(self.delay)

    def get(self, guid):
        self._count("get")
        return self.tenants.get(guid)

    def get_by_host(self, host):
        self._count("host")
        return next((t for t in self.tenants.values() if host in t.hosts), None)

    def get_by_reseller_id(self, reseller_id):
        self._count("reseller")
        return next((t for t in self.tenants.values() if t.reseller_id == reseller_id), None)

    def list_live(self):
        self._count("live")
        return [t for t in self.tenants.values() if t.is_live]

    def default_tenant(self):
        return None


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture(autouse=True)
def clean():
    resources.reset_tenant_resources()
    set_tenant_provider(None)
    yield
    resources.reset_tenant_resources()
    set_tenant_provider(None)


def make(clock, *tenants, **kwargs):
    source = CountingSource(*tenants, **{k: v for k, v in kwargs.items() if k == "delay"})
    registry = TenantRegistry(source, ttl_seconds=kwargs.get("ttl", 300), not_found_ttl_seconds=kwargs.get("nf", 30),
                              clock=clock)
    return source, registry


def test_found_tenant_is_cached_until_the_ttl(clock):
    source, registry = make(clock, A)
    assert registry.get("g-a") is A
    assert registry.get("g-a") is A
    assert source.calls["get"] == 1
    clock.now += 301
    assert registry.get("g-a") is A
    assert source.calls["get"] == 2


def test_unknown_guid_uses_the_short_not_found_cache(clock):
    source, registry = make(clock, A)
    for _ in range(5):
        assert registry.get("random") is None
    assert source.calls["get"] == 1
    clock.now += 31
    assert registry.get("random") is None
    assert source.calls["get"] == 2


def test_peek(clock):
    _, registry = make(clock, A)
    assert registry.peek("g-a") is MISSING
    registry.get("g-a")
    registry.get("zzz")
    assert registry.peek("g-a") is A
    assert registry.peek("zzz") is None


def test_ttl_defaults_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("TENANT_CACHE_TTL_SECONDS", "12")
    monkeypatch.setenv("TENANT_NOT_FOUND_TTL_SECONDS", "bad")
    registry = TenantRegistry(CountingSource())
    assert registry._ttl == 12 and registry._not_found_ttl == 30


def test_concurrent_first_loads_reach_the_source_once(clock):
    source, registry = make(clock, A, delay=0.05)
    results = []
    threads = [threading.Thread(target=lambda: results.append(registry.get("g-a"))) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [A] * 10
    assert source.calls["get"] == 1


def test_host_and_reseller_lookups_are_cached(clock):
    source, registry = make(clock, A, B)
    assert registry.get_by_host("API.A.example") is A
    assert registry.get_by_host("api.a.example") is A
    assert registry.get_by_host("unknown.example") is None
    assert registry.get_by_host("unknown.example") is None
    assert source.calls["host"] == 2
    assert registry.get_by_reseller_id("res-b") is B
    assert registry.get_by_reseller_id("res-b") is B
    assert source.calls["reseller"] == 1
    # the tenant itself came from the lookup, so a GUID read needs no source call
    assert registry.get("g-a") is A and source.calls["get"] == 0


def test_list_live_is_cached(clock):
    source, registry = make(clock, A, B)
    assert [t.guid for t in registry.list_live()] == ["g-a", "g-b"]
    registry.list_live()
    assert source.calls["live"] == 1
    clock.now += 301
    registry.list_live()
    assert source.calls["live"] == 2


def test_invalidate_drops_the_tenant_its_lookups_and_its_objects(clock):
    source, registry = make(clock, A, B)
    set_tenant_provider(registry)
    registry.get("g-a")
    registry.get("g-b")
    registry.get_by_host("api.a.example")
    registry.get_by_reseller_id("res-a")
    registry.get_by_host("new.example")  # not found, cached
    built = []
    with tenant_scope(A):
        tenant_resource("client", lambda t: built.append(t.guid) or object())
    with tenant_scope(B):
        tenant_resource("client", lambda t: built.append(t.guid) or object())
    registry.invalidate("g-a")
    assert ("g-a", "client") not in resources._resources
    assert ("g-b", "client") in resources._resources
    registry.get("g-a")
    registry.get("g-b")
    assert source.calls["get"] == 3  # g-a, g-b initially, g-a again
    registry.get_by_host("api.a.example")
    registry.get_by_reseller_id("res-a")
    registry.get_by_host("new.example")  # not-found lookups are dropped too (a new host may now exist)
    assert source.calls["host"] == 4 and source.calls["reseller"] == 2


def test_invalidate_all(clock):
    source, registry = make(clock, A, B)
    set_tenant_provider(registry)
    registry.get("g-a")
    registry.list_live()
    with tenant_scope(A):
        tenant_resource("client", lambda t: object())
    registry.invalidate_all()
    assert resources._resources == {}
    registry.get("g-a")
    registry.list_live()
    assert source.calls["get"] == 2 and source.calls["live"] == 2


def test_not_found_cache_is_bounded(clock, monkeypatch):
    monkeypatch.setattr("app.tenancy.registry.MAX_NOT_FOUND_ENTRIES", 50)
    _, registry = make(clock, A)
    registry.get("g-a")
    for i in range(200):
        registry.get(f"random-{i}")
    assert len(registry._by_guid) <= 51
    assert registry.peek("g-a") is A  # found tenants are kept


def test_default_tenant_is_the_source_one(clock):
    _, registry = make(clock, A)
    assert registry.default_tenant() is None
