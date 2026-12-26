"""Configuration for the Click integration.

Every value is read **at call time, never at import time**, so importing this
module can never fail, whatever is or is not configured. A deployment that does
not use Click is therefore unaffected.

Values are read through the tenancy interface (`get_tenant_setting` /
`get_optional_tenant_secret`). With TENANT_PROVIDER=env, the default, that is
exactly the environment variable. In SaaS mode the same call returns the current
client's own Click account.

Source: "CLICK One Platform - Mini-App Reference" (2026-11-17), Part 1 §2
"Payments": after the contract, the merchant receives a Merchant ID, a Service ID
and a Secret Key. There are no test values; testing uses the issued production
identifiers.
"""

from dataclasses import dataclass
from typing import List

from app.tenancy import get_optional_tenant_secret, get_tenant_setting

TRUTHY = ("true", "1", "yes", "on")


def _setting(name: str) -> str:
    """A non-secret value, with whitespace-only treated as absent."""
    return (get_tenant_setting(name) or "").strip()


def is_click_enabled() -> bool:
    """Fail-closed feature gate for the Click payment type (CLICK_ENABLED, default false).

    This flag does NOT select the payment method: the frontend does that with
    `payment_type`. It only decides whether a `payment_type="Click"` request may
    run on this deployment.
    """
    return _setting("CLICK_ENABLED").lower() in TRUTHY


@dataclass(frozen=True)
class ClickConfig:
    """Immutable snapshot of the Click configuration for one operation."""

    enabled: bool = False
    # From the contract (PDF Part 1 §2 "Obtaining identifiers").
    service_id: str = ""
    merchant_id: str = ""
    # Signs Click's Prepare / Complete requests (Shop API). Secret: never log it.
    secret_key: str = ""
    # USD -> UZS rate. Optional: when blank, the UZS rate from the `currency`
    # table is used; when neither exists, payments fail closed (see amount.py).
    usd_to_uzs_rate: str = ""
    # Our page opened in Click's WebView after payment, e.g.
    # "https://<host>/plans?order_id={order_id}". `{order_id}` is replaced
    # with the order id (see payment_link.py).
    return_url: str = ""

    def __repr__(self) -> str:
        # The dataclass default repr would print the Secret Key.
        return (f"ClickConfig(enabled={self.enabled}, service_id={self.service_id!r}, "
                f"merchant_id={self.merchant_id!r}, secret_key={'***' if self.secret_key else ''!r}, "
                f"usd_to_uzs_rate={self.usd_to_uzs_rate!r}, return_url={self.return_url!r})")

    @classmethod
    def from_env(cls) -> "ClickConfig":
        """Build a snapshot from the current tenant (the environment today).

        Never raises for missing values: an unconfigured deployment yields a
        disabled, empty config. Validation is a separate, explicit step.
        """
        return cls(
            enabled=is_click_enabled(),
            service_id=_setting("CLICK_SERVICE_ID"),
            merchant_id=_setting("CLICK_MERCHANT_ID"),
            secret_key=(get_optional_tenant_secret("CLICK_SECRET_KEY") or "").strip(),
            usd_to_uzs_rate=_setting("CLICK_USD_TO_UZS_RATE"),
            return_url=_setting("CLICK_RETURN_URL"),
        )

    def missing_payment_settings(self) -> List[str]:
        """Names (never values) of the settings a payment cannot start without.

        CLICK_SECRET_KEY is not used to build the payment link, but it is required
        here anyway: without it, Click's Prepare request for this payment would be
        rejected, and the customer would reach a payment page that cannot succeed.

        CLICK_USD_TO_UZS_RATE is not listed: it has a database fallback (amount.py).
        """
        required = {
            "CLICK_SERVICE_ID": self.service_id,
            "CLICK_MERCHANT_ID": self.merchant_id,
            "CLICK_SECRET_KEY": self.secret_key,
            "CLICK_RETURN_URL": self.return_url,
        }
        return sorted(name for name, value in required.items() if not value)

    def validate_for_payment(self) -> None:
        """Raise a descriptive configuration error if a payment cannot be started."""
        from .exceptions import ClickConfigurationException

        missing = self.missing_payment_settings()
        if missing:
            raise ClickConfigurationException(
                details=f"Click is enabled but required configuration is missing: {', '.join(missing)}")
        if not (self.service_id.isdigit() and self.merchant_id.isdigit()):
            # Both are numbers in Click's system (Shop API: service_id int).
            raise ClickConfigurationException(
                details="Click configuration is invalid: CLICK_SERVICE_ID and CLICK_MERCHANT_ID must be numbers")


@dataclass(frozen=True)
class ClickRefundConfig:
    """Automatic refunds through the Merchant API (payment reversal). Off unless CLICK_REFUND_ENABLED.

    Without it, a paid order that cannot be delivered is flagged for manual review and refunded
    from merchant.click.uz by hand, as before.
    """

    enabled: bool = False
    service_id: str = ""
    # Issued by Click for Merchant API access; not one of the three contract values.
    merchant_user_id: str = ""
    # The Merchant API digest uses the service's secret key (CLICK_SECRET_KEY). Never log it.
    secret_key: str = ""
    api_url: str = ""

    def __repr__(self) -> str:
        return (f"ClickRefundConfig(enabled={self.enabled}, service_id={self.service_id!r}, "
                f"merchant_user_id={self.merchant_user_id!r}, secret_key={'***' if self.secret_key else ''!r}, "
                f"api_url={self.api_url!r})")

    @classmethod
    def from_env(cls) -> "ClickRefundConfig":
        return cls(
            enabled=_setting("CLICK_REFUND_ENABLED").lower() in TRUTHY,
            service_id=_setting("CLICK_SERVICE_ID"),
            merchant_user_id=_setting("CLICK_MERCHANT_USER_ID"),
            secret_key=(get_optional_tenant_secret("CLICK_SECRET_KEY") or "").strip(),
            api_url=_setting("CLICK_MERCHANT_API_URL"),
        )

    def missing_settings(self) -> List[str]:
        """Names (never values) of what an automatic reversal cannot run without."""
        required = {"CLICK_SERVICE_ID": self.service_id, "CLICK_MERCHANT_USER_ID": self.merchant_user_id,
                    "CLICK_SECRET_KEY": self.secret_key}
        return sorted(name for name, value in required.items() if not value)


def click_config() -> ClickConfig:
    """Convenience accessor mirroring the project's other config helpers."""
    return ClickConfig.from_env()
