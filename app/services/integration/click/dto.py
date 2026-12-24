"""Reading Click's Prepare / Complete requests (step 2b).

Click sends a form (`application/x-www-form-urlencoded`, like an HTML form), not
JSON. `parse_callback_form` turns the raw body into a `ClickCallbackRequest`
and keeps every value as the exact text received, because the signature is
computed over that text (see signature.py).

Fields, from Click "SHOP API - Requests":

    click_trans_id       bigint   Click's payment id
    service_id           int      our Service ID
    click_paydoc_id      bigint   payment number shown to the customer in Click
    merchant_trans_id    varchar  our order id (the `transaction_param` of the link)
    merchant_prepare_id  int      Complete only: the id we returned from Prepare
    amount               float    soums
    action               int      0 = Prepare, 1 = Complete
    error                int      0, or < 0 when the payment failed on Click's side
    error_note           varchar
    sign_time            varchar  "YYYY-MM-DD HH:mm:ss"
    sign_string          varchar  md5, see signature.py

Anything missing or malformed is answered with -8 "Error in request from click".
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Mapping, Optional
from urllib.parse import parse_qs

from .shop_errors import ClickShopCode, ClickShopError
from .signature import ACTION_COMPLETE

_REQUIRED = ("click_trans_id", "service_id", "click_paydoc_id", "merchant_trans_id", "amount",
             "action", "error", "sign_time", "sign_string")

_MAX_BODY_BYTES = 8 * 1024  # a real request is a few hundred bytes


@dataclass(frozen=True)
class ClickCallbackRequest:
    """One Prepare or Complete request, values exactly as received."""

    click_trans_id: str
    service_id: str
    click_paydoc_id: str
    merchant_trans_id: str
    amount: str
    action: str
    error: str
    error_note: str
    sign_time: str
    sign_string: str
    merchant_prepare_id: Optional[str] = None

    @property
    def amount_value(self) -> Decimal:
        return Decimal(self.amount)

    @property
    def error_code(self) -> int:
        return int(self.error)

    def log_fields(self) -> dict:
        """What may be written to our logs: everything except the signature."""
        return {"click_trans_id": self.click_trans_id, "service_id": self.service_id,
                "click_paydoc_id": self.click_paydoc_id, "merchant_trans_id": self.merchant_trans_id,
                "merchant_prepare_id": self.merchant_prepare_id, "amount": self.amount,
                "action": self.action, "error": self.error, "error_note": self.error_note,
                "sign_time": self.sign_time}


def form_fields(raw_body: bytes) -> dict:
    """The form fields of the body as a plain dict (last value wins), or {} when unreadable."""
    if not raw_body or len(raw_body) > _MAX_BODY_BYTES:
        return {}
    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    return {key: values[-1] for key, values in parse_qs(text, keep_blank_values=True).items()}


def _is_int(value: str) -> bool:
    try:
        int(value)
        return True
    except (TypeError, ValueError):
        return False


def parse_callback_form(fields: Mapping[str, str]) -> ClickCallbackRequest:
    """Validate the fields and build the request. Raises ClickShopError(-8) when invalid."""
    values = {key: (fields.get(key) or "").strip() for key in (*_REQUIRED, "error_note", "merchant_prepare_id")}

    missing = [key for key in _REQUIRED if not values[key]]
    if missing:
        raise ClickShopError(ClickShopCode.ERROR_IN_REQUEST_FROM_CLICK,
                             f"missing field(s): {', '.join(missing)}")

    for key in ("click_trans_id", "service_id", "click_paydoc_id"):
        if not values[key].isdigit():
            raise ClickShopError(ClickShopCode.ERROR_IN_REQUEST_FROM_CLICK, f"{key} is not a number")
    if not _is_int(values["action"]) or not _is_int(values["error"]):
        raise ClickShopError(ClickShopCode.ERROR_IN_REQUEST_FROM_CLICK, "action or error is not an integer")
    try:
        amount = Decimal(values["amount"])
    except InvalidOperation:
        raise ClickShopError(ClickShopCode.ERROR_IN_REQUEST_FROM_CLICK, "amount is not a number")
    if not amount.is_finite():
        raise ClickShopError(ClickShopCode.ERROR_IN_REQUEST_FROM_CLICK, "amount is not a number")

    prepare_id = values["merchant_prepare_id"] or None
    if values["action"] == ACTION_COMPLETE:
        if not prepare_id or not prepare_id.isdigit():
            raise ClickShopError(ClickShopCode.ERROR_IN_REQUEST_FROM_CLICK,
                                 "Complete without a numeric merchant_prepare_id")

    return ClickCallbackRequest(
        click_trans_id=values["click_trans_id"],
        service_id=values["service_id"],
        click_paydoc_id=values["click_paydoc_id"],
        merchant_trans_id=values["merchant_trans_id"],
        amount=values["amount"],
        action=values["action"],
        error=values["error"],
        error_note=values["error_note"],
        sign_time=values["sign_time"],
        sign_string=values["sign_string"],
        merchant_prepare_id=prepare_id,
    )
