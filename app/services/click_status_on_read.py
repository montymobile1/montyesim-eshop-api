"""Click order status for GET /user/my-esim-by-order/{order_id} (step 2g).

After paying, Click sends the customer back to our page, which reads the order.
Click's Complete may reach us a moment later, so the page must be able to tell
"still waiting" from "failed":

* payment pending, or paid and the eSIM still being provisioned -> HTTP 202
  `pending` (the same answer as LinkAja's), so the frontend retries;
* payment pending for longer than CLICK_PAYMENT_TIMEOUT_MINUTES (default 30)
  -> HTTP 400 CLICK_PAYMENT_NOT_COMPLETED, so the frontend can say the payment
  was not completed;
* payment failed (Click reported an error) -> unchanged: the endpoint's existing
  400 PAYMENT_FAILURE.

The timeout is only *derived when reading*; nothing is written to the order. A
late Complete must still be able to settle it, and Click can retry for a while.
Click cannot be asked for the status (no Merchant API access yet), so unlike
LinkAja there is no inquiry here.

Scope: only when `applies_to(order)` is true (payment_type Click and
CLICK_ENABLED). Every other order takes the endpoint's usual path.
"""

import os
from datetime import datetime, timezone
from typing import Optional

from fastapi.responses import JSONResponse
from loguru import logger

from app.config.constants import ErrorMessages
from app.config.db import OrderStatusEnum, PaymentTypeEnum
from app.exceptions import CustomException
from app.models.user import UserOrderModel
from app.services.integration.click import is_click_enabled
from app.services.link_aja_status_on_read import is_not_ready, pending_response

DEFAULT_TIMEOUT_MINUTES = 30


def applies_to(order: UserOrderModel) -> bool:
    """Checked on payment_type first, so a non-Click order reads no setting."""
    return order.payment_type == PaymentTypeEnum.CLICK and is_click_enabled()


def timeout_minutes() -> int:
    raw = (os.getenv("CLICK_PAYMENT_TIMEOUT_MINUTES") or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_MINUTES
    return value if value > 0 else DEFAULT_TIMEOUT_MINUTES


def _age_minutes(order: UserOrderModel, now: datetime) -> Optional[float]:
    if not order.created_at:
        return None
    try:
        created = datetime.fromisoformat(order.created_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (now - created).total_seconds() / 60


def check(order: UserOrderModel, now: Optional[datetime] = None) -> Optional[JSONResponse]:
    """The 202 pending response, or None to let the endpoint continue (paid and provisioned,
    or failed). Raises CLICK_PAYMENT_NOT_COMPLETED for a payment pending past the timeout."""
    if order.payment_status == OrderStatusEnum.PENDING:
        age = _age_minutes(order, now or datetime.now(timezone.utc))
        if age is not None and age > timeout_minutes():
            logger.info(f"[Click] order {order.id}: payment not completed after {int(age)} min "
                        f"(derived on read, order left pending)")
            raise CustomException(code=400, name=ErrorMessages.CLICK_PAYMENT_NOT_COMPLETED,
                                  details=ErrorMessages.CLICK_PAYMENT_NOT_COMPLETED)
    return pending_response(order) if is_not_ready(order) else None
