"""Admin portal emails, sent through the API's own SMTP (``SMTP_*``), never through Supabase's sender.

Used by the sign-in code (``DeviceVerificationService``), the password reset link (``AdminAccountService``) and
the device notifications (``TrustedDeviceService``). The admin emails are in English only.

- ``smtp_configured``: the SMTP account is set (``SMTP_USERNAME`` and ``SMTP_PASSWORD``). Without it the
  sign-in code and the reset link are unavailable (503); the device notifications are skipped.
- the logo header comes from the app settings ``BASE_URL`` / ``ESIM_NAME``, like the customer emails.
"""
import os
from typing import Any, Dict, Optional

#: ``app/email_templates`` of this checkout, used when ``EMAIL_TEMPLATES_PATH`` is not set (or empty)
TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                             "email_templates")


def smtp_configured() -> bool:
    """The API mailer is used only when the SMTP account is set (config.py has placeholder defaults).
    Single-tenant mode: SMTP_USERNAME and SMTP_PASSWORD in the environment (as before); multi-tenant mode: the
    current tenant's SMTP secrets (config.smtp_account_configured)."""
    from app.config.config import smtp_account_configured
    return smtp_account_configured()


def brand() -> Dict[str, str]:
    """The logo header of the emails, like the customer emails: ``{base_url}/logo/logo.png`` and the eSIM name, from
    the app settings (``BASE_URL``, ``ESIM_NAME``), else the environment."""
    def setting(key: str, default: str) -> str:
        try:
            from app.config.helper import get_config
            value = get_config(key, None)
        except Exception:
            value = None
        from app.config.helper import get_env_or_tenant_setting
        return str(value or get_env_or_tenant_setting(key) or default)
    return {"base_url": setting("BASE_URL", "").rstrip("/"),
            "esim_name": setting("ESIM_NAME", "Monty eSIM")}


def render(template_name: str, data: Dict[str, Any]) -> Optional[str]:
    """Like ``config.get_email_template`` (same folder setting) but an empty setting falls back to the
    templates of this checkout. Jinja auto-escaping is on: every value is HTML-escaped when rendered.
    Multi-tenant mode: the current tenant's own copy of the template (EMAIL_TEMPLATE_<NAME> setting as plain HTML, or the older base64 secret; see
    config.tenant_email_template_source) comes first; single-tenant mode: that loader finds nothing (None) and
    the file is used, as before."""
    from jinja2 import ChoiceLoader, Environment, FileSystemLoader, FunctionLoader, select_autoescape
    from app.config.config import tenant_email_template_source
    folder = (os.getenv("EMAIL_TEMPLATES_PATH") or "").strip() or TEMPLATES_DIR
    loader = ChoiceLoader([FunctionLoader(tenant_email_template_source), FileSystemLoader(folder)])
    environment = Environment(loader=loader,
                              autoescape=select_autoescape(enabled_extensions=("htm", "html"), default=True))
    return environment.get_template(template_name).render(data=data)


def deliver(subject: str, html_content: str, recipient: str) -> None:
    """One email through the API's SMTP (``app.config.config.send_email``). Raises when it cannot be sent."""
    from app.config.config import send_email
    send_email(subject=subject, html_content=html_content, recipients=recipient)


def send_now(template: str, subject: str, recipient: str, data: Dict[str, Any]) -> None:
    """Renders the template (values HTML-escaped by the renderer, logo header added) and sends it now. Raises
    when it cannot be rendered or sent: the caller answers with an error."""
    content = render(template, {**brand(), **data})
    if not content:
        raise RuntimeError(f"email template '{template}' could not be rendered")
    deliver(subject, content, recipient)
