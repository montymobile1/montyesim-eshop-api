"""Order amount (USD cents) -> Click amount (UZS, "soums").

Orders are stored in USD minor units (cents). Click charges in soums (Shop API:
"amount - Payment amount (in soums)"). The rate comes from, in order:

1. CLICK_USD_TO_UZS_RATE, when it is set. An invalid value (not a number, zero
   or negative) is a configuration error. It does NOT fall back to the database,
   because an operator who set the value means it to be used.
2. Otherwise, the UZS row of the `currency` table (name "UZS", default_currency
   "USD"), the table the Card flow converts with.
3. Otherwise the payment fails closed: no rate, no payment.

Why not `CurrencyService.get_currency_rate`: it returns 1.0 when the currency is
missing, which would charge 1 soum per dollar. Here a missing rate is an error.

Rounding: to whole soums, half-up. The Shop API types `amount` as a float but
gives no precision. The soum's minor unit (tiyin) is not used in practice. The
callbacks compare amounts numerically, so "125000" and "125000.00" are the
same amount.
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Callable, Optional, Tuple

from .exceptions import ClickConfigurationException

CLICK_CURRENCY = "UZS"
ORDER_CURRENCY = "USD"

RATE_SOURCE_ENV = "env"
RATE_SOURCE_DB = "db"

#: Returns the USD -> UZS rate stored in the database, or None when there is none.
RateLookup = Callable[[], Optional[float]]


def _positive_decimal(raw) -> Optional[Decimal]:
    """`raw` as a finite Decimal > 0, or None."""
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    return value if value.is_finite() and value > 0 else None


def resolve_usd_to_uzs_rate(configured_rate: str, db_rate_lookup: RateLookup) -> Tuple[Decimal, str]:
    """The rate to use and where it came from ("env" or "db"). Raises when there is none."""
    if configured_rate:
        rate = _positive_decimal(configured_rate)
        if rate is None:
            raise ClickConfigurationException(
                details="Click amount conversion is not configured: CLICK_USD_TO_UZS_RATE must be a positive number")
        return rate, RATE_SOURCE_ENV

    try:
        db_value = db_rate_lookup()
    except Exception as exc:  # a database failure must not turn into a guessed rate
        raise ClickConfigurationException(
            details=f"Click amount conversion failed: the UZS rate could not be read ({type(exc).__name__})") from exc
    rate = _positive_decimal(db_value) if db_value is not None else None
    if rate is None:
        raise ClickConfigurationException(
            details="Click amount conversion is not configured: CLICK_USD_TO_UZS_RATE is not set "
                    "and the currency table has no positive USD->UZS rate")
    return rate, RATE_SOURCE_DB


def to_click_amount(amount_minor_units: int, currency: str, rate: Decimal) -> str:
    """USD cents -> whole soums as a string, e.g. 1099 cents at 12650 -> "139024"."""
    if str(currency).upper() != ORDER_CURRENCY:
        raise ClickConfigurationException(
            details=f"Click amount conversion supports USD orders only, got {currency}")
    soums = (Decimal(int(amount_minor_units)) / Decimal(100) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if soums <= 0:
        raise ClickConfigurationException(details="Click amount conversion produced a non-positive amount")
    return str(soums)
