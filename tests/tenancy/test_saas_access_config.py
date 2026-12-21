"""SaaS step: per-tenant Supabase access, secrets and settings (app.config.config / app.config.helper / dto_mapper).

Multi-tenant mode: each tenant gets its own project, keys and settings; no tenant set -> NoTenantError.
Env mode (TENANT_PROVIDER=env, the default): exactly the values the code read before.
No network: create_client / httpx / the repos are mocked.
"""

import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

import pytest

from app.config import config as config_module
from app.config import helper
from app.config.helper import MissingSecretError
from app.tenancy import (NoTenantError, TenantConfig, reset_tenant_resources, set_tenant_provider,
                         tenant_scope)

TENANT_A = TenantConfig(guid="tenant-a",
                        settings={"SUPABASE_URL": "https://a.supabase.co", "TENANT_ONLY_SETTING": "a-value"},
                        secrets={"SUPABASE_KEY": "service-key-a", "SUPABASE_ANON_KEY": "anon-a",
                                 "ESIM_HUB_API_KEY": "hub-a"})
TENANT_B = TenantConfig(guid="tenant-b",
                        settings={"SUPABASE_URL": "https://b.supabase.co"},
                        secrets={"SUPABASE_KEY": "service-key-b", "ESIM_HUB_API_KEY": "hub-b"})
DEVICE_KEY = "3f2b8c1e-5d4a-4b6f-9a7e-0c1d2e3f4a5b"
TENANT_NO_URL = TenantConfig(guid="tenant-no-url", secrets={"SUPABASE_KEY": "service-key-c"})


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
        return [t for t in self.tenants.values() if t.is_live]

    def default_tenant(self):
        return None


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
    set_tenant_provider(TwoTenantProvider(TENANT_A, TENANT_B, TENANT_NO_URL))


@pytest.fixture
def fake_create_client():
    with patch.object(config_module, "create_client", side_effect=lambda url, key, options=None: MagicMock(
            url=url, key=key, options=options)) as create:
        yield create


# --- supabase_client ---------------------------------------------------------------------------------------

def test_env_mode_supabase_client_unchanged(fake_create_client):
    first = config_module.supabase_client()
    second = config_module.supabase_client()
    assert first is not second  # a new client per call, as before
    assert (first.url, first.key) == (config_module.SUPABASE_URL, config_module.SUPABASE_KEY)
    assert first.options.auto_refresh_token is False
    # shared_supabase_client is the same thing in env mode: nothing cached
    assert config_module.shared_supabase_client() is not config_module.shared_supabase_client()


def test_multi_tenant_supabase_client_uses_current_tenant(multi_tenant, fake_create_client):
    with tenant_scope(TENANT_A):
        a = config_module.supabase_client()
    with tenant_scope(TENANT_B):
        b = config_module.supabase_client()
    assert (a.url, a.key) == ("https://a.supabase.co", "service-key-a")
    assert (b.url, b.key) == ("https://b.supabase.co", "service-key-b")
    assert a.options.auto_refresh_token is False


def test_multi_tenant_supabase_client_is_fresh_per_call(multi_tenant, fake_create_client):
    # callers open user sessions on it (sign-in, verify_otp, refresh_session): it must never be shared
    with tenant_scope(TENANT_A):
        assert config_module.supabase_client() is not config_module.supabase_client()


def test_multi_tenant_explicit_url_and_key_still_work(multi_tenant, fake_create_client):
    client = config_module.supabase_client("https://explicit.supabase.co", "explicit-key")
    assert (client.url, client.key) == ("https://explicit.supabase.co", "explicit-key")


def test_multi_tenant_without_tenant_fails_loudly(multi_tenant, fake_create_client):
    with pytest.raises(NoTenantError):
        config_module.supabase_client()
    with pytest.raises(NoTenantError):
        config_module.shared_supabase_client()
    fake_create_client.assert_not_called()


def test_multi_tenant_missing_url_names_the_key_only(multi_tenant, fake_create_client):
    with tenant_scope(TENANT_NO_URL), pytest.raises(MissingSecretError) as err:
        config_module.supabase_client()
    assert "SUPABASE_URL" in str(err.value)
    assert "service-key-c" not in str(err.value)


def test_shared_client_is_cached_per_tenant(multi_tenant, fake_create_client):
    with tenant_scope(TENANT_A):
        a1 = config_module.shared_supabase_client()
        a2 = config_module.shared_supabase_client()
    with tenant_scope(TENANT_B):
        b = config_module.shared_supabase_client()
    assert a1 is a2
    assert a1 is not b
    assert (a1.url, b.url) == ("https://a.supabase.co", "https://b.supabase.co")
    assert fake_create_client.call_count == 2


# --- banned_until / env validation -------------------------------------------------------------------------

def _fake_httpx_get():
    response = MagicMock()
    response.json.return_value = {"banned_until": None}
    return patch.object(config_module.httpx, "get", return_value=response)


def test_banned_until_env_mode_unchanged():
    with _fake_httpx_get() as get:
        config_module.get_auth_user_banned_until("u1")
    url = get.call_args.args[0]
    headers = get.call_args.kwargs["headers"]
    assert url == f"{config_module.SUPABASE_URL}/auth/v1/admin/users/u1"
    assert headers["apikey"] == config_module.SUPABASE_KEY


def test_banned_until_uses_current_tenant(multi_tenant):
    for tenant, url, key in ((TENANT_A, "https://a.supabase.co", "service-key-a"),
                             (TENANT_B, "https://b.supabase.co", "service-key-b")):
        with tenant_scope(tenant), _fake_httpx_get() as get:
            config_module.get_auth_user_banned_until("u1")
        assert get.call_args.args[0] == f"{url}/auth/v1/admin/users/u1"
        assert get.call_args.kwargs["headers"] == {"apikey": key, "Authorization": f"Bearer {key}"}


def test_validate_required_env_vars_env_mode_still_raises(monkeypatch):
    monkeypatch.setattr(config_module, "OTP_HMAC_SECRET", None)
    with pytest.raises(EnvironmentError) as err:
        config_module.validate_required_env_vars()
    assert "OTP_HMAC_SECRET" in str(err.value)


def test_validate_required_env_vars_skipped_in_multi_tenant_mode(multi_tenant, monkeypatch):
    for name in ("SUPABASE_URL", "SUPABASE_KEY", "STRIPE_PUBLIC_KEY", "STRIPE_WEBHOOK_SECRET",
                 "STRIPE_SECRET_KEY", "OTP_HMAC_SECRET"):
        monkeypatch.setattr(config_module, name, None)
    config_module.validate_required_env_vars()  # no per-client env on the shared backend: no error


# --- get_secret --------------------------------------------------------------------------------------------

def test_get_secret_env_mode_unchanged(monkeypatch):
    monkeypatch.setenv("SAAS_TEST_SECRET", "from-env")
    assert helper.get_secret("SAAS_TEST_SECRET") == "from-env"
    monkeypatch.delenv("SAAS_TEST_SECRET")
    with pytest.raises(MissingSecretError):
        helper.get_secret("SAAS_TEST_SECRET")


def test_get_secret_is_per_tenant_and_ignores_env(multi_tenant, monkeypatch):
    monkeypatch.setenv("ESIM_HUB_API_KEY", "shared-backend-env-value")
    with tenant_scope(TENANT_A):
        assert helper.get_secret("ESIM_HUB_API_KEY") == "hub-a"
    with tenant_scope(TENANT_B):
        assert helper.get_secret("ESIM_HUB_API_KEY") == "hub-b"
        with pytest.raises(MissingSecretError) as err:
            helper.get_secret("SUPABASE_ANON_KEY")  # only A has it
    assert "SUPABASE_ANON_KEY" in str(err.value)
    assert "anon-a" not in str(err.value) and "service-key" not in str(err.value)
    with pytest.raises(NoTenantError):
        helper.get_secret("ESIM_HUB_API_KEY")


def test_env_or_tenant_helpers(multi_tenant, monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", "shared-backend-env-value")
    with tenant_scope(TENANT_A):
        assert helper.get_env_or_tenant_setting("SUPABASE_URL") == "https://a.supabase.co"
        assert helper.get_env_or_tenant_optional_secret("SUPABASE_ANON_KEY") == "anon-a"
        assert helper.get_env_or_tenant_optional_secret("SUPABASE_JWT_SECRET") is None


def test_env_or_tenant_helpers_env_mode(monkeypatch):
    monkeypatch.setenv("SAAS_TEST_VALUE", "")
    assert helper.get_env_or_tenant_setting("SAAS_TEST_VALUE", "d") == ""  # os.getenv semantics, as before
    assert helper.get_env_or_tenant_optional_secret("SAAS_TEST_VALUE") == ""
    monkeypatch.delenv("SAAS_TEST_VALUE")
    assert helper.get_env_or_tenant_setting("SAAS_TEST_VALUE", "d") == "d"
    assert helper.get_env_or_tenant_optional_secret("SAAS_TEST_VALUE") is None


# --- get_setting -------------------------------------------------------------------------------------------

@pytest.fixture
def empty_app_config():
    repo = MagicMock()
    repo.get_first_by.return_value = None
    with patch("app.repo.config_repo.ConfigRepo", return_value=repo):
        yield repo


def test_get_setting_env_mode_copies_env_into_app_config(empty_app_config, monkeypatch):
    monkeypatch.setenv("TENANT_ONLY_SETTING", "env-value")
    assert helper.get_setting("TENANT_ONLY_SETTING") == "env-value"
    empty_app_config.insert_if_absent.assert_called_once_with(key="TENANT_ONLY_SETTING", value="env-value")


def test_get_setting_multi_tenant_never_copies_backend_env(multi_tenant, empty_app_config, monkeypatch):
    monkeypatch.setenv("TENANT_ONLY_SETTING", "shared-backend-env-value")
    with tenant_scope(TENANT_A):
        assert helper.get_setting("TENANT_ONLY_SETTING") == "a-value"
    empty_app_config.insert_if_absent.assert_called_once_with(key="TENANT_ONLY_SETTING", value="a-value")
    empty_app_config.insert_if_absent.reset_mock()
    with tenant_scope(TENANT_B):
        assert helper.get_setting("TENANT_ONLY_SETTING", "default") == "default"
        assert helper.get_setting("TENANT_ONLY_SETTING") is None
    inserted = [c.kwargs["value"] for c in empty_app_config.insert_if_absent.call_args_list]
    assert inserted == ["default"]


def test_get_setting_row_in_app_config_wins(multi_tenant):
    repo = MagicMock()
    repo.get_first_by.return_value = MagicMock(value="from-tenant-db")
    with patch("app.repo.config_repo.ConfigRepo", return_value=repo), tenant_scope(TENANT_A):
        assert helper.get_setting("TENANT_ONLY_SETTING") == "from-tenant-db"
    repo.insert_if_absent.assert_not_called()


# --- image URLs, /configurations, admin device hash ---------------------------------------------------------

def test_dto_mapper_image_urls_per_tenant(multi_tenant):
    from app.schemas.dto_mapper import DtoMapper
    with tenant_scope(TENANT_A):
        a = DtoMapper.to_country_dto({"recordGuid": "1", "isoCode3": "LBN"})
    with tenant_scope(TENANT_B):
        b = DtoMapper.to_country_dto({"recordGuid": "1", "isoCode3": "LBN"})
    assert a.icon == "https://a.supabase.co/storage/v1/object/public/media/country/lbn.png"
    assert b.icon == "https://b.supabase.co/storage/v1/object/public/media/country/lbn.png"


def test_dto_mapper_env_mode_uses_module_value(monkeypatch):
    from app.schemas import dto_mapper
    monkeypatch.setattr(dto_mapper, "SUPABASE_URL", "https://env.supabase.co")
    icon = dto_mapper.DtoMapper.to_country_dto({"recordGuid": "1", "isoCode3": "LBN"}).icon
    assert icon == "https://env.supabase.co/storage/v1/object/public/media/country/lbn.png"


def _configurations(tenant=None):
    import asyncio
    from app.services import app_service
    repo = MagicMock()
    repo.list.return_value = []
    repo.get_first_by.return_value = None
    with patch.object(app_service, "esim_hub_service_instance"), \
            patch.object(app_service, "ContactUsRepo"), patch.object(app_service, "DeviceRepo"), \
            patch.object(app_service, "BannerRepo"), patch.object(app_service, "ConfigRepo", return_value=repo):
        if tenant is None:
            response = asyncio.run(app_service.AppService().configurations())
        else:
            with tenant_scope(tenant):
                response = asyncio.run(app_service.AppService().configurations())
    return {c.key: c.value for c in response.data}


def test_configurations_return_tenant_supabase_values(multi_tenant, monkeypatch):
    monkeypatch.setenv("SUPABASE_ANON_KEY", "shared-backend-env-value")
    a = _configurations(TENANT_A)
    b = _configurations(TENANT_B)
    assert (a["SUPABASE_BASE_URL"], a["SUPABASE_BASE_ANON_KEY"]) == ("https://a.supabase.co", "anon-a")
    assert (b["SUPABASE_BASE_URL"], b["SUPABASE_BASE_ANON_KEY"]) == ("https://b.supabase.co", "")


def test_configurations_env_mode_unchanged(monkeypatch):
    monkeypatch.setenv("SUPABASE_ANON_KEY", "env-anon")
    values = _configurations()
    assert values["SUPABASE_BASE_URL"] == config_module.os.getenv("SUPABASE_URL")
    assert values["SUPABASE_BASE_ANON_KEY"] == "env-anon"


def _device():
    from app.schemas.admin.trusted_devices import AdminDeviceInfo
    return AdminDeviceInfo.model_validate({"device_key": DEVICE_KEY, "browser": "Chrome", "os": "Windows"})


def _expected_hash(service_key: str) -> str:
    secret = hashlib.sha256(b"admin-device-hash:" + service_key.encode("utf-8")).digest()
    message = json.dumps([DEVICE_KEY, "chrome", "windows"], separators=(",", ":")).encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def test_admin_device_hash_env_mode_unchanged(monkeypatch):
    from app.services.admin.device_hash import device_hash
    monkeypatch.delenv("ADMIN_DEVICE_HASH_SECRET", raising=False)
    monkeypatch.setenv("SUPABASE_KEY", "env-service-key")
    assert device_hash(_device()) == _expected_hash("env-service-key")


def test_admin_device_hash_uses_tenant_key(multi_tenant, monkeypatch):
    from app.services.admin.device_hash import device_hash
    monkeypatch.setenv("SUPABASE_KEY", "shared-backend-env-value")
    with tenant_scope(TENANT_A):
        a = device_hash(_device())
    with tenant_scope(TENANT_B):
        b = device_hash(_device())
    assert a == _expected_hash("service-key-a")
    assert b == _expected_hash("service-key-b")
