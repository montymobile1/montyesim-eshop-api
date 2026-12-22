"""Click (click.uz) payment provider integration.

Public surface of the package: everything outside `app/services/integration/click/`
imports from here, so the files inside can be reorganised without touching callers.

Sources: "CLICK One Platform - Mini-App Reference" (2026-11-17) and Click's
"SHOP API" pages (Requests, Errors). Step 1 (this code) starts a payment. Step 2
adds the Prepare / Complete callbacks.
"""

from .amount import CLICK_CURRENCY, RATE_SOURCE_DB, RATE_SOURCE_ENV, resolve_usd_to_uzs_rate, to_click_amount
from .config import ClickConfig, click_config, is_click_enabled
from .exceptions import ClickConfigurationException, ClickDisabledException, ClickException
from .order_data import (
    ORDER_DATA_KEY,
    TOP_UP_DATA_KEY,
    ClickOrderData,
    embed_order_data,
    embed_top_up_iccid,
    read_order_data,
    read_top_up_iccid,
)
from .payment_link import CLICK_PAY_URL, CLICK_WEBVIEW_URL, build_payment_link, webview_return_url
from .service import ClickService, database_usd_to_uzs_rate

__all__ = [
    "CLICK_CURRENCY",
    "CLICK_PAY_URL",
    "CLICK_WEBVIEW_URL",
    "RATE_SOURCE_DB",
    "RATE_SOURCE_ENV",
    "ORDER_DATA_KEY",
    "TOP_UP_DATA_KEY",
    "ClickConfig",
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
    "read_order_data",
    "read_top_up_iccid",
    "resolve_usd_to_uzs_rate",
    "to_click_amount",
    "webview_return_url",
]
