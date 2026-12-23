"""SaaS wave 2: LinkAja per tenant (config, service, notify, provisioning thread, reconciliation, status on read).

Multi-tenant mode: the LinkAja values are the current tenant's (same names; secret-like names from its secrets),
the notify runs for the tenant named by its URL (/t/{tenant_guid}/..., set by the middleware; the tenant's
LINKAJA_NOTIFY_URL carries it) and is verified with that tenant's key, the reconciliation job loops over the live
tenants. Nothing is added to the URL and the body's merchantId never selects a tenant.
Env mode (TENANT_PROVIDER=env, the default): exactly the values and requests of before.
No network: nothing here calls LinkAja.
"""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services import link_aja_status_on_read as on_read
from app.services.integration.link_aja import (LinkAjaConfig, LinkAjaPaymentRequest, LinkAjaService,
                                               is_link_aja_enabled, reset_token_caches)
from app.services.link_aja_callback_service import LinkAjaCallbackService
from app.services.link_aja_reconciliation_service import MultiTenantLinkAjaReconciliation
from app.tenancy import (NoTenantError, TenantConfig, TenantStatus, current_tenant,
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


def test_multi_tenant_urlparams_url_is_the_tenants_notify_url(multi_tenant):
    tenant = _linkaja_tenant("tenant-u", "merchant-b",
                             LINKAJA_NOTIFY_URL="https://api.test/t/tenant-u/api/v1/callback/linkaja")
    with tenant_scope(tenant):
        body = LinkAjaService()._build_create_payment_body(_payment_request())
    assert body["urlParams"][0]["url"] == ("https://api.test/t/tenant-u/api/v1/callback/linkaja"
                                           "?order_id=5f0c3c3e-1111-4222-8333-944455556666")  # nothing added
    assert body["merchantId"] == "merchant-b"


def test_multi_tenant_notify_url_without_the_tenant_prefix_is_logged(multi_tenant):
    from loguru import logger
    messages = []
    sink = logger.add(lambda m: messages.append(str(m)), level="ERROR")
    try:
        with tenant_scope(TENANT_B):  # its LINKAJA_NOTIFY_URL has no /t/tenant-b/
            LinkAjaService()._build_create_payment_body(_payment_request())
    finally:
        logger.remove(sink)
    assert any("/t/tenant-b/" in m for m in messages)


# --- notify ---------------------------------------------------------------------------------------------------

def _body(merchant="merchant-a"):
    return json.dumps({"originalPartnerReferenceNo": "o1", "merchantId": merchant}).encode()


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
    with tenant_scope(TENANT_A):  # set by the middleware from /t/tenant-a/...
        result = asyncio.run(service.handle_callback(FakeNotifyRequest("order_id=o1", _body("merchant-b"))))
    assert result == "handled" and seen == ["tenant-a"]  # the body's merchantId does not pick the tenant


def test_notify_without_tenant_is_rejected_unverified(multi_tenant):
    service = _callback_service()
    service._LinkAjaCallbackService__handle_callback = MagicMock()
    response = asyncio.run(service.handle_callback(FakeNotifyRequest("order_id=o1&tenant_guid=tenant-a",
                                                                     _body("merchant-a"))))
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


def test_job_starts_in_multi_tenant_mode_even_when_no_client_has_linkaja_yet(monkeypatch):
    """A client may turn LinkAja on in EM later (or EM may not have answered at startup): the job is started,
    and each run skips the clients with LinkAja off."""
    from unittest.mock import patch
    from app.services import link_aja_reconciliation_service as rec
    set_tenant_provider(Provider(TENANT_OFF))
    monkeypatch.delenv("LINKAJA_RECONCILE_ENABLED", raising=False)
    try:
        with patch.object(rec, "BackgroundScheduler") as scheduler:
            assert rec.start_link_aja_reconciliation() is scheduler.return_value
        scheduler.return_value.start.assert_called_once()
        job = scheduler.return_value.add_job.call_args
        assert isinstance(job.args[0].__self__, MultiTenantLinkAjaReconciliation)

        set_tenant_provider(Provider())                       # EM not answered yet: no client at all
        with patch.object(rec, "BackgroundScheduler") as scheduler:
            assert rec.start_link_aja_reconciliation() is scheduler.return_value

        monkeypatch.setenv("LINKAJA_RECONCILE_ENABLED", "false")   # the whole-backend switch still wins
        with patch.object(rec, "BackgroundScheduler") as scheduler:
            assert rec.start_link_aja_reconciliation() is None
        scheduler.assert_not_called()
    finally:
        set_tenant_provider(None)


def test_env_mode_job_still_needs_linkaja_enabled(monkeypatch):
    from unittest.mock import patch
    from app.services import link_aja_reconciliation_service as rec
    set_tenant_provider(None)
    monkeypatch.delenv("TENANT_PROVIDER", raising=False)
    monkeypatch.setenv("LINKAJA_ENABLED", "false")
    with patch.object(rec, "BackgroundScheduler") as scheduler:
        assert rec.start_link_aja_reconciliation() is None
    scheduler.assert_not_called()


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
    with tenant_scope(TENANT_B):
        result = asyncio.run(shared.handle_callback(FakeNotifyRequest("order_id=o1", b"{}")))
    assert result == "handled" and seen == ["tenant-b"]
