"""SaaS wave 2: LinkAja per tenant (config, service, notify, provisioning thread, reconciliation, status on read).

Multi-tenant mode: the LinkAja values are the current tenant's (same names; secret-like names from its secrets),
the notify finds its tenant from `tenant_guid` in the urlParams URL (or a unique merchantId) and is verified with
that tenant's key, the reconciliation job loops over the live tenants.
Env mode (TENANT_PROVIDER=env, the default): exactly the values and requests of before.
No network: nothing here calls LinkAja.
"""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from app.services import link_aja_status_on_read as on_read
from app.services.integration.link_aja import (TENANT_GUID_PARAM, LinkAjaConfig, LinkAjaPaymentRequest,
                                               LinkAjaService, is_link_aja_enabled, reset_token_caches,
                                               tenant_guid_from_query, with_tenant_guid)
from app.services.link_aja_callback_service import LinkAjaCallbackService, notify_tenant
from app.services.link_aja_reconciliation_service import MultiTenantLinkAjaReconciliation
from app.tenancy import (TENANT_METADATA_KEY, NoTenantError, TenantConfig, TenantStatus, current_tenant,
                         reset_tenant_resources, set_tenant_provider, tenant_scope)


def _linkaja_tenant(guid, merchant, enabled="true", **settings):
    values = {"LINKAJA_ENABLED": enabled, "LINKAJA_BASE_URL": f"https://{guid}.linkaja.test",
              "LINKAJA_CLIENT_ID": f"client-{guid}", "LINKAJA_MERCHANT_ID": merchant,
              "LINKAJA_PARTNER_ID": "p", "LINKAJA_CHANNEL_ID": "c", "LINKAJA_TERMINAL_ID": "t",
              "LINKAJA_TERMINAL_NAME": "tn", "LINKAJA_USD_TO_IDR_RATE": "16000",
              "LINKAJA_NOTIFY_URL": "https://api.shared.test/api/v1/callback/linkaja",
              "LINKAJA_FRONTEND_RETURN_URL": f"https://{guid}.shop.test/plans?order_id={{order_id}}"}
    values.update(settings)
    return TenantConfig(guid=guid, settings=values,
                        secrets={"LINKAJA_CLIENT_SECRET": f"secret-{guid}", "LINKAJA_PRIVATE_KEY": f"pem-{guid}",
                                 "LINKAJA_NOTIFY_PUBLIC_KEY": f"pub-{guid}"})


TENANT_A = _linkaja_tenant("tenant-a", "merchant-a")
TENANT_B = _linkaja_tenant("tenant-b", "merchant-b")
TENANT_OFF = _linkaja_tenant("tenant-off", "merchant-off", enabled="false")
TENANT_SAME_MERCHANT = _linkaja_tenant("tenant-c", "merchant-b")


class Provider:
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
    reset_token_caches()
    yield
    set_tenant_provider(None)
    reset_tenant_resources()
    reset_token_caches()


@pytest.fixture
def multi_tenant():
    set_tenant_provider(Provider(TENANT_A, TENANT_B, TENANT_OFF))


# --- config ---------------------------------------------------------------------------------------------------

def test_tenant_guid_param_matches_payment_metadata_key():
    assert TENANT_GUID_PARAM == TENANT_METADATA_KEY


def test_env_mode_config_reads_the_environment(monkeypatch):
    monkeypatch.setenv("LINKAJA_ENABLED", "true")
    monkeypatch.setenv("LINKAJA_MERCHANT_ID", " env-merchant ")
    monkeypatch.setenv("LINKAJA_CLIENT_SECRET", "env-secret")
    config = LinkAjaConfig.from_env()
    assert config.enabled is True and config.merchant_id == "env-merchant" and config.client_secret == "env-secret"
    assert is_link_aja_enabled() is True


def test_multi_tenant_config_is_the_tenants(multi_tenant, monkeypatch):
    monkeypatch.setenv("LINKAJA_MERCHANT_ID", "shared-env-merchant")  # never read in multi-tenant mode
    with tenant_scope(TENANT_A):
        config = LinkAjaConfig.from_env()
    assert config.enabled is True
    assert config.merchant_id == "merchant-a"
    assert config.client_secret == "secret-tenant-a"
    assert config.private_key == "pem-tenant-a"
    assert config.notify_public_key == "pub-tenant-a"
    assert config.missing_payment_settings() == []
    with tenant_scope(TENANT_OFF):
        assert LinkAjaConfig.from_env().enabled is False


def test_multi_tenant_secret_names_are_read_from_secrets_only(multi_tenant):
    tenant = TenantConfig(guid="t", settings={"LINKAJA_CLIENT_SECRET": "in-settings"})
    with tenant_scope(tenant):
        assert LinkAjaConfig.from_env().client_secret == ""


def test_multi_tenant_config_outside_any_tenant_is_empty_and_never_raises(multi_tenant):
    config = LinkAjaConfig.from_env()
    assert config.enabled is False and config.merchant_id == "" and config.client_secret == ""


def test_is_enabled_per_tenant_and_any_tenant_outside_scope(multi_tenant):
    with tenant_scope(TENANT_A):
        assert is_link_aja_enabled() is True
    with tenant_scope(TENANT_OFF):
        assert is_link_aja_enabled() is False
    assert is_link_aja_enabled() is True  # app startup: at least one live tenant has it
    set_tenant_provider(Provider(TENANT_OFF))
    assert is_link_aja_enabled() is False


# --- service ------------------------------------------------------------------------------------------------

def test_shared_service_uses_the_current_tenant_config(multi_tenant):
    service = LinkAjaService()  # e.g. held by a singleton built at import, outside any tenant
    with tenant_scope(TENANT_A):
        assert service.config.merchant_id == "merchant-a"
        assert service.is_enabled() is True
        cache_a = service.token_cache
        assert service.config is service.config  # built once per tenant
    with tenant_scope(TENANT_B):
        assert service.config.merchant_id == "merchant-b"
        assert service.client.config.base_url == "https://tenant-b.linkaja.test"
        assert service.token_cache is not cache_a  # keyed by (base_url, client_id)
    with tenant_scope(TENANT_OFF):
        assert service.is_enabled() is False
    with pytest.raises(NoTenantError):
        service.config


def test_explicit_config_is_kept_in_multi_tenant_mode(multi_tenant):
    config = LinkAjaConfig(enabled=True, merchant_id="explicit")
    service = LinkAjaService(config=config)
    with tenant_scope(TENANT_A):
        assert service.config is config


def _payment_request():
    return LinkAjaPaymentRequest(merchant_order_id="5f0c3c3e-1111-4222-8333-944455556666", amount_minor_units=100,
                                 currency="USD", description="Bundle")


def test_env_mode_urlparams_url_unchanged(monkeypatch):
    config = LinkAjaConfig(enabled=True, notify_url="https://api.test/api/v1/callback/linkaja",
                           usd_to_idr_rate="16000", merchant_id="m")
    body = LinkAjaService(config=config)._build_create_payment_body(_payment_request())
    assert body["urlParams"][0]["url"] == ("https://api.test/api/v1/callback/linkaja"
                                           "?order_id=5f0c3c3e-1111-4222-8333-944455556666")


def test_multi_tenant_urlparams_url_carries_the_tenant(multi_tenant):
    with tenant_scope(TENANT_B):
        body = LinkAjaService()._build_create_payment_body(_payment_request())
    url = body["urlParams"][0]["url"]
    query = parse_qs(urlsplit(url).query)
    assert query == {"order_id": ["5f0c3c3e-1111-4222-8333-944455556666"], "tenant_guid": ["tenant-b"]}
    assert body["merchantId"] == "merchant-b"
    assert tenant_guid_from_query(urlsplit(url).query) == "tenant-b"


def test_with_tenant_guid_replaces_an_existing_value():
    assert with_tenant_guid("https://x/cb?tenant_guid=old&a=1", "new") == "https://x/cb?a=1&tenant_guid=new"
    assert with_tenant_guid("", "new") == ""
    assert tenant_guid_from_query("order_id=1") is None


# --- notify ---------------------------------------------------------------------------------------------------

def _body(merchant="merchant-a"):
    return json.dumps({"originalPartnerReferenceNo": "o1", "merchantId": merchant}).encode()


def test_notify_tenant_from_query(multi_tenant):
    assert notify_tenant("order_id=o1&tenant_guid=tenant-b", _body("merchant-a")) is TENANT_B
    assert notify_tenant("order_id=o1&tenant_guid=nobody", _body("merchant-a")) is None


def test_notify_tenant_from_unique_merchant_id(multi_tenant):
    assert notify_tenant("", _body("merchant-a")) is TENANT_A
    assert notify_tenant("", _body("unknown")) is None
    assert notify_tenant("", b"not json") is None
    set_tenant_provider(Provider(TENANT_A, TENANT_B, TENANT_SAME_MERCHANT))
    assert notify_tenant("", _body("merchant-b")) is None  # ambiguous: refused


def test_notify_tenant_by_guid_whatever_its_status(multi_tenant):
    suspended = TenantConfig(guid="tenant-s", status=TenantStatus.SUSPENDED)
    set_tenant_provider(Provider(suspended))
    assert notify_tenant("tenant_guid=tenant-s", b"{}") is suspended  # a paid order is still completed


class FakeNotifyRequest:
    def __init__(self, query, body):
        self._body = body
        self.url = SimpleNamespace(query=query, path="/api/v1/callback/linkaja")
        self.headers = {}

    async def body(self):
        return self._body


def _callback_service():
    return LinkAjaCallbackService(link_aja_service=MagicMock(), user_order_repo=MagicMock(),
                                  bundle_service=MagicMock(), task_executor=MagicMock(),
                                  order_refund_service=MagicMock())


def test_notify_is_handled_inside_the_tenant_scope(multi_tenant):
    service = _callback_service()
    seen = []

    async def handle(request):
        seen.append(current_tenant().guid)
        return "handled"

    service._LinkAjaCallbackService__handle_callback = handle
    result = asyncio.run(service.handle_callback(FakeNotifyRequest("order_id=o1&tenant_guid=tenant-a", b"{}")))
    assert result == "handled" and seen == ["tenant-a"]


def test_notify_without_tenant_is_rejected_unverified(multi_tenant):
    service = _callback_service()
    service._LinkAjaCallbackService__handle_callback = MagicMock()
    response = asyncio.run(service.handle_callback(FakeNotifyRequest("order_id=o1", _body("unknown"))))
    assert response.status_code == 401
    assert json.loads(response.body)["responseCode"] == "4015600"
    service._LinkAjaCallbackService__handle_callback.assert_not_called()


def test_detached_provisioning_thread_keeps_the_tenant(multi_tenant):
    seen = []
    done = threading.Event()

    def task():
        seen.append(current_tenant().guid)
        done.set()

    with tenant_scope(TENANT_B):
        LinkAjaCallbackService._LinkAjaCallbackService__run_detached(task)
    assert done.wait(5)
    assert seen == ["tenant-b"]


def test_refund_service_is_per_tenant_when_not_injected(multi_tenant, monkeypatch):
    from app.services import link_aja_callback_service as module
    monkeypatch.setattr(module, "OrderRefundService", lambda: MagicMock())
    service = LinkAjaCallbackService(link_aja_service=MagicMock(), user_order_repo=MagicMock(),
                                     bundle_service=MagicMock(), task_executor=MagicMock())
    with tenant_scope(TENANT_A):
        first = service._LinkAjaCallbackService__refunds()
        assert service._LinkAjaCallbackService__refunds() is first
    with tenant_scope(TENANT_B):
        assert service._LinkAjaCallbackService__refunds() is not first


# --- reconciliation -------------------------------------------------------------------------------------------

class AlwaysLeader:
    def acquire(self):
        return True


def test_reconciliation_runs_each_enabled_tenant_and_survives_failures(multi_tenant):
    ran = []

    class FakeService:
        async def run_once(self):
            guid = current_tenant().guid
            ran.append(guid)
            if guid == "tenant-a":
                raise RuntimeError("LinkAja down for tenant A")

    MultiTenantLinkAjaReconciliation(leader_lock=AlwaysLeader(), service_for_tenant=FakeService).run()
    assert ran == ["tenant-a", "tenant-b"]  # tenant-off skipped, tenant-a's failure did not stop tenant-b


def test_reconciliation_does_nothing_without_the_host_lock(multi_tenant):
    lock = SimpleNamespace(acquire=lambda: False)
    factory = MagicMock()
    MultiTenantLinkAjaReconciliation(leader_lock=lock, service_for_tenant=factory).run()
    factory.assert_not_called()


# --- status on read ---------------------------------------------------------------------------------------

def test_status_on_read_flag_per_tenant(multi_tenant, monkeypatch):
    monkeypatch.setenv("LINKAJA_STATUS_ON_READ_ENABLED", "true")  # never read in multi-tenant mode
    with tenant_scope(TENANT_A):
        assert on_read.is_status_on_read_enabled() is False
    with tenant_scope(_linkaja_tenant("t-on", "m", LINKAJA_STATUS_ON_READ_ENABLED="yes")):
        assert on_read.is_status_on_read_enabled() is True


def test_env_mode_status_on_read_flag_reads_the_environment(monkeypatch):
    monkeypatch.setenv("LINKAJA_STATUS_ON_READ_ENABLED", "true")
    assert on_read.is_status_on_read_enabled() is True
    monkeypatch.delenv("LINKAJA_STATUS_ON_READ_ENABLED")
    assert on_read.is_status_on_read_enabled() is False


@pytest.fixture
def fake_callback_dependencies(monkeypatch):
    """The per-tenant callback service is built with mocked repos / services (no database)."""
    from app.services import link_aja_callback_service as module
    for name in ("UserOrderRepo", "BundleService", "TaskExecutor"):
        monkeypatch.setattr(module, name, MagicMock)
    return module


def test_status_on_read_callback_service_is_per_tenant(multi_tenant, fake_callback_dependencies):
    checker = on_read.LinkAjaStatusOnRead()
    with tenant_scope(TENANT_A):
        first = checker._LinkAjaStatusOnRead__callbacks()
        assert isinstance(first, LinkAjaCallbackService)
        assert checker._LinkAjaStatusOnRead__callbacks() is first
        assert first._LinkAjaCallbackService__link_aja_service.config.merchant_id == "merchant-a"
    with tenant_scope(TENANT_B):
        assert checker._LinkAjaStatusOnRead__callbacks() is not first


def test_shared_callback_service_is_built_outside_any_tenant_and_dispatches(multi_tenant,
                                                                           fake_callback_dependencies):
    module = fake_callback_dependencies
    shared = LinkAjaCallbackService()  # the routes' singleton: no repo built, no tenant needed
    seen = []

    class PerTenant:
        async def settle_on_return(self, order_id):
            seen.append(("settle", current_tenant().guid, order_id))
            return True

        def top_up_return(self, order_id):
            seen.append(("top_up", current_tenant().guid, order_id))
            return False, None

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(module, "tenant_callback_service", PerTenant)
        with tenant_scope(TENANT_B):
            assert asyncio.run(shared.settle_on_return("o1")) is True
            assert shared.top_up_return("o1") == (False, None)
    assert seen == [("settle", "tenant-b", "o1"), ("top_up", "tenant-b", "o1")]
    # Outside any tenant the return inquiry is skipped (never raises), as the route expects.
    assert asyncio.run(shared.settle_on_return("o1")) is False


def test_shared_callback_service_handles_the_notify_on_the_tenant_instance(multi_tenant, monkeypatch,
                                                                          fake_callback_dependencies):
    seen = []

    async def handle(request):
        seen.append(current_tenant().guid)
        return "handled"

    def per_tenant():
        instance = _callback_service()
        instance._LinkAjaCallbackService__handle_callback = handle
        return instance

    monkeypatch.setattr(fake_callback_dependencies, "tenant_callback_service", per_tenant)
    shared = LinkAjaCallbackService()
    result = asyncio.run(shared.handle_callback(FakeNotifyRequest("order_id=o1&tenant_guid=tenant-b", b"{}")))
    assert result == "handled" and seen == ["tenant-b"]
