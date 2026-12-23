"""SaaS: a tenant's email template is a plain-HTML setting EMAIL_TEMPLATE_<NAME>; the older base64 secret still works."""

import base64

import pytest

from app.config import config as config_module
from app.services.admin import admin_mailer
from app.tenancy import TenantConfig, set_tenant_provider, tenant_scope
from app.tenancy.registry import TenantRegistry


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


PLAIN = TenantConfig(guid="g-plain", settings={"EMAIL_TEMPLATE_OTP_EMAIL": "<p>PLAIN {{ data.otp }} é</p>",
                                               "EMAIL_TEMPLATE_ADMIN_SIGN_IN_CODE": "<b>{{ data.code }}</b>"})
LEGACY = TenantConfig(guid="g-legacy", secrets={"EMAIL_TEMPLATE_OTP_EMAIL": _b64("LEGACY {{ data.otp }}")})
BOTH = TenantConfig(guid="g-both", settings={"EMAIL_TEMPLATE_OTP_EMAIL": "SETTING {{ data.otp }}"},
                    secrets={"EMAIL_TEMPLATE_OTP_EMAIL": _b64("SECRET {{ data.otp }}")})
BLANK = TenantConfig(guid="g-blank", settings={"EMAIL_TEMPLATE_OTP_EMAIL": "   "},
                     secrets={"EMAIL_TEMPLATE_OTP_EMAIL": _b64("SECRET {{ data.otp }}")})
NONE = TenantConfig(guid="g-none")


class Source:
    def __init__(self, *tenants):
        self.tenants = {t.guid: t for t in tenants}

    def get(self, guid):
        return self.tenants.get(guid)

    def list_live(self):
        return list(self.tenants.values())

    def default_tenant(self):
        return None


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in ("TENANT_PROVIDER", "TENANT_GUID", "EMAIL_TEMPLATES_PATH"):
        monkeypatch.delenv(name, raising=False)
    set_tenant_provider(None)
    yield
    set_tenant_provider(None)


@pytest.fixture
def multi():
    set_tenant_provider(TenantRegistry(Source(PLAIN, LEGACY, BOTH, BLANK, NONE)))


def _otp(tenant):
    with tenant_scope(tenant):
        return config_module.get_email_template("otp_email.htm").render(data={"otp": 7})


def test_plain_html_setting_is_used_as_is(multi):
    assert _otp(PLAIN) == "<p>PLAIN 7 é</p>"


def test_legacy_base64_secret_still_works(multi):
    assert _otp(LEGACY) == "LEGACY 7"


def test_setting_wins_over_secret(multi):
    assert _otp(BOTH) == "SETTING 7"


def test_blank_setting_falls_back_to_secret(multi):
    assert _otp(BLANK) == "SECRET 7"


def test_no_template_uses_bundled_file(multi):
    from jinja2 import Environment, FileSystemLoader
    bundled = Environment(loader=FileSystemLoader("app/email_templates")).get_template("otp_email.htm")
    assert _otp(NONE) == bundled.render(data={"otp": 7})


def test_tenants_do_not_mix(multi):
    assert "PLAIN" in _otp(PLAIN) and "PLAIN" not in _otp(LEGACY) and "PLAIN" not in _otp(NONE)


def test_admin_mailer_uses_plain_setting_and_still_escapes(multi):
    with tenant_scope(PLAIN):
        assert admin_mailer.render("admin_sign_in_code.htm", {"code": "<x>"}) == "<b>&lt;x&gt;</b>"


def test_env_mode_ignores_tenant_templates(monkeypatch, tmp_path):
    (tmp_path / "otp_email.htm").write_text("ENV {{ data.otp }}", encoding="utf-8")
    monkeypatch.setenv("EMAIL_TEMPLATES_PATH", str(tmp_path))
    monkeypatch.setenv("EMAIL_TEMPLATE_OTP_EMAIL", "<p>never used in env mode</p>")
    assert config_module.tenant_email_template_source("otp_email.htm") is None
    assert config_module.get_email_template("otp_email.htm").render(data={"otp": 1}) == "ENV 1"
