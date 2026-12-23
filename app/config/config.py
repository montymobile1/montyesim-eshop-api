import base64
import binascii
import os
import re
import secrets
from datetime import datetime, timezone
from io import BytesIO

import httpx
import qrcode
from dotenv import load_dotenv
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, FunctionLoader, Template
from loguru import logger
from pydantic import EmailStr
from supabase import create_client, Client
from supabase.lib.client_options import SyncClientOptions

from app.config.helper import MissingSecretError, get_config, get_env_or_tenant_setting, get_secret
from app.services.integration.dcb_service import DCBService
from app.services.integration.esim_hub_service import EsimHubService

ROOT_PATH = os.path.abspath(os.curdir)
env = os.getenv("ENVIRONMENT")
if not env:
    load_dotenv(f"{ROOT_PATH}/.env")
else:
    load_dotenv(f"{ROOT_PATH}/.env.{env}")

SUPABASE_URL: str = os.getenv("SUPABASE_URL")
SUPABASE_KEY: str = os.getenv("SUPABASE_KEY")
STRIPE_WEBHOOK_SECRET: str = os.getenv("STRIPE_WEBHOOK_SECRET")
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY")
STRIPE_PUBLIC_KEY = os.getenv("STRIPE_PUBLIC_KEY")
# Key of the HMAC under which phone sign-in OTPs are stored (user_otp.otp). Never log it.
OTP_HMAC_SECRET: str = os.getenv("OTP_HMAC_SECRET")

SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.gmail.com")
SMTP_PORT = os.getenv("SMTP_PORT", 587)
SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "false").lower() in ("true", "1", "yes")

USERNAME = os.getenv("SMTP_USERNAME", "<EMAIL>")
PASSWORD = os.getenv("SMTP_PASSWORD", "<PASSWORD>")

# Multi-tenant mode: a tenant's own email template is named EMAIL_TEMPLATE_<NAME>, NAME being the template file
# name without its extension, upper case, every character other than A-Z / 0-9 replaced by "_"
# (otp_email.htm -> EMAIL_TEMPLATE_OTP_EMAIL). Templates are not secret: the tenant SETTING of that name holds the
# template as plain HTML (UTF-8 text). For compatibility, a tenant SECRET of that name holding the base64-encoded
# text is still read when no setting is present. A template the tenant does not provide is read from the bundled
# files (EMAIL_TEMPLATES_PATH, default app/email_templates).
EMAIL_TEMPLATE_SECRET_PREFIX = "EMAIL_TEMPLATE_"


def _env_mode() -> bool:
    """True in single-tenant mode (TENANT_PROVIDER=env, the default): every function here then behaves exactly as
    before. Imported lazily to keep app.config free of import cycles with app.tenancy."""
    from app.tenancy import is_env_mode
    return is_env_mode()


if not any([SUPABASE_URL, SUPABASE_KEY, STRIPE_PUBLIC_KEY, STRIPE_WEBHOOK_SECRET, STRIPE_SECRET_KEY]) and _env_mode():
    logger.error(
        "missing environment variables: SUPABASE_URL,SUPABASE_KEY,STRIPE_PUBLIC_KEY,STRIPE_WEBHOOK_SECRET,STRIPE_SECRET_KEY are required to run the project")


def validate_required_env_vars():
    if not _env_mode():
        # Multi-tenant mode: the shared backend has no per-client environment; each tenant's values come from
        # the tenant provider and a missing one fails on use (MissingSecretError naming the key).
        return
    required_vars = {
        "SUPABASE_URL": SUPABASE_URL,
        "SUPABASE_KEY": SUPABASE_KEY,
        "STRIPE_PUBLIC_KEY": STRIPE_PUBLIC_KEY,
        "STRIPE_WEBHOOK_SECRET": STRIPE_WEBHOOK_SECRET,
        "STRIPE_SECRET_KEY": STRIPE_SECRET_KEY,
        "OTP_HMAC_SECRET": OTP_HMAC_SECRET,
    }

    missing_vars = [var for var, value in required_vars.items() if not value]
    if missing_vars:
        error_msg = f"Missing required environment variables: {', '.join(missing_vars)}"
        logger.error(error_msg)
        raise EnvironmentError(error_msg)


validate_required_env_vars()


def _tenant_supabase_values(tenant) -> tuple[str, str]:
    """(SUPABASE_URL setting, SUPABASE_KEY secret) of a tenant. Errors name the key, never a value."""
    url = tenant.setting("SUPABASE_URL")
    if not url:
        raise MissingSecretError(f"SUPABASE_URL is not set for tenant {tenant.guid}")
    return url, tenant.secret("SUPABASE_KEY")


def _new_supabase_client(url: str, key: str) -> Client:
    return create_client(url, key, options=SyncClientOptions(auto_refresh_token=False))


def supabase_client(url: str = None, key: str = None) -> Client:
    """A new Supabase client on every call (as before), so callers may open a user session on it (sign-in,
    verify_otp, refresh_session, sign_up, sign_out) without affecting any other request.

    Without url/key: the environment's project in single-tenant mode, the current tenant's project in
    multi-tenant mode (NoTenantError when no tenant is set: never another tenant's project).
    """
    if url and key:
        return create_client(url, key,
                             options=SyncClientOptions(auto_refresh_token=False))
    if not _env_mode():
        from app.tenancy import current_tenant
        return _new_supabase_client(*_tenant_supabase_values(current_tenant()))
    return create_client(SUPABASE_URL, SUPABASE_KEY,
                         options=SyncClientOptions(auto_refresh_token=False))


def shared_supabase_client() -> Client:
    """The current tenant's Supabase client, built once per tenant and shared by every request (multi-tenant mode).

    Only for session-free calls with the service key (table / rpc / storage / auth.get_user(jwt) /
    auth.admin.*). NEVER open or change a session on it (auth.sign_in_*, verify_otp, refresh_session, sign_up,
    sign_out, set_session) nor call schema() on it: that state would leak to other requests. Use
    supabase_client() for those. Single-tenant mode: exactly supabase_client() (a new client per call).
    """
    if _env_mode():
        return supabase_client()
    from app.tenancy import tenant_resource
    return tenant_resource("supabase", lambda tenant: _new_supabase_client(*_tenant_supabase_values(tenant)))


def esim_hub_tenant_key() -> str | None:
    """The eSIM Hub "Tenant" header: os.getenv in single-tenant mode (as before), the current tenant's
    ESIM_HUB_TENANT_KEY secret in multi-tenant mode (MissingSecretError naming the key when it is not set)."""
    if _env_mode():
        return os.getenv("ESIM_HUB_TENANT_KEY")
    return get_secret("ESIM_HUB_TENANT_KEY")


def esim_hub_service_instance():
    if _env_mode():
        return EsimHubService(
            base_url=os.getenv("ESIM_HUB_BASE_URL"),
            api_key=get_secret("ESIM_HUB_API_KEY"),
            tenant_key=os.getenv("ESIM_HUB_TENANT_KEY"))
    # Multi-tenant mode: a stand-in that runs every call on the CURRENT tenant's instance (built once per tenant
    # by _tenant_esim_hub_service), so services built at import (outside any tenant) work for every tenant.
    from app.tenancy.proxy import tenant_bound
    return tenant_bound("esim_hub_service", _tenant_esim_hub_service)


def _tenant_esim_hub_service(tenant=None) -> EsimHubService:
    """Multi-tenant mode: the current tenant's eSIM Hub service; every value is the tenant's, read once here."""
    return EsimHubService(
        base_url=get_env_or_tenant_setting("ESIM_HUB_BASE_URL"),
        api_key=get_secret("ESIM_HUB_API_KEY"),
        tenant_key=esim_hub_tenant_key(),
        tenant_urls={key: get_env_or_tenant_setting(key)
                     for key in ("ESIM_HUB_BASE_URL2", "ESIM_HUB_CONSUMPTION_API_URL")})


def dcb_service_instance() -> DCBService:
    if not _env_mode():
        # Multi-tenant mode: a stand-in for the CURRENT tenant's DCB service. The provider class is chosen from
        # the tenant's own DEFAULT_DCB_PROVIDER (app_config) when the tenant first uses DCB, not at import.
        from app.tenancy.proxy import tenant_bound
        return tenant_bound("dcb_service", lambda tenant: _build_dcb_service())
    return _build_dcb_service()


def _build_dcb_service() -> DCBService:
    provider = get_config("DEFAULT_DCB_PROVIDER", "NONE").upper()
    if provider == "MONTY":
        from app.services.integration.monty_dcb import MontyDCBService
        return MontyDCBService(base_url=get_env_or_tenant_setting("DCB_SEND_OTP_URL", ""))
    elif provider == "DCB_HUB":
        from app.services.integration.hub_dcb_service import HubDcbService
        return HubDcbService()
    return DCBService(send_otp_url=get_env_or_tenant_setting("DCB_SEND_OTP_URL", ""), verify_otp_url="", api_key="",
                      charge_url="")


def link_aja_service_instance() -> "LinkAjaService":
    # Imported lazily and constructed from the environment at call time, so a
    # deployment with no LinkAja configuration is completely unaffected.
    from app.services.integration.link_aja import LinkAjaService
    return LinkAjaService()


def get_auth_user_banned_until(user_id: str) -> str | None:
    # The gotrue client's pydantic User model drops the banned_until field,
    # so it has to be read from the raw admin API response.
    if _env_mode():
        url, key = SUPABASE_URL, SUPABASE_KEY
    else:
        from app.tenancy import current_tenant
        url, key = _tenant_supabase_values(current_tenant())
    response = httpx.get(
        f"{url}/auth/v1/admin/users/{user_id}",
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
        timeout=10,
    )
    response.raise_for_status()
    return response.json().get("banned_until")


def is_user_banned(user_id: str) -> bool:
    from app.config.utils import parse_iso_datetime
    try:
        banned_until = get_auth_user_banned_until(user_id)
    except Exception as e:
        logger.error(f"error checking banned status for user {user_id}: {e}")
        return False
    if not banned_until:
        return False
    banned_until_dt = parse_iso_datetime(banned_until)
    return banned_until_dt is None or banned_until_dt > datetime.now(timezone.utc)


def authenticate(email: str | EmailStr, data: dict):
    return supabase_client().auth.sign_in_with_otp(credentials={
        "email": email,
        "options": {
            "data": data
        }
    })


def smtp_settings() -> tuple:
    """(server, port, use_tls, username, password) used by send_email.

    Single-tenant mode: the module values read at import (SMTP_SERVER, SMTP_PORT, SMTP_USE_TLS, USERNAME,
    PASSWORD), exactly as before. Multi-tenant mode: the current tenant's settings SMTP_SERVER (default
    smtp.gmail.com), SMTP_PORT (default 587), SMTP_USE_TLS (default false) and secrets SMTP_USERNAME /
    SMTP_PASSWORD (None when not set: send_email then raises "Missing required email configuration"; never
    another tenant's account, never the placeholders). Never log the username or password.
    """
    if _env_mode():
        return SMTP_SERVER, SMTP_PORT, SMTP_USE_TLS, USERNAME, PASSWORD
    from app.tenancy import current_tenant
    tenant = current_tenant()
    use_tls = (tenant.setting("SMTP_USE_TLS", "false") or "false").lower() in ("true", "1", "yes")
    return (tenant.setting("SMTP_SERVER", "smtp.gmail.com"), tenant.setting("SMTP_PORT", "587"), use_tls,
            tenant.optional_secret("SMTP_USERNAME"), tenant.optional_secret("SMTP_PASSWORD"))


def smtp_account_configured() -> bool:
    """The SMTP account (username and password) is set: the environment's in single-tenant mode (the same test
    as admin_mailer.smtp_configured), the current tenant's secrets in multi-tenant mode."""
    if _env_mode():
        return bool((os.getenv("SMTP_USERNAME") or "").strip() and (os.getenv("SMTP_PASSWORD") or "").strip())
    _, _, _, username, password = smtp_settings()
    return bool((username or "").strip() and (password or "").strip())


def send_email(subject: str, html_content: str, recipients: str, attachment: BytesIO = None):
    """
    Send an email with optional attachment.
    
    Args:
        subject (str): Email subject
        html_content (str): HTML content of the email
        recipients (str): Comma-separated list of recipient email addresses
        attachment (BytesIO, optional): Optional attachment to include in the email
        
    Raises:
        ValueError: If required email configuration is missing
        smtplib.SMTPException: If there's an error sending the email
    """
    smtp_server, smtp_port, smtp_use_tls, username, password = smtp_settings()
    if not all([smtp_server, smtp_port, username, password]):
        raise ValueError("Missing required email configuration")

    import smtplib
    from email.utils import formatdate, formataddr
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    from email.mime.base import MIMEBase
    from email import encoders

    try:
        # Create message
        msg = MIMEMultipart('mixed')  # Use 'mixed' for attachments
        msg['Subject'] = subject
        sender_email = get_config("SMTP_SENDER", "noreply@esim.com")
        sender_name = get_config("SMTP_SENDER_NAME", "Esim Support")
        msg['From'] = formataddr((sender_name, sender_email))
        msg['To'] = recipients
        msg['Date'] = formatdate(localtime=True)

        # Add text and HTML content as a subpart
        alt_part = MIMEMultipart('alternative')
        text_content = "Please view this email in an HTML-compatible email client."
        alt_part.attach(MIMEText(text_content, 'plain'))
        alt_part.attach(MIMEText(html_content, 'html'))
        msg.attach(alt_part)

        # Add attachment if provided
        if attachment:
            attachment.seek(0)
            img = MIMEBase('image', 'png')
            img.set_payload(attachment.read())
            encoders.encode_base64(img)
            img.add_header('Content-Disposition', 'attachment', filename='qr_code.png')
            msg.attach(img)
        logger.info(f"opening SMTP connection to {smtp_server}:{smtp_port}")
        # Send email
        if smtp_use_tls:
            with smtplib.SMTP_SSL(smtp_server, int(smtp_port), timeout=10) as server:
                server.login(username, password)
                server.send_message(msg)
                logger.info(f"Email sent successfully to {recipients}")
        else:
            with smtplib.SMTP(smtp_server, int(smtp_port), timeout=10) as server:
                server.starttls()
                server.login(username, password)
                server.send_message(msg)
                logger.info(f"Email sent successfully to {recipients}")
    except smtplib.SMTPException as e:
        logger.error(f"Failed to send email: {str(e)}")
        raise
    except Exception as e:
        logger.error(f"Unexpected error while sending email: {str(e)}")
        raise


def generate_qr_code(qr_data: str) -> BytesIO:
    qr = qrcode.make(qr_data)
    buffer = BytesIO()
    qr.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer


def generate_otp():
    return str(secrets.randbelow(900000) + 100000)


def email_template_secret_key(template_name: str) -> str:
    """Name of the tenant secret holding its own copy of a template: otp_email.htm -> EMAIL_TEMPLATE_OTP_EMAIL."""
    stem = os.path.splitext(os.path.basename(template_name))[0]
    return EMAIL_TEMPLATE_SECRET_PREFIX + re.sub(r"[^A-Z0-9]", "_", stem.upper())


def tenant_email_template_source(template_name: str) -> str | None:
    """The current tenant's own text of a template (multi-tenant mode), or None: single-tenant mode, or the tenant
    provides none.

    1. the tenant setting EMAIL_TEMPLATE_<NAME>: plain HTML, used as it is;
    2. else the tenant secret of the same name: base64-encoded UTF-8 text (the earlier format, still accepted; a
       value that is not valid base64 UTF-8 is logged by key name and skipped);
    3. else None, and the bundled file is used.
    """
    if _env_mode():
        return None
    from app.tenancy import get_optional_tenant_secret, get_tenant_setting
    key = email_template_secret_key(template_name)
    html = get_tenant_setting(key)
    if html and html.strip():
        return html
    encoded = get_optional_tenant_secret(key)
    if not encoded:
        return None
    try:
        return base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        logger.error(f"email template secret {key} is not base64-encoded UTF-8 text: the bundled template is used")
        return None


def get_email_template(template_name: str) -> Template | None:
    """
    Load an email template from the template's directory.
    Multi-tenant mode: the current tenant's own template (EMAIL_TEMPLATE_<NAME> secret) when it provides one,
    else the bundled file. A new Environment per call: nothing is cached across tenants.
    """
    try:
        if not _env_mode():
            loader = ChoiceLoader([FunctionLoader(tenant_email_template_source),
                                   FileSystemLoader(os.getenv("EMAIL_TEMPLATES_PATH", "app/email_templates"))])
            return Environment(loader=loader).get_template(template_name)
        env = Environment(loader=FileSystemLoader(os.getenv("EMAIL_TEMPLATES_PATH", "app/email_templates")))
        return env.get_template(template_name)
    except Exception as e:
        logger.error(f"Error loading email template {template_name}: {str(e)}")
        return None
