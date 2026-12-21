"""SaaS wave 3b: per-client values that were read straight from the environment.

Multi-tenant mode: DEFAULT_CURRENCY, SYSTEM_CURRENCY, MERCHANT_*, WHATSAPP_NUMBER, PHONE_REGEX, STRIPE_PUBLIC_KEY,
ADMIN_MEDIA_BUCKET, the MCP switches, ... are the current tenant's settings, read when used; defaults that used to
be read at import (FastAPI Header defaults, function default arguments, the currency_context default) resolve
per request. The LinkAja browser return and the admin mailer run per tenant.
Env mode (TENANT_PROVIDER=env): every value is the one the code read before.
No network: services' collaborators are fakes.
"""

import asyncio
import base64
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.config import helper
from app.config.helper import EnvDefault, import_time_env, tenant_setting_if_missing
from app.tenancy import TenantConfig, TenantStatus, reset_tenant_resources, set_tenant_provider, tenant_scope


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode()


TENANT_A = TenantConfig(
    guid="tenant-a",
    settings={"DEFAULT_CURRENCY": "EUR", "SYSTEM_CURRENCY": "USD", "MERCHANT_DISPLAY_NAME": "Shop A",
              "MERCHANT_ADDRESS": "Street A", "MERCHANT_PHONE": "+111", "MERCHANT_EMAIL": "a@example.com",
              "MERCHANT_WEBSITE": "https://a.example", "MERCHANT_ID": "merchant.a", "WHATSAPP_NUMBER": "111",
              "PHONE_REGEX": r"^\+1\d{3}$", "STRIPE_PUBLIC_KEY": "pk_a", "ADMIN_MEDIA_BUCKET": "media-a",
              "MCP_PURCHASE_ENABLED": "true", "DISPLAY_PRICE": "rounded", "SUPABASE_URL": "https://a.supabase",
              "BASE_URL": "https://shop-a.example", "ESIM_NAME": "eSIM A"},
    secrets={"SMTP_USERNAME": "user-a", "SMTP_PASSWORD": "pass-a",
             "EMAIL_TEMPLATE_ADMIN_TEST": _b64("A says {{ data.name }}")})
TENANT_B = TenantConfig(
    guid="tenant-b",
    settings={"DEFAULT_CURRENCY": "IDR", "SYSTEM_CURRENCY": "IDR", "MERCHANT_DISPLAY_NAME": "Shop B",
              "WHATSAPP_NUMBER": "222", "PHONE_REGEX": r"^\+62\d{3}$", "STRIPE_PUBLIC_KEY": "pk_b",
              "SUPABASE_URL": "https://b.supabase"})
TENANT_DRAFT = TenantConfig(guid="tenant-draft", status=TenantStatus.DRAFT)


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
        return [t for t in self.tenants.values() if t.is_live]

    def default_tenant(self):
        return None


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("TENANT_PROVIDER", raising=False)
    set_tenant_provider(None)
    reset_tenant_resources()
    yield
    set_tenant_provider(None)
    reset_tenant_resources()


@pytest.fixture
def multi():
    set_tenant_provider(MultiProvider(TENANT_A, TENANT_B, TENANT_DRAFT))
    yield


# --- helpers ------------------------------------------------------------------------------------------------

def test_env_mode_helpers_return_exactly_the_environment(monkeypatch):
    monkeypatch.setenv("DEFAULT_CURRENCY", "GBP")
    assert import_time_env("DEFAULT_CURRENCY") == "GBP"
    monkeypatch.delenv("SYSTEM_CURRENCY", raising=False)
    assert import_time_env("SYSTEM_CURRENCY", "USD") == "USD"
    # a value the client sent, or none at all, is passed through unchanged
    assert tenant_setting_if_missing("CHF", "DEFAULT_CURRENCY") == "CHF"
    assert tenant_setting_if_missing(None, "DEFAULT_CURRENCY") is None


def test_env_default_keeps_the_import_time_value_in_env_mode(monkeypatch):
    monkeypatch.setenv("DEFAULT_CURRENCY", "GBP")
    marker = EnvDefault("DEFAULT_CURRENCY")
    monkeypatch.setenv("DEFAULT_CURRENCY", "CHF")  # changed after import: the old signature kept "GBP"
    assert marker.resolve(marker) == "GBP"
    assert marker.resolve("JPY") == "JPY"
    assert marker.resolve(None) is None  # an explicit None stays None, as before
    monkeypatch.delenv("DEFAULT_CURRENCY")
    assert EnvDefault("DEFAULT_CURRENCY", "EUR").resolve(None) is None
    unset = EnvDefault("DEFAULT_CURRENCY", "EUR")
    assert unset.resolve(unset) == "EUR"


def test_multi_tenant_helpers_resolve_per_tenant(multi, monkeypatch):
    monkeypatch.setenv("DEFAULT_CURRENCY", "GBP")  # the shared backend's env is never used
    assert import_time_env("DEFAULT_CURRENCY") is None
    marker = EnvDefault("DEFAULT_CURRENCY", "USD")
    with tenant_scope(TENANT_A):
        assert tenant_setting_if_missing(None, "DEFAULT_CURRENCY") == "EUR"
        assert tenant_setting_if_missing("CHF", "DEFAULT_CURRENCY") == "CHF"
        assert marker.resolve(marker) == "EUR"
    with tenant_scope(TENANT_B):
        assert tenant_setting_if_missing(None, "DEFAULT_CURRENCY") == "IDR"
        assert marker.resolve(marker) == "IDR"
    with tenant_scope(TENANT_DRAFT):
        assert marker.resolve(marker) == "USD"  # the tenant has no value: the old default


def test_context_currency(multi, monkeypatch):
    from app.config.context import context_currency, currency_context
    with tenant_scope(TENANT_A):
        assert context_currency() == "EUR"
        token = currency_context.set("CHF")
        try:
            assert context_currency() == "CHF"  # a value set in the context wins
        finally:
            currency_context.reset(token)
    with tenant_scope(TENANT_B):
        assert context_currency() == "IDR"
    with tenant_scope(TENANT_DRAFT):
        assert context_currency() == "USD"


def test_env_mode_context_currency_is_the_context_var():
    from app.config.context import context_currency, currency_context
    assert context_currency() == currency_context.get()


# --- real code paths ----------------------------------------------------------------------------------------

def _order(currency="USD"):
    from app.models.user import UserOrderModel
    from tests.mocks import get_bundle_mock
    return UserOrderModel(id="order-1", user_id="user-1", amount=1000, currency=currency, payment_status="success",
                          created_at="2026-01-01T00:00:00+00:00", bundle_data=get_bundle_mock().model_dump_json())


def test_order_history_receipt_merchant_values_per_tenant(multi):
    from app.schemas.dto_mapper import DtoMapper
    with tenant_scope(TENANT_A):
        a = DtoMapper.to_user_order_history(_order(), currency="USD")
    with tenant_scope(TENANT_B):
        b = DtoMapper.to_user_order_history(_order(), currency="USD")
    assert (a.company_name, a.company_address, a.company_phone, a.company_email, a.company_website) == (
        "Shop A", "Street A", "+111", "a@example.com", "https://a.example")
    # tenant B gives only its name: the old defaults, never tenant A's values
    assert (b.company_name, b.company_address, b.company_website) == ("Shop B", "Company Address",
                                                                      "https://example.com")


def test_env_mode_order_history_reads_the_environment(monkeypatch):
    from app.schemas.dto_mapper import DtoMapper
    monkeypatch.setenv("MERCHANT_DISPLAY_NAME", "Env Shop")
    monkeypatch.delenv("MERCHANT_ADDRESS", raising=False)
    result = DtoMapper.to_user_order_history(_order(), currency="USD")
    assert result.company_name == "Env Shop" and result.company_address == "Company Address"


def test_bundle_price_display_per_tenant(multi):
    from app.schemas.dto_mapper import DtoMapper
    from tests.mocks import get_bundle_mock
    def bundle():
        value = get_bundle_mock()
        value.original_price = 10.99
        return value

    with tenant_scope(TENANT_A):  # DISPLAY_PRICE=rounded
        a = DtoMapper.bundle_currency_update(bundle(), currency="EUR", rate=1.0)
    with tenant_scope(TENANT_B):
        b = DtoMapper.bundle_currency_update(bundle(), currency="IDR", rate=1.0)
    assert a.price == 11 and b.price == pytest.approx(10.99)


def test_auth_response_default_currency_per_tenant(multi):
    from app.schemas.dto_mapper import DtoMapper
    user = SimpleNamespace(user_metadata={"email": "u@example.com"}, email="u@example.com", id="user-1")
    response = SimpleNamespace(user=user)  # no session: the short response
    with tenant_scope(TENANT_A):
        assert DtoMapper.to_auth_response(response).user_info.currency_code == "EUR"
    with tenant_scope(TENANT_B):
        assert DtoMapper.to_auth_response(response).user_info.currency_code == "IDR"


def test_phone_regex_per_tenant(multi):
    from pydantic import ValidationError
    from app.schemas.auth import LoginRequest
    with tenant_scope(TENANT_A):
        assert LoginRequest(phone="+1234").phone == "+1234"
        with pytest.raises(ValidationError):
            LoginRequest(phone="+62123")
    with tenant_scope(TENANT_B):
        assert LoginRequest(phone="+62123").phone == "+62123"
        with pytest.raises(ValidationError):
            LoginRequest(phone="+1234")


class FakeCurrencyRepo:
    def get_first_by(self, where):
        return None


def test_system_currency_per_tenant():
    from app.services.currency_service import CurrencyService
    set_tenant_provider(MultiProvider(TENANT_A, TENANT_B))
    service = CurrencyService.__new__(CurrencyService)
    service._CurrencyService__currency_repo = FakeCurrencyRepo()
    with tenant_scope(TENANT_A):
        assert service.get_rate_by_currency("USD") == 1.0
    with tenant_scope(TENANT_B):
        assert service.get_rate_by_currency("IDR") == 1.0  # B's system currency


class FakeWalletRepo:
    def get_first_by(self, where):
        from app.models.user import UserWalletModel
        return UserWalletModel(id="w", user_id=where["user_id"], amount=10.0, currency="USD")


class RecordingCurrency:
    def __init__(self):
        self.calls = []

    def convert(self, from_currency, to_currency, amount):
        self.calls.append((from_currency, to_currency))
        return amount


def _wallet_service():
    from app.services.user_wallet_service import UserWalletService
    service = UserWalletService.__new__(UserWalletService)
    service._UserWalletService__user_wallet_repo = FakeWalletRepo()
    service._UserWalletService__currency_service = RecordingCurrency()
    return service


def test_wallet_default_currency_resolves_per_call(multi):
    service = _wallet_service()
    with tenant_scope(TENANT_A):
        asyncio.run(service.get_user_wallet_by_user_id("user-1"))
    with tenant_scope(TENANT_B):
        asyncio.run(service.get_user_wallet_by_user_id("user-1"))
        asyncio.run(service.get_user_wallet_by_user_id("user-1", currency_code="CHF"))
    assert service._UserWalletService__currency_service.calls == [("USD", "EUR"), ("IDR", "IDR"), ("IDR", "CHF")]


def test_env_mode_wallet_default_is_the_import_time_value():
    from app.services import user_wallet_service as module
    service = _wallet_service()
    asyncio.run(service.get_user_wallet_by_user_id("user-1"))
    assert service._UserWalletService__currency_service.calls[0][1] == module._DEFAULT_CURRENCY_ARG.env_value


def test_media_bucket_per_tenant(multi, monkeypatch):
    from app.services.admin.media_storage_service import DEFAULT_BUCKET, MediaStorageService
    monkeypatch.setenv("ADMIN_MEDIA_BUCKET", "env-bucket")
    service = MediaStorageService()  # built once, outside any tenant (admin services are module singletons)
    with tenant_scope(TENANT_A):
        assert service.bucket == "media-a"
    with tenant_scope(TENANT_B):
        assert service.bucket == DEFAULT_BUCKET
    assert MediaStorageService(bucket="given").bucket == "given"


def test_env_mode_media_bucket_read_when_built(monkeypatch):
    from app.services.admin.media_storage_service import MediaStorageService
    monkeypatch.setenv("ADMIN_MEDIA_BUCKET", "env-bucket")
    service = MediaStorageService()
    monkeypatch.setenv("ADMIN_MEDIA_BUCKET", "changed")
    assert service.bucket == "env-bucket"


def test_mcp_switch_per_tenant(multi, monkeypatch):
    from app.config.feature_flags import mcp_purchase_enabled
    monkeypatch.setenv("MCP_PURCHASE_ENABLED", "false")
    with tenant_scope(TENANT_A):
        assert mcp_purchase_enabled() is True
    with tenant_scope(TENANT_B):
        assert mcp_purchase_enabled() is False


def test_mcp_system_currency_per_tenant(multi):
    from app.services.mcp_common import effective_currency
    with tenant_scope(TENANT_A):
        assert effective_currency(None) == "USD"
    with tenant_scope(TENANT_B):
        assert effective_currency(None) == "IDR"


# --- admin mailer -------------------------------------------------------------------------------------------

def test_admin_mailer_smtp_check_per_tenant(multi):
    from app.services.admin import admin_mailer
    with tenant_scope(TENANT_A):
        assert admin_mailer.smtp_configured() is True
    with tenant_scope(TENANT_B):
        assert admin_mailer.smtp_configured() is False


@pytest.mark.parametrize("username,password,expected", [("u", "p", True), ("u", " ", False), (None, "p", False)])
def test_env_mode_admin_mailer_smtp_check_reads_the_environment(monkeypatch, username, password, expected):
    from app.services.admin import admin_mailer
    for key, value in (("SMTP_USERNAME", username), ("SMTP_PASSWORD", password)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    assert admin_mailer.smtp_configured() is expected


def test_admin_mailer_template_per_tenant_and_escaped(multi, tmp_path, monkeypatch):
    from app.services.admin import admin_mailer
    (tmp_path / "admin_test.html").write_text("FILE {{ data.name }}", encoding="utf-8")
    monkeypatch.setenv("EMAIL_TEMPLATES_PATH", str(tmp_path))
    with tenant_scope(TENANT_A):
        assert admin_mailer.render("admin_test.html", {"name": "<b>"}) == "A says &lt;b&gt;"
    with tenant_scope(TENANT_B):
        assert admin_mailer.render("admin_test.html", {"name": "<b>"}) == "FILE &lt;b&gt;"


def test_env_mode_admin_mailer_template_is_the_file(tmp_path, monkeypatch):
    from app.services.admin import admin_mailer
    (tmp_path / "admin_test.html").write_text("FILE {{ data.name }}", encoding="utf-8")
    monkeypatch.setenv("EMAIL_TEMPLATES_PATH", str(tmp_path))
    monkeypatch.setenv("EMAIL_TEMPLATE_ADMIN_TEST", _b64("never used in env mode"))
    assert admin_mailer.render("admin_test.html", {"name": "<b>"}) == "FILE &lt;b&gt;"


def test_admin_mailer_brand_fallback_per_tenant(multi, monkeypatch):
    from app.services.admin import admin_mailer
    monkeypatch.setattr(helper, "get_config", lambda key, default=None: None)  # nothing in app_config
    with tenant_scope(TENANT_A):
        assert admin_mailer.brand() == {"base_url": "https://shop-a.example", "esim_name": "eSIM A"}
    with tenant_scope(TENANT_B):
        assert admin_mailer.brand() == {"base_url": "", "esim_name": "Monty eSIM"}


# --- LinkAja browser return (GET /api/v1/callback/linkaja) --------------------------------------------------

ORDER_ID = "3f2c8f0e-8a8e-4c55-9d42-6f1f0f7c1a11"


def _request(query: str = "") -> Request:
    return Request({"type": "http", "method": "GET", "path": "/api/v1/callback/linkaja",
                    "query_string": query.encode(), "headers": []})


@pytest.fixture
def linkaja_return(monkeypatch):
    """The return route with LinkAja's collaborators replaced: records the tenant each step ran for."""
    from app.api.v1 import callback
    from app.tenancy import current_tenant
    seen = []

    def tenant_guid():
        try:
            return current_tenant().guid
        except Exception:
            return None

    class Service:
        async def settle_on_return(self, order_id):
            seen.append(("settle", tenant_guid()))

        def top_up_return(self, order_id):
            return False, None

    def from_env():
        seen.append(("config", tenant_guid()))
        return SimpleNamespace(frontend_return_url=f"https://{tenant_guid()}.example/return",
                               frontend_top_up_return_url="")

    monkeypatch.setattr(callback, "is_link_aja_enabled", lambda: True)
    monkeypatch.setattr(callback, "get_link_aja_callback_service", lambda: Service())
    monkeypatch.setattr(callback.LinkAjaConfig, "from_env", staticmethod(from_env))
    monkeypatch.setattr(callback, "frontend_return_url", lambda url, order_id: f"{url}?order_id={order_id}")
    return SimpleNamespace(route=callback.link_aja_return, seen=seen)


def test_linkaja_return_runs_for_the_tenant_in_the_query(multi, linkaja_return):
    response = asyncio.run(linkaja_return.route(_request(f"order_id={ORDER_ID}&tenant_guid=tenant-b"), ORDER_ID))
    assert response.status_code == 302
    assert response.headers["location"] == f"https://tenant-b.example/return?order_id={ORDER_ID}"
    assert linkaja_return.seen == [("settle", "tenant-b"), ("config", "tenant-b")]


def test_linkaja_return_prefers_the_tenant_already_in_scope(multi, linkaja_return):
    with tenant_scope(TENANT_A):  # e.g. set by the middleware from a /t/{guid}/ prefix
        response = asyncio.run(linkaja_return.route(_request("tenant_guid=tenant-b"), ORDER_ID))
    assert response.headers["location"].startswith("https://tenant-a.example/")
    assert linkaja_return.seen == [("settle", "tenant-a"), ("config", "tenant-a")]


@pytest.mark.parametrize("query", ["", "tenant_guid=", "tenant_guid=unknown", "tenant_guid=tenant-draft"])
def test_linkaja_return_without_a_known_tenant_is_404(multi, linkaja_return, query):
    response = asyncio.run(linkaja_return.route(_request(query), ORDER_ID))
    assert response.status_code == 404
    assert linkaja_return.seen == []


def test_env_mode_linkaja_return_ignores_the_tenant_parameter(linkaja_return, monkeypatch):
    from app.api.v1 import callback
    monkeypatch.setattr(callback, "resolve_tenant_for_callback",
                        lambda **kwargs: pytest.fail("env mode must not resolve a tenant"))
    response = asyncio.run(linkaja_return.route(_request("tenant_guid=anything"), ORDER_ID))
    assert response.status_code == 302
    assert [step for step, _ in linkaja_return.seen] == ["settle", "config"]
