"""Configuration for the LinkAja integration.

Everything provider-specific that can vary between deployments lives here, and
is read from the environment **at call time, never at import time**. That is
what guarantees requirement "application startup MUST continue working when
LinkAja is not configured": importing this module cannot fail, cannot raise and
cannot log, regardless of what is or is not set in the environment.

Two categories of value are declared:

1. **Deployment values** - base URL, credentials, redirect URLs. Names are
   stable; only the values come from the LinkAja onboarding pack.
2. **Contract values** - endpoint paths and the notify (Inform Payment)
   verification inputs. These are declared as configuration so that a change
   on LinkAja's side can be applied without a code change. They default to
   empty, and an empty contract value makes the corresponding operation fail
   closed rather than issue a guessed request or accept an unverified notify.

Spec reference: "LinkAja Applink SNAP" v1.1 (2025-05-08), §4.3 Inform Payment
and §5.1.3 signature for debit notify.

Multi-tenant mode (TENANT_PROVIDER other than env): the same names are read from
the current tenant instead of the environment - names that look like secrets
(LINKAJA_CLIENT_SECRET, LINKAJA_PRIVATE_KEY, LINKAJA_NOTIFY_PUBLIC_KEY, see
app.config.helper.is_secret_key) from its secrets, the others from its settings.
Outside any tenant the values are empty (LinkAja disabled, fail closed), except
is_link_aja_enabled(), which then says whether any live tenant has it enabled.
"""

import os
from dataclasses import dataclass, field
from typing import List

from .exceptions import LinkAjaConfigurationException

TRUTHY = ("true", "1", "yes", "on")

# Applied to every outbound LinkAja call. Deliberately modest: a payment
# initiation sits in the user's request path.
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_READ_TIMEOUT = 30.0

# urlParams[] entry of payment creation. LinkAja confirmed (and the dev sandbox
# showed, variant E) that it only sends the customer back to our URL with type
# "partnerApplink" and isDeeplink "Y". Both are configurable in case production
# differs: LINKAJA_URL_PARAM_TYPE / LINKAJA_URL_PARAM_IS_DEEPLINK.
DEFAULT_URL_PARAM_TYPE = "partnerApplink"
DEFAULT_IS_DEEPLINK = "Y"

# EndpointUrl forms of the notify string-to-sign (§5.1.3) that can be tried.
# The spec does not say which one LinkAja signs, and our urlParams URL carries
# a query string (?order_id=...):
#   path        /api/v1/callback/linkaja
#   path_query  /api/v1/callback/linkaja?order_id=...
#   full_url    https://<host>/api/v1/callback/linkaja?order_id=...
NOTIFY_ENDPOINT_FORMS = ("path", "path_query", "full_url")

# GET return (customer back from the LinkAja app): one Inquiry Status before
# the redirect, bounded so the customer is never held long. See
# LinkAjaCallbackService.settle_on_return.
DEFAULT_RETURN_INQUIRY_TIMEOUT = 5.0
FALSY = ("false", "0", "no", "off")

# How long the payment_url (LinkAja Applink) can be used after creation. The
# spec fixes it at 5 minutes and LinkAja's create response does not carry it,
# so it is configuration: sent to clients as `payment_url_expires_in`.
DEFAULT_PAYMENT_URL_TTL_SECONDS = 300
DEFAULT_NOTIFY_SIGNATURE_FORMS = "path"


def _env_mode() -> bool:
    """Single-tenant mode (TENANT_PROVIDER=env, the default). Imported lazily: importing this module must
    stay free of side effects and import cycles."""
    from app.tenancy import is_env_mode
    return is_env_mode()


def _current_tenant():
    """The current tenant, or None when no tenant is set (multi-tenant mode, outside a request or job)."""
    from app.tenancy import NoTenantError, current_tenant
    try:
        return current_tenant()
    except NoTenantError:
        return None


def _tenant_value(tenant, name: str, default: str) -> str:
    from app.config.helper import is_secret_key
    if is_secret_key(name):
        return tenant.optional_secret(name) or default
    return tenant.setting(name, default)


def _env(name: str, default: str = "") -> str:
    """Read an env var, treating whitespace-only as absent.

    Multi-tenant mode: the current tenant's value of the same name (`default`
    when no tenant is set, so building a config never raises).
    """
    if _env_mode():
        return (os.getenv(name, default) or "").strip()
    tenant = _current_tenant()
    if tenant is None:
        return (default or "").strip()
    return (_tenant_value(tenant, name, default) or "").strip()


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        # An unparseable timeout must not take the deployment down; fall back to
        # the safe default. The value is non-secret, so it is safe to surface.
        return default


def _positive(value: float, default: float) -> float:
    return value if value > 0 else default


def _env_positive_int(name: str, default: int) -> int:
    """A whole number of seconds > 0; anything else falls back to `default`."""
    raw = _env(name)
    try:
        value = int(raw) if raw else default
    except ValueError:
        return default
    return value if value > 0 else default


def is_link_aja_enabled() -> bool:
    """Fail-closed feature gate for the LinkAja payment type.

    Read at call time so the flag can be flipped on a Render deployment without
    a code change.

    This flag does NOT select the payment method - the frontend does that via
    `payment_type`. It only decides whether a `payment_type="LinkAja"` request
    is allowed to execute on this deployment. Defaults to false, which is what
    keeps the shared QA deployment safe for resellers that have not onboarded
    LinkAja.

    Multi-tenant mode: the current tenant's LINKAJA_ENABLED. Outside any tenant
    (app startup, deciding whether to start the reconciliation job): True when
    at least one live tenant has it enabled.
    """
    if not _env_mode() and _current_tenant() is None:
        return _any_live_tenant_enabled()
    return _enabled_for_current()


def _enabled_for_current() -> bool:
    return _env("LINKAJA_ENABLED", "false").lower() in TRUTHY


def _any_live_tenant_enabled() -> bool:
    from loguru import logger
    from app.tenancy import get_tenant_provider
    try:
        tenants = get_tenant_provider().list_live()
    except Exception as exc:  # the tenant source is unreachable: LinkAja stays off, nothing else fails
        logger.error(f"[LinkAja] cannot list tenants to check LINKAJA_ENABLED: {type(exc).__name__}")
        return False
    return any((_tenant_value(t, "LINKAJA_ENABLED", "false") or "").strip().lower() in TRUTHY for t in tenants)


@dataclass(frozen=True)
class LinkAjaConfig:
    """Immutable snapshot of the LinkAja configuration for one operation."""

    enabled: bool = False

    # --- deployment values (names stable, values from onboarding) ----------
    base_url: str = ""
    client_id: str = ""
    client_secret: str = ""
    merchant_id: str = ""
    # SNAP headers/body values from the LinkAja onboarding pack.
    partner_id: str = ""        # X-PARTNER-ID
    channel_id: str = ""        # CHANNEL-ID
    terminal_id: str = ""       # body terminalId / additionalInfo.terminalId
    terminal_name: str = ""     # body additionalInfo.terminalName
    # RSA key that signs the access-token request: PEM text, or a path to it.
    private_key: str = ""
    private_key_path: str = ""
    # Sent as User-Agent on payment creation (the collection sends "ios").
    user_agent: str = ""
    # urlParams[].type and .isDeeplink on payment creation (see DEFAULT_URL_PARAM_TYPE).
    url_param_type: str = DEFAULT_URL_PARAM_TYPE
    url_param_is_deeplink: str = DEFAULT_IS_DEEPLINK
    # USD -> IDR rate. BUSINESS DECISION: see amount.py. Blank fails closed.
    usd_to_idr_rate: str = ""
    # Public URL of our notify endpoint. LinkAja calls it after the payment, and
    # it is sent to them as urlParams[0].url (type url_param_type) with
    # "?order_id=<order id>" appended. LinkAja uses the same URL to send the
    # customer back (a GET), which redirects to frontend_return_url.
    notify_url: str = ""
    # Frontend page the customer lands on after paying, e.g.
    # "https://<frontend>/plans?order_id={order_id}". `{order_id}` is replaced
    # with the order id (or removed when the GET has no valid one).
    frontend_return_url: str = ""
    # Frontend page the customer of a LinkAja TOP-UP lands on, e.g.
    # "https://<frontend>/esim/{iccid}?order_id={order_id}". `{iccid}` is replaced
    # with the stored top-up iccid; without one the customer goes to "/esim".
    # `{order_id}` (optional) carries the order to the frontend. Empty = top-ups
    # use frontend_return_url like every other order (the behaviour before).
    frontend_top_up_return_url: str = ""
    # Seconds the payment_url can be used, returned as payment_url_expires_in.
    payment_url_ttl_seconds: int = DEFAULT_PAYMENT_URL_TTL_SECONDS
    # Not sent to LinkAja by any request; kept for reference only.
    callback_url: str = ""
    success_url: str = ""
    cancel_url: str = ""

    # --- contract values (filled in from the official specification) -------
    # Empty means "not specified yet" -> the operation fails closed instead of
    # issuing a guessed request. These are configuration rather than constants
    # so applying the spec does not require touching Python at all.
    auth_path: str = ""
    create_payment_path: str = ""
    payment_status_path: str = ""
    # LinkAja's public key that verifies the notify X-SIGNATURE (spec §5.1.3,
    # SHA256withRSA): PEM text, or a path to it. Unset = every notify is rejected.
    notify_public_key: str = ""
    notify_public_key_path: str = ""
    # The "EndpointUrl" LinkAja puts in the notify stringToSign. Not pinned by
    # the spec (full URL or path?); when empty, it is built from the request as
    # received, in the forms listed by notify_signature_forms.
    notify_endpoint_url: str = ""
    # Comma-separated EndpointUrl forms tried, in order, when
    # notify_endpoint_url is empty: "path", "path_query", "full_url" (see
    # NOTIFY_ENDPOINT_FORMS). Default: the path without the query string.
    notify_signature_forms: str = DEFAULT_NOTIFY_SIGNATURE_FORMS

    # --- transport --------------------------------------------------------
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    read_timeout: float = DEFAULT_READ_TIMEOUT

    # --- GET return -------------------------------------------------------
    # LINKAJA_RETURN_INQUIRY_ENABLED: only an explicit false/0/no/off turns the
    # inquiry off (the redirect itself is unaffected).
    return_inquiry_enabled: bool = True
    return_inquiry_timeout: float = DEFAULT_RETURN_INQUIRY_TIMEOUT

    @classmethod
    def from_env(cls) -> "LinkAjaConfig":
        """Build a config snapshot from the current environment.

        Never raises: an unconfigured environment yields a config whose
        `enabled` is False and whose values are empty. Validation is a separate,
        explicit step so that merely constructing the service is always safe.
        """
        return cls(
            enabled=_enabled_for_current(),
            base_url=_env("LINKAJA_BASE_URL"),
            client_id=_env("LINKAJA_CLIENT_ID"),
            client_secret=_env("LINKAJA_CLIENT_SECRET"),
            merchant_id=_env("LINKAJA_MERCHANT_ID"),
            partner_id=_env("LINKAJA_PARTNER_ID"),
            channel_id=_env("LINKAJA_CHANNEL_ID"),
            terminal_id=_env("LINKAJA_TERMINAL_ID"),
            terminal_name=_env("LINKAJA_TERMINAL_NAME"),
            private_key=_env("LINKAJA_PRIVATE_KEY"),
            private_key_path=_env("LINKAJA_PRIVATE_KEY_PATH"),
            user_agent=_env("LINKAJA_USER_AGENT"),
            url_param_type=_env("LINKAJA_URL_PARAM_TYPE", DEFAULT_URL_PARAM_TYPE) or DEFAULT_URL_PARAM_TYPE,
            url_param_is_deeplink=_env("LINKAJA_URL_PARAM_IS_DEEPLINK", DEFAULT_IS_DEEPLINK) or DEFAULT_IS_DEEPLINK,
            usd_to_idr_rate=_env("LINKAJA_USD_TO_IDR_RATE"),
            notify_url=_env("LINKAJA_NOTIFY_URL"),
            frontend_return_url=_env("LINKAJA_FRONTEND_RETURN_URL"),
            frontend_top_up_return_url=_env("LINKAJA_FRONTEND_TOPUP_RETURN_URL"),
            payment_url_ttl_seconds=_env_positive_int("LINKAJA_PAYMENT_URL_TTL_SECONDS",
                                                      DEFAULT_PAYMENT_URL_TTL_SECONDS),
            callback_url=_env("LINKAJA_CALLBACK_URL"),
            success_url=_env("LINKAJA_SUCCESS_URL"),
            cancel_url=_env("LINKAJA_CANCEL_URL"),
            auth_path=_env("LINKAJA_AUTH_PATH"),
            create_payment_path=_env("LINKAJA_CREATE_PAYMENT_PATH"),
            payment_status_path=_env("LINKAJA_PAYMENT_STATUS_PATH"),
            notify_public_key=_env("LINKAJA_NOTIFY_PUBLIC_KEY"),
            notify_public_key_path=_env("LINKAJA_NOTIFY_PUBLIC_KEY_PATH"),
            notify_endpoint_url=_env("LINKAJA_NOTIFY_ENDPOINT_URL"),
            notify_signature_forms=(_env("LINKAJA_NOTIFY_SIGNATURE_FORMS", DEFAULT_NOTIFY_SIGNATURE_FORMS)
                                    or DEFAULT_NOTIFY_SIGNATURE_FORMS),
            connect_timeout=_env_float("LINKAJA_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT),
            read_timeout=_env_float("LINKAJA_READ_TIMEOUT", DEFAULT_READ_TIMEOUT),
            return_inquiry_enabled=_env("LINKAJA_RETURN_INQUIRY_ENABLED").lower() not in FALSY,
            return_inquiry_timeout=_positive(_env_float("LINKAJA_RETURN_INQUIRY_TIMEOUT_SECONDS",
                                                        DEFAULT_RETURN_INQUIRY_TIMEOUT),
                                             DEFAULT_RETURN_INQUIRY_TIMEOUT),
        )

    # -- validation --------------------------------------------------------
    # Split by operation so a deployment that can create payments is not blocked
    # by, say, a missing status-query path.

    def missing_payment_settings(self) -> List[str]:
        """Deployment values required before any payment can be initiated.

        LINKAJA_NOTIFY_URL is the `urlParams` URL: LinkAja confirmed that our notify
        endpoint goes there. LINKAJA_SUCCESS_URL, LINKAJA_CALLBACK_URL and
        LINKAJA_CANCEL_URL are not required: no LinkAja request carries them.
        """
        required = {
            "LINKAJA_BASE_URL": self.base_url,
            "LINKAJA_CLIENT_ID": self.client_id,
            "LINKAJA_CLIENT_SECRET": self.client_secret,
            "LINKAJA_PARTNER_ID": self.partner_id,
            "LINKAJA_CHANNEL_ID": self.channel_id,
            "LINKAJA_MERCHANT_ID": self.merchant_id,
            "LINKAJA_TERMINAL_ID": self.terminal_id,
            "LINKAJA_TERMINAL_NAME": self.terminal_name,
            "LINKAJA_PRIVATE_KEY or LINKAJA_PRIVATE_KEY_PATH": self.private_key or self.private_key_path,
            "LINKAJA_USD_TO_IDR_RATE": self.usd_to_idr_rate,
            "LINKAJA_NOTIFY_URL": self.notify_url,
        }
        return sorted(name for name, value in required.items() if not value)

    def validate_for_payment(self) -> None:
        """Raise a descriptive configuration error if payments cannot be made.

        Names only - never values - so this can be logged and returned safely.
        """
        missing = self.missing_payment_settings()
        if missing:
            raise LinkAjaConfigurationException(
                details=f"LinkAja is enabled but required configuration is missing: {', '.join(missing)}"
            )

    def validate_for_callback(self) -> None:
        """Raise if inbound notifies cannot be authenticated.

        The notify is signed with SHA256withRSA (spec §5.1.3), so the one thing
        that can authenticate it is LinkAja's public key. Without it every
        notify is rejected: this is checked independently of payment creation
        and fails closed.
        """
        if not (self.notify_public_key or self.notify_public_key_path):
            raise LinkAjaConfigurationException(
                details="LinkAja callback verification is not configured: "
                        "LINKAJA_NOTIFY_PUBLIC_KEY or LINKAJA_NOTIFY_PUBLIC_KEY_PATH"
            )
        self.signature_forms()

    def signature_forms(self) -> List[str]:
        """The EndpointUrl forms to try, in order. An unknown or empty list is a
        configuration error (fails closed) rather than a silent default."""
        forms = [f.strip().lower() for f in (self.notify_signature_forms or "").split(",") if f.strip()]
        unknown = [f for f in forms if f not in NOTIFY_ENDPOINT_FORMS]
        if not forms or unknown:
            raise LinkAjaConfigurationException(
                details=f"LINKAJA_NOTIFY_SIGNATURE_FORMS must list one or more of "
                        f"{', '.join(NOTIFY_ENDPOINT_FORMS)}")
        return list(dict.fromkeys(forms))


def link_aja_config() -> LinkAjaConfig:
    """Convenience accessor mirroring the project's other config helpers."""
    return LinkAjaConfig.from_env()
