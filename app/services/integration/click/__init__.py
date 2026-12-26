"""Click (click.uz) payment provider integration.

Public surface of the package: everything outside `app/services/integration/click/`
imports from here, so the files inside can be reorganised without touching callers.

Sources: "CLICK One Platform - Mini-App Reference" (2026-11-17) and Click's
"SHOP API" pages (Requests, Errors). Step 1 starts a payment (quote + payment
link). Step 2 answers Click's Prepare / Complete callbacks (signature, dto,
shop_errors here; the flow itself in app/services/click_callback_service.py).
"""

from .amount import CLICK_CURRENCY, RATE_SOURCE_DB, RATE_SOURCE_ENV, resolve_usd_to_uzs_rate, to_click_amount
from .config import ClickConfig, ClickRefundConfig, click_config, is_click_enabled
from .exceptions import ClickConfigurationException, ClickDisabledException, ClickException
from .dto import ClickCallbackRequest, form_fields, parse_callback_form
from .merchant_api import (ClickMerchantClient, LookupOutcome, LookupResult, ReversalOutcome, ReversalResult,
                           auth_header)
from .order_data import (
    CLAIM_OWNED_ORDER_FIELDS,
    ORDER_DATA_KEY,
    TOP_UP_DATA_KEY,
    ClickOrderData,
    embed_order_data,
    embed_top_up_iccid,
    read_order_data,
    read_top_up_iccid,
)
from .payment_link import CLICK_PAY_URL, CLICK_WEBVIEW_URL, build_payment_link, is_open_ended, webview_return_url
from .service import ClickService, database_usd_to_uzs_rate
from .shop_errors import ERROR_NOTES, ClickShopCode, ClickShopError
from .signature import ACTION_COMPLETE, ACTION_PREPARE, is_valid_signature, sign_string

__all__ = [
    "ACTION_COMPLETE",
    "ACTION_PREPARE",
    "CLAIM_OWNED_ORDER_FIELDS",
    "ERROR_NOTES",
    "ClickCallbackRequest",
    "ClickShopCode",
    "ClickShopError",
    "form_fields",
    "is_valid_signature",
    "parse_callback_form",
    "sign_string",
    "CLICK_CURRENCY",
    "CLICK_PAY_URL",
    "CLICK_WEBVIEW_URL",
    "RATE_SOURCE_DB",
    "RATE_SOURCE_ENV",
    "ORDER_DATA_KEY",
    "TOP_UP_DATA_KEY",
    "ClickConfig",
    "ClickMerchantClient",
    "ClickRefundConfig",
    "LookupOutcome",
    "LookupResult",
    "ReversalOutcome",
    "ReversalResult",
    "auth_header",
    "ClickConfigurationException",
    "ClickDisabledException",
    "ClickException",
    "ClickOrderData",
    "ClickService",
    "build_payment_link",
    "click_config",
    "database_usd_to_uzs_rate",
    "embed_order_data",
    "embed_top_up_iccid",
    "is_click_enabled",
    "is_open_ended",
    "read_order_data",
    "read_top_up_iccid",
    "resolve_usd_to_uzs_rate",
    "to_click_amount",
    "webview_return_url",
]
