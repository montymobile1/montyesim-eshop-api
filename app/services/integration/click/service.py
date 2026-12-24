"""Click provider service: the one class the rest of the code talks to.

`UserBundleService` (and, in step 2, the callback service) use only this class.
They do not need to know how the link is built, where the rate comes from or
what Click's parameters are called.

Step 1 covers starting a payment: the enable gate, configuration checks, the UZS
quote, and the payment link. There is no outgoing call to Click: in the Shop API
flow, Click calls us (Prepare, then Complete) after the customer opens the link.
"""

from datetime import datetime, timezone
from typing import Optional

from loguru import logger

from .amount import CLICK_CURRENCY, RateLookup, resolve_usd_to_uzs_rate, to_click_amount
from .config import ClickConfig
from .exceptions import ClickDisabledException
from .order_data import ClickOrderData
from .payment_link import build_payment_link, is_open_ended


def database_usd_to_uzs_rate() -> Optional[float]:
    """The USD -> UZS rate in the `currency` table, or None when there is no such row.

    Imported lazily, so building the service never touches the database.
    """
    from app.repo.currency_repo import CurrencyRepo

    row = CurrencyRepo().get_first_by(where={"name": CLICK_CURRENCY, "default_currency": "USD"})
    return row.rate if row else None


class ClickService:
    """Click payments for one deployment (or, in SaaS mode, one tenant)."""

    def __init__(self, config: Optional[ClickConfig] = None, rate_lookup: Optional[RateLookup] = None):
        self.__config = config or ClickConfig.from_env()
        self.__rate_lookup = rate_lookup or database_usd_to_uzs_rate

    @property
    def config(self) -> ClickConfig:
        return self.__config

    # -- gates -----------------------------------------------------------

    def is_enabled(self) -> bool:
        return self.__config.enabled

    def ensure_enabled(self) -> None:
        """Fail closed unless this deployment has opted into Click."""
        if not self.__config.enabled:
            raise ClickDisabledException(details="Payment type Click is not enabled on this deployment")

    def ensure_payments_available(self) -> None:
        """Enable gate first, then configuration.

        The order matters: a deployment that never opted in gets the clean 400
        "not enabled", not a 503 about credentials it was never meant to have.
        """
        self.ensure_enabled()
        self.__config.validate_for_payment()

    # -- starting a payment ----------------------------------------------

    def quote_amount(self, amount_minor_units: int, currency: str) -> ClickOrderData:
        """The UZS amount the payment link will carry, and how it was derived.

        Saved on the order before the link is returned. The callbacks compare
        Click's amount with this saved value only.
        """
        self.ensure_payments_available()
        rate, source = resolve_usd_to_uzs_rate(self.__config.usd_to_uzs_rate, self.__rate_lookup)
        return ClickOrderData(
            amount=to_click_amount(amount_minor_units, currency, rate),
            currency=CLICK_CURRENCY,
            usd_to_uzs_rate=str(rate),
            rate_source=source,
            order_amount_minor_units=int(amount_minor_units),
            quoted_at=datetime.now(timezone.utc).isoformat(),
        )

    def payment_link(self, order_id: str, quote: ClickOrderData) -> str:
        """The Click payment link for an order, carrying exactly the quoted amount."""
        self.ensure_payments_available()
        if not is_open_ended(self.__config.return_url):
            # Not fatal: the link still works, but Click may append to our last parameter.
            logger.warning("[Click] CLICK_RETURN_URL should end with an empty parameter, e.g. "
                           "'.../plans?order_id={order_id}&transaction_id=': Click appends to the end of it")
        return build_payment_link(
            service_id=self.__config.service_id,
            merchant_id=self.__config.merchant_id,
            amount=quote.amount,
            order_id=order_id,
            return_url_template=self.__config.return_url,
        )
