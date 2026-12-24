"""Per-order Click payment data, stored on the order without a migration.

Click's Prepare and Complete requests carry the amount Click is charging. It
must be compared with the UZS amount we put in the payment link, *not* with a
new conversion at the rate of the moment. Otherwise a rate change while the
customer is paying would reject a good payment. So the quote is saved on the
order before the link is returned.

Where: `user_order` has no spare column, so the quote goes inside `bundle_data`
(the order's JSON snapshot of the `BundleDTO` that was sold) under one reserved
key. This is the same approach as LinkAja's `linkaja_payment` key, and safe for
the same reason: every reader parses `bundle_data` with
`BundleDTO.model_validate_json`, and `BundleDTO` has `extra="ignore"`, so the
extra key is invisible to them.

A Click bundle top-up also needs the target eSIM's iccid when it is
provisioned. It is stored next to the quote under its own key, in the same
update.
"""

import json
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict

#: Reserved key inside the order's `bundle_data` JSON object.
ORDER_DATA_KEY = "click_payment"

#: Reserved key for what a Click top-up needs at provisioning time.
TOP_UP_DATA_KEY = "click_top_up"

#: Columns written by the Prepare / Complete callbacks (the atomic pending ->
#: success claim). Provisioning must never write them back from an in-memory
#: order, or a stale copy would undo the claim or drop the stored quote. The same
#: columns as LinkAja's, for the same reason (BundleService excludes them).
CLAIM_OWNED_ORDER_FIELDS = frozenset(
    {"payment_status", "payment_time", "callback_time", "payment_intent_code", "bundle_data"})


class ClickOrderData(BaseModel):
    """The exact amount put in the Click payment link for an order, and how it was derived."""

    amount: str                    # UZS, whole soums, as sent in the link, e.g. "139024"
    currency: str                  # "UZS"
    usd_to_uzs_rate: str           # the rate used
    rate_source: str               # "env" (CLICK_USD_TO_UZS_RATE) or "db" (currency table)
    order_amount_minor_units: int  # the USD cents the amount was derived from
    quoted_at: str                 # ISO timestamp, for support and debugging

    model_config = ConfigDict(extra="ignore")


def _load_object(bundle_data: Optional[str]) -> Optional[dict[str, Any]]:
    if not bundle_data:
        return None
    try:
        parsed = json.loads(bundle_data)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def embed_order_data(bundle_data: Optional[str], data: ClickOrderData) -> str:
    """`bundle_data` with the quote added under ORDER_DATA_KEY; every other key unchanged.

    Raises ValueError when `bundle_data` is not a JSON object: the quote could
    not be read back, so the callbacks could not check the amount.
    """
    snapshot = _load_object(bundle_data)
    if snapshot is None:
        raise ValueError("order bundle_data is not a JSON object; cannot embed the Click quote")
    snapshot[ORDER_DATA_KEY] = data.model_dump()
    return json.dumps(snapshot)


def read_order_data(bundle_data: Optional[str]) -> Optional[ClickOrderData]:
    """The stored quote, or None when absent or unreadable."""
    snapshot = _load_object(bundle_data)
    if not snapshot or not isinstance(snapshot.get(ORDER_DATA_KEY), dict):
        return None
    try:
        return ClickOrderData.model_validate(snapshot[ORDER_DATA_KEY])
    except ValueError:
        return None


def embed_top_up_iccid(bundle_data: Optional[str], iccid: str) -> str:
    """`bundle_data` with the top-up target iccid under TOP_UP_DATA_KEY; every other key unchanged."""
    if not iccid or not iccid.strip():
        raise ValueError("a Click top-up needs the iccid of the eSIM to top up")
    snapshot = _load_object(bundle_data)
    if snapshot is None:
        raise ValueError("order bundle_data is not a JSON object; cannot embed the top-up iccid")
    snapshot[TOP_UP_DATA_KEY] = {"iccid": iccid.strip()}
    return json.dumps(snapshot)


def read_top_up_iccid(bundle_data: Optional[str]) -> Optional[str]:
    """The stored top-up iccid, or None when absent or unreadable."""
    snapshot = _load_object(bundle_data)
    if not snapshot or not isinstance(snapshot.get(TOP_UP_DATA_KEY), dict):
        return None
    iccid = snapshot[TOP_UP_DATA_KEY].get("iccid")
    return iccid if isinstance(iccid, str) and iccid else None
