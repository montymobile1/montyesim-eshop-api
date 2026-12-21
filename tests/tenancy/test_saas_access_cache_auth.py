"""SaaS step: per-tenant cache keys and per-tenant SUPABASE_JWT_SECRET (user and admin auth).

Multi-tenant mode: tenant A never reads, overwrites or clears tenant B's cached data, and a token signed with
tenant B's JWT secret is refused for tenant A. Env mode: keys and checks exactly as before. No network.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import aiocache
import jwt
import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel

from app.services.cache_service import CacheService
from app.tenancy import NoTenantError, TenantConfig, reset_tenant_resources, set_tenant_provider, tenant_scope

TENANT_A = TenantConfig(guid="tenant-a", settings={"SUPABASE_URL": "https://a.supabase.co"},
                        secrets={"SUPABASE_KEY": "service-key-a", "SUPABASE_JWT_SECRET": "jwt-secret-a" * 4})
TENANT_B = TenantConfig(guid="tenant-b", settings={"SUPABASE_URL": "https://b.supabase.co"},
                        secrets={"SUPABASE_KEY": "service-key-b", "SUPABASE_JWT_SECRET": "jwt-secret-b" * 4})
TENANT_NO_JWT = TenantConfig(guid="tenant-c", settings={"SUPABASE_URL": "https://c.supabase.co"},
                             secrets={"SUPABASE_KEY": "service-key-c"})


class TwoTenantProvider:
    """Multi-tenant stand-in: no default tenant."""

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


class Item(BaseModel):
    name: str


@pytest.fixture(autouse=True)
def fresh_provider(monkeypatch):
    monkeypatch.delenv("TENANT_PROVIDER", raising=False)
    monkeypatch.delenv("TENANT_GUID", raising=False)
    set_tenant_provider(None)
    reset_tenant_resources()
    yield
    set_tenant_provider(None)
    reset_tenant_resources()


@pytest.fixture
def multi_tenant():
    set_tenant_provider(TwoTenantProvider(TENANT_A, TENANT_B, TENANT_NO_JWT))


@pytest.fixture
def empty_cache():
    asyncio.run(aiocache.caches.get("default").clear())
    yield aiocache.caches.get("default")
    asyncio.run(aiocache.caches.get("default").clear())


# --- cache -------------------------------------------------------------------------------------------------

def test_env_mode_cache_keys_unchanged(empty_cache):
    async def run():
        await CacheService.add_to_cache("home:v1:EUR:en", Item(name="env"))
        assert await empty_cache.get("home:v1:EUR:en") is not None  # the raw key, no prefix
        assert (await CacheService.read_from_cache("home:v1:EUR:en", Item)).name == "env"
        await CacheService.add_to_cache("by_region:x", [Item(name="l")])
        assert [i.name for i in await CacheService.read_list_from_cache("by_region:x", Item)] == ["l"]
        await CacheService.delete_by_prefix("home:")
        assert await CacheService.read_from_cache("home:v1:EUR:en", Item) is None
        assert await CacheService.read_list_from_cache("by_region:x", Item) is not None
    asyncio.run(run())


def test_tenants_never_share_cache_entries(multi_tenant, empty_cache):
    async def run():
        with tenant_scope(TENANT_A):
            await CacheService.add_to_cache("home:v1:EUR:en", Item(name="a"))
            await CacheService.add_to_cache("by_country:LB", [Item(name="a-list")])
        with tenant_scope(TENANT_B):
            assert await CacheService.read_from_cache("home:v1:EUR:en", Item) is None
            assert await CacheService.read_list_from_cache("by_country:LB", Item) is None
            await CacheService.add_to_cache("home:v1:EUR:en", Item(name="b"))
        with tenant_scope(TENANT_A):
            assert (await CacheService.read_from_cache("home:v1:EUR:en", Item)).name == "a"
            assert [i.name for i in await CacheService.read_list_from_cache("by_country:LB", Item)] == ["a-list"]
        with tenant_scope(TENANT_B):
            assert (await CacheService.read_from_cache("home:v1:EUR:en", Item)).name == "b"
        assert await empty_cache.get("tenant-a:home:v1:EUR:en") is not None
        assert await empty_cache.get("home:v1:EUR:en") is None
    asyncio.run(run())


def test_delete_by_prefix_only_clears_current_tenant(multi_tenant, empty_cache):
    async def run():
        for tenant in (TENANT_A, TENANT_B):
            with tenant_scope(tenant):
                await CacheService.add_to_cache("home:v1", Item(name=tenant.guid))
                await CacheService.add_to_cache("other:v1", Item(name=tenant.guid))
        with tenant_scope(TENANT_B):
            await CacheService.delete_by_prefix("home:")
            assert await CacheService.read_from_cache("home:v1", Item) is None
            assert await CacheService.read_from_cache("other:v1", Item) is not None
        with tenant_scope(TENANT_A):
            assert (await CacheService.read_from_cache("home:v1", Item)).name == "tenant-a"
        with tenant_scope(TENANT_B):
            await CacheService.delete_by_prefix("")  # this tenant's keys only
            assert await CacheService.read_from_cache("other:v1", Item) is None
        with tenant_scope(TENANT_A):
            assert await CacheService.read_from_cache("other:v1", Item) is not None
    asyncio.run(run())


def test_cache_without_tenant_fails_loudly(multi_tenant, empty_cache):
    async def run():
        with pytest.raises(NoTenantError):
            await CacheService.add_to_cache("home:v1", Item(name="x"))
        with pytest.raises(NoTenantError):
            await CacheService.read_from_cache("home:v1", Item)
        with pytest.raises(NoTenantError):
            await CacheService.read_list_from_cache("home:v1", Item)
        with pytest.raises(NoTenantError):
            await CacheService.delete_by_prefix("home")
    asyncio.run(run())


# --- user auth (bearer_token) ------------------------------------------------------------------------------

def _token(secret: str) -> str:
    return jwt.encode({"sub": "u1", "aud": "authenticated", "exp": int(time.time()) + 600}, secret,
                      algorithm="HS256")


def _supabase_user():
    user = SimpleNamespace(id="u1", email="u@example.com", is_anonymous=False, user_metadata={})
    client = MagicMock()
    client.auth.get_user.return_value = SimpleNamespace(user=user)
    return client


def _bearer(token: str):
    from app.dependencies import security
    with patch.object(security, "supabase_client", return_value=_supabase_user()) as factory, \
            patch.object(security, "is_user_banned", return_value=False):
        user = security.bearer_token(HTTPAuthorizationCredentials(scheme="Bearer", credentials=token))
    return user, factory


def test_bearer_token_checks_the_current_tenants_jwt_secret(multi_tenant):
    with tenant_scope(TENANT_A):
        user, _ = _bearer(_token(TENANT_A.secret("SUPABASE_JWT_SECRET")))
        assert user.id == "u1"
        with pytest.raises(HTTPException) as err:
            _bearer(_token(TENANT_B.secret("SUPABASE_JWT_SECRET")))  # B's token is refused by A
        assert err.value.status_code == 401


def test_bearer_token_without_tenant_jwt_secret_skips_local_check(multi_tenant, monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", "shared-backend-env-value")  # never used in multi-tenant mode
    with tenant_scope(TENANT_NO_JWT):
        user, factory = _bearer("opaque-token-checked-by-supabase")
    assert user.id == "u1"
    factory.return_value.auth.get_user.assert_called_once_with(jwt="opaque-token-checked-by-supabase")


def test_bearer_token_env_mode_unchanged(monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", "env-jwt-secret" * 3)
    user, _ = _bearer(_token("env-jwt-secret" * 3))
    assert user.id == "u1"
    with pytest.raises(HTTPException):
        _bearer(_token("another-secret" * 3))
    monkeypatch.delenv("SUPABASE_JWT_SECRET")
    user, _ = _bearer("opaque-token-checked-by-supabase")
    assert user.id == "u1"


# --- admin auth (_verify_signature) ------------------------------------------------------------------------

def test_admin_signature_check_is_per_tenant(multi_tenant):
    from app.dependencies.admin_security import _verify_signature
    with tenant_scope(TENANT_A):
        _verify_signature(_token(TENANT_A.secret("SUPABASE_JWT_SECRET")))
        with pytest.raises(jwt.InvalidSignatureError):
            _verify_signature(_token(TENANT_B.secret("SUPABASE_JWT_SECRET")))
    with tenant_scope(TENANT_NO_JWT):
        _verify_signature("not-even-a-jwt")  # no secret: skipped, Supabase Auth stays the authority


def test_admin_signature_check_env_mode_unchanged(monkeypatch):
    from app.dependencies.admin_security import _verify_signature
    monkeypatch.setenv("SUPABASE_JWT_SECRET", "env-jwt-secret" * 3)
    _verify_signature(_token("env-jwt-secret" * 3))
    with pytest.raises(jwt.InvalidSignatureError):
        _verify_signature(_token("another-secret" * 3))
    monkeypatch.delenv("SUPABASE_JWT_SECRET")
    _verify_signature("not-even-a-jwt")
