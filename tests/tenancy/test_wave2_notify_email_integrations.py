"""SaaS wave 2: SMTP, email templates, eSIM Hub and DCB factories per tenant (app/config/config.py and
app/services/integration/*).

Multi-tenant mode: each tenant's SMTP account, templates (EMAIL_TEMPLATE_<NAME> secrets, base64) and Hub / DCB
values; tenant A's are never used for tenant B. Env mode: exactly the values read before.
No network: smtplib / httpx / get_config are mocked.
"""

import asyncio
import base64
from unittest.mock import MagicMock, patch

import pytest

from app.config import config as config_module
from app.config.helper import MissingSecretError
from app.tenancy import TenantConfig, reset_tenant_resources, set_tenant_provider, tenant_scope


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode()


TENANT_A = TenantConfig(
    guid="tenant-a",
    settings={"SMTP_SERVER": "smtp.a.example", "SMTP_PORT": "2525", "SMTP_USE_TLS": "true",
              "ESIM_HUB_BASE_URL": "https://hub-a", "ESIM_HUB_BASE_URL2": "https://hub2-a",
              "ESIM_HUB_CONSUMPTION_API_URL": "https://cons-a", "DCB_SEND_OTP_URL": "https://sms-a",
              "DCB_SENDER_ID": "SENDER-A", "DCB_DATA_CODING": "8"},
    secrets={"SMTP_USERNAME": "user-a", "SMTP_PASSWORD": "pass-a", "ESIM_HUB_API_KEY": "hub-key-a",
             "ESIM_HUB_TENANT_KEY": "hub-tenant-a", "DCB_USERNAME": "dcb-user-a", "DCB_PASSWORD": "dcb-pass-a",
             "DCB_HUB_API_KEY": "dcb-hub-key-a",
             "EMAIL_TEMPLATE_OTP_EMAIL": _b64("A-OTP {{ data.otp }} \u00e9")})
TENANT_B = TenantConfig(
    guid="tenant-b",
    settings={"ESIM_HUB_BASE_URL": "https://hub-b", "ESIM_HUB_BASE_URL2": "https://hub2-b",
              "ESIM_HUB_CONSUMPTION_API_URL": "https://cons-b"},
    secrets={"SMTP_USERNAME": "user-b", "SMTP_PASSWORD": "pass-b", "ESIM_HUB_API_KEY": "hub-key-b",
             "ESIM_HUB_TENANT_KEY": "hub-tenant-b", "DCB_HUB_API_KEY": "dcb-hub-key-b"})
TENANT_NO_SMTP = TenantConfig(guid="tenant-c",
                              secrets={"EMAIL_TEMPLATE_OTP_EMAIL": "%%% not base64 %%%"})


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
    monkeypatch.delenv("TENANT_PROVIDER", raising=False)
    monkeypatch.delenv("EMAIL_TEMPLATES_PATH", raising=False)
    set_tenant_provider(None)
    reset_tenant_resources()
    yield
    set_tenant_provider(None)
    reset_tenant_resources()


@pytest.fixture
def multi():
    # Wave 3a: the eSIM Hub / DCB factories build each tenant's instance once (tenant_resource): start clean.
    reset_tenant_resources()
    set_tenant_provider(MultiProvider(TENANT_A, TENANT_B, TENANT_NO_SMTP))
    yield
    reset_tenant_resources()


@pytest.fixture
def smtp():
    """Mocked smtplib; records (class, host, port, login) per connection. get_config (sender) is offline."""
    sent = []

    def factory(kind):
        def connect(host, port, timeout=None):
            server = MagicMock()
            server.__enter__.return_value = server
            server.login.side_effect = lambda user, password: sent.append((kind, host, port, user, password))
            return server
        return connect

    with patch("smtplib.SMTP", side_effect=factory("SMTP")), \
            patch("smtplib.SMTP_SSL", side_effect=factory("SMTP_SSL")), \
            patch.object(config_module, "get_config", side_effect=lambda key, default=None: default):
        yield sent


# --- SMTP ---------------------------------------------------------------------------------------------------

def test_env_mode_smtp_is_the_module_values(smtp, monkeypatch):
    assert config_module.smtp_settings() == (config_module.SMTP_SERVER, config_module.SMTP_PORT,
                                             config_module.SMTP_USE_TLS, config_module.USERNAME,
                                             config_module.PASSWORD)
    monkeypatch.setattr(config_module, "SMTP_SERVER", "smtp.env")
    monkeypatch.setattr(config_module, "SMTP_PORT", 587)
    monkeypatch.setattr(config_module, "SMTP_USE_TLS", False)
    monkeypatch.setattr(config_module, "USERNAME", "env-user")
    monkeypatch.setattr(config_module, "PASSWORD", "env-pass")
    config_module.send_email("s", "<b>x</b>", "to@example.com")
    assert smtp == [("SMTP", "smtp.env", 587, "env-user", "env-pass")]


def test_each_tenant_sends_with_its_own_smtp(multi, smtp):
    with tenant_scope(TENANT_A):
        config_module.send_email("s", "<b>x</b>", "to@example.com")
    with tenant_scope(TENANT_B):
        config_module.send_email("s", "<b>x</b>", "to@example.com")
    assert smtp == [("SMTP_SSL", "smtp.a.example", 2525, "user-a", "pass-a"),
                    ("SMTP", "smtp.gmail.com", 587, "user-b", "pass-b")]


def test_tenant_without_smtp_account_never_uses_another(multi, smtp):
    with tenant_scope(TENANT_A):
        assert config_module.smtp_account_configured() is True
    with tenant_scope(TENANT_NO_SMTP):
        assert config_module.smtp_account_configured() is False
        with pytest.raises(ValueError, match="Missing required email configuration"):
            config_module.send_email("s", "x", "to@example.com")
    assert smtp == []


# --- templates ----------------------------------------------------------------------------------------------

def test_template_secret_key_convention():
    key = config_module.email_template_secret_key
    assert key("otp_email.htm") == "EMAIL_TEMPLATE_OTP_EMAIL"
    assert key("send_qr_email_template_en.htm") == "EMAIL_TEMPLATE_SEND_QR_EMAIL_TEMPLATE_EN"
    assert key("admin-sign.in.htm") == "EMAIL_TEMPLATE_ADMIN_SIGN_IN"


def test_env_mode_templates_come_from_the_folder(monkeypatch, tmp_path):
    (tmp_path / "otp_email.htm").write_text("ENV {{ data.otp }}", encoding="utf-8")
    monkeypatch.setenv("EMAIL_TEMPLATES_PATH", str(tmp_path))
    monkeypatch.setenv("EMAIL_TEMPLATE_OTP_EMAIL", _b64("never used in env mode"))
    assert config_module.get_email_template("otp_email.htm").render(data={"otp": 1}) == "ENV 1"
    assert config_module.get_email_template("missing.htm") is None


def test_tenant_template_overrides_bundled_and_falls_back(multi):
    with tenant_scope(TENANT_A):
        assert config_module.get_email_template("otp_email.htm").render(data={"otp": 7}) == "A-OTP 7 \u00e9"
    with tenant_scope(TENANT_B):
        rendered_b = config_module.get_email_template("otp_email.htm").render(data={"otp": 7})
    from jinja2 import Environment, FileSystemLoader
    bundled = Environment(loader=FileSystemLoader("app/email_templates")).get_template("otp_email.htm")
    assert rendered_b == bundled.render(data={"otp": 7})
    assert "A-OTP" not in rendered_b
    with tenant_scope(TENANT_A):
        assert config_module.get_email_template("not_a_template.htm") is None


def test_invalid_template_secret_uses_bundled_file(multi):
    with tenant_scope(TENANT_NO_SMTP):
        assert config_module.tenant_email_template_source("otp_email.htm") is None
        assert config_module.get_email_template("otp_email.htm") is not None


# --- eSIM Hub -----------------------------------------------------------------------------------------------

def test_env_mode_hub_factory_reads_env(monkeypatch):
    monkeypatch.setenv("ESIM_HUB_BASE_URL", "https://hub-env")
    monkeypatch.setenv("ESIM_HUB_API_KEY", "key-env")
    monkeypatch.setenv("ESIM_HUB_TENANT_KEY", "tenant-env")
    hub = config_module.esim_hub_service_instance()
    assert hub._EsimHubService__base_url == "https://hub-env"
    assert hub._EsimHubService__tenant_key == "tenant-env"
    assert hub._EsimHubService__tenant_urls is None
    monkeypatch.setenv("ESIM_HUB_BASE_URL2", "https://hub2-env")
    assert hub._EsimHubService__url("ESIM_HUB_BASE_URL2") == "https://hub2-env"  # read at call time, as before


def test_each_tenant_hub_instance_holds_its_own_values(multi):
    # Wave 3a: the factory returns a stand-in that resolves the current tenant's instance on each use, so the
    # values are checked inside each tenant's scope.
    for tenant, t in ((TENANT_A, "a"), (TENANT_B, "b")):
        with tenant_scope(tenant):
            hub = config_module.esim_hub_service_instance()
            assert hub._EsimHubService__base_url == f"https://hub-{t}"
            assert hub._EsimHubService__api_key == f"hub-key-{t}"
            assert hub._EsimHubService__tenant_key == f"hub-tenant-{t}"
            assert hub._EsimHubService__url("ESIM_HUB_BASE_URL2") == f"https://hub2-{t}"
            assert hub._EsimHubService__url("ESIM_HUB_CONSUMPTION_API_URL") == f"https://cons-{t}"


def test_hub_requests_use_the_tenant_urls_and_headers(multi):
    captured = []

    class Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, headers=None, params=None, json=None):
            captured.append((url, dict(headers)))
            response = MagicMock()
            response.status_code = 200
            response.json.return_value = {"success": True}
            return response

    hub = config_module.esim_hub_service_instance()  # wave 3a: resolves the current tenant's instance on use
    with tenant_scope(TENANT_B), patch("app.services.integration.esim_hub_service.httpx.AsyncClient", Client):
        assert asyncio.run(hub.check_bundle_applicable("bundle-1")) is True
    url, headers = captured[0]
    assert url.startswith("https://hub2-b")
    assert headers["Tenant"] == "hub-tenant-b" and headers["Api-Key"] == "hub-key-b"


def test_hub_tenant_key_is_required_in_multi_tenant_mode(multi):
    tenant = TenantConfig(guid="tenant-d", secrets={"ESIM_HUB_API_KEY": "k"})
    with tenant_scope(tenant):
        hub = config_module.esim_hub_service_instance()  # wave 3a: the tenant's instance is built on first use
        with pytest.raises(MissingSecretError, match="ESIM_HUB_TENANT_KEY"):
            hub.check_bundle_applicable


# --- DCB ----------------------------------------------------------------------------------------------------

def _provider(name):
    return patch.object(config_module, "get_config", side_effect=lambda key, default=None:
                        name if key == "DEFAULT_DCB_PROVIDER" else default)


def test_env_mode_dcb_values(monkeypatch):
    monkeypatch.setenv("DCB_SEND_OTP_URL", "https://sms-env")
    monkeypatch.setenv("DCB_USERNAME", "u-env")
    monkeypatch.delenv("DCB_PASSWORD", raising=False)
    monkeypatch.delenv("DCB_DATA_CODING", raising=False)
    with _provider("MONTY"):
        monty = config_module.dcb_service_instance()
    assert monty.get_send_otp_url() == "https://sms-env"
    assert monty._MontyDCBService__username == "u-env"
    assert monty._MontyDCBService__password == ""
    assert monty._MontyDCBService__data_coding == "0"
    with _provider("NONE"):
        assert config_module.dcb_service_instance().get_send_otp_url() == "https://sms-env"


def test_each_tenant_monty_dcb_values(multi):
    # Wave 3a: one stand-in; each tenant's MontyDCBService is built (and its provider chosen) on first use.
    dcb = config_module.dcb_service_instance()
    with _provider("MONTY"):
        with tenant_scope(TENANT_A):
            a = (dcb.get_send_otp_url(), dcb._MontyDCBService__username, dcb._MontyDCBService__password,
                 dcb._MontyDCBService__sender_id, dcb._MontyDCBService__data_coding)
        with tenant_scope(TENANT_B):
            b = (dcb.get_send_otp_url(), dcb._MontyDCBService__username, dcb._MontyDCBService__password,
                 dcb._MontyDCBService__sender_id, dcb._MontyDCBService__data_coding)
    assert a == ("https://sms-a", "dcb-user-a", "dcb-pass-a", "SENDER-A", "8")
    assert b == ("", "", "", "", "0")


def test_hub_dcb_tenant_header(multi, monkeypatch):
    from app.services.integration import hub_dcb_service
    monkeypatch.setattr(hub_dcb_service, "get_config", lambda key, default=None: default)
    with tenant_scope(TENANT_A):
        a = hub_dcb_service.HubDcbService()
    with tenant_scope(TENANT_B):
        b = hub_dcb_service.HubDcbService()
    assert a._HubDcbService__tenant_key == "hub-tenant-a" and a.get_api_key() == "dcb-hub-key-a"
    assert b._HubDcbService__tenant_key == "hub-tenant-b" and b.get_api_key() == "dcb-hub-key-b"


def test_env_mode_hub_dcb_tenant_header_read_at_call_time(monkeypatch):
    from app.services.integration import hub_dcb_service
    monkeypatch.setattr(hub_dcb_service, "get_config", lambda key, default=None: default)
    monkeypatch.setenv("DCB_HUB_API_KEY", "k")
    monkeypatch.setenv("ESIM_HUB_TENANT_KEY", "first")
    service = hub_dcb_service.HubDcbService()
    monkeypatch.setenv("ESIM_HUB_TENANT_KEY", "second")
    assert service._HubDcbService__tenant_key == "second"
