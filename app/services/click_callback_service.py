"""Click Shop API callbacks: Prepare and Complete (step 2d).

After the customer confirms in Click, Click calls us twice:

1. **Prepare** (action=0): "may I charge order X for this amount?" We check and
   answer 0 (yes) or a negative code (no). Nothing is charged yet.
2. **Complete** (action=1): "I charged, finalize order X." We mark the order paid
   and answer 0, then provision the eSIM in the background.

Built in the same way as the LinkAja notify (`link_aja_callback_service.py`).

## Fail closed

Nothing touches an order before the request is authenticated: the signature is
checked first (signature.py). While Click is disabled or has no Secret Key,
every request is answered with -1 and nothing else runs. An unauthenticated
provisioning callback would let anyone mint free eSIMs.

## Idempotency

Complete claims the order with a conditional UPDATE (payment_status pending ->
success). Of N deliveries of the same Complete, exactly one wins the claim and
schedules provisioning; the others are answered -4 "Already paid".

## Click's rule after the money is withdrawn

A Complete reply may only be 0, -4 or -9 once Click has charged. So the checks
that matter run at Prepare, when no money has moved. Complete re-checks them, and
any refusal there (unknown order, amount, Prepare mismatch) is answered -9 so that
Click cancels the payment. Only the authentication answers (-1 / -8 / -3) keep
their own code: a request we cannot authenticate is not a payment we know of.

## Provisioning failure after payment

The customer has paid, so we still answer 0. The failure is flagged for manual
review (`OrderRefundService.flag_hub_failure_for_review`), exactly like LinkAja:
someone then cancels the payment from merchant.click.uz. No automatic Click
refund exists yet.

## merchant_prepare_id / merchant_confirm_id

Click needs integers; our order ids are UUIDs. We answer with Click's own
`click_trans_id` (stored on the order as `payment_intent_code`), which is unique
per Click payment and lets Complete check it belongs to the Prepare we accepted.
"""

import asyncio
import threading
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Callable, Optional

from fastapi import Request
from fastapi.responses import JSONResponse
from loguru import logger

from app.config.constants import ErrorMessages
from app.config.db import OrderStatusEnum, PaymentTypeEnum, UserOrderType
from app.exceptions import CustomException, OrderFulfilmentFailedException
from app.models.user import UserOrderModel
from app.repo import UserOrderRepo
from app.schemas.home import BundleDTO
from app.services.integration.click import ClickConfig, read_order_data, read_top_up_iccid
from app.services.integration.click.dto import ClickCallbackRequest, form_fields, parse_callback_form
from app.services.integration.click.shop_errors import ERROR_NOTES, ClickShopCode, ClickShopError
from app.services.integration.click.signature import (ACTION_COMPLETE, ACTION_PREPARE, is_valid_signature,
                                                      sign_string)
from app.services.order_refund_service import OrderRefundService
from app.services.task_executor import TaskExecutor

LOG = "[Click]"


def _as_int(value: Optional[str]):
    """Click's ids are numbers: echo them as JSON numbers when they are, else as received."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def shop_reply(fields: dict, code: ClickShopCode, id_field: Optional[str] = None,
               id_value: Optional[str] = None) -> dict:
    """Click's reply body. `id_field` is merchant_prepare_id (Prepare) or merchant_confirm_id
    (Complete) and is only sent on success."""
    body = {"click_trans_id": _as_int(fields.get("click_trans_id")),
            "merchant_trans_id": fields.get("merchant_trans_id"),
            "error": int(code), "error_note": ERROR_NOTES[code]}
    if code == ClickShopCode.SUCCESS and id_field:
        body[id_field] = _as_int(id_value)
    return body


class ClickCallbackService:
    """Turns an authenticated Click Prepare / Complete into (at most one) provisioning."""

    def __init__(self, user_order_repo: UserOrderRepo = None, bundle_service=None,
                 task_executor: Optional[TaskExecutor] = None,
                 order_refund_service: Optional[OrderRefundService] = None,
                 config_provider: Callable[[], ClickConfig] = None):
        self.__user_order_repo = user_order_repo or UserOrderRepo()
        self.__bundle_service = bundle_service  # created on first provisioning
        self.__task_executor = task_executor or TaskExecutor()
        self.__order_refund_service = order_refund_service  # created on first failure
        # Read per request, never cached: a configuration change needs no restart
        # and, in SaaS mode, each request reads its own tenant's values.
        self.__config_provider = config_provider or ClickConfig.from_env

    # ------------------------------------------------------------------ entry points

    async def handle_prepare(self, request: Request) -> JSONResponse:
        return await self.__handle(request, ACTION_PREPARE)

    async def handle_complete(self, request: Request) -> JSONResponse:
        return await self.__handle(request, ACTION_COMPLETE)

    async def __handle(self, request: Request, endpoint_action: str) -> JSONResponse:
        """Parse, authenticate, process; always HTTP 200 with Click's JSON body."""
        step = "Prepare" if endpoint_action == ACTION_PREPARE else "Complete"
        id_field = "merchant_prepare_id" if endpoint_action == ACTION_PREPARE else "merchant_confirm_id"
        fields = form_fields(await request.body())
        try:
            callback = parse_callback_form(fields)
            logger.info(f"{LOG} {step} received: {callback.log_fields()}")
            self.authenticate(callback, endpoint_action)
            if endpoint_action == ACTION_PREPARE:
                reply_id = self.process_prepare(callback)
            else:
                reply_id = self.process_complete(callback)
            body = shop_reply(fields, ClickShopCode.SUCCESS, id_field, reply_id)
        except ClickShopError as exc:
            logger.warning(f"{LOG} {step} refused for order {fields.get('merchant_trans_id')!r}: {exc}")
            body = shop_reply(fields, exc.code)
        except Exception as exc:  # database or unexpected error: Click retries an error reply
            logger.error(f"{LOG} {step} failed for order {fields.get('merchant_trans_id')!r}: "
                         f"{type(exc).__name__}: {exc}")
            body = shop_reply(fields, ClickShopCode.FAILED_TO_UPDATE_USER)
        logger.info(f"{LOG} {step} reply: {body}")
        return JSONResponse(status_code=200, content=body)

    # ------------------------------------------------------------------ authentication

    def authenticate(self, callback: ClickCallbackRequest, endpoint_action: str) -> None:
        """Fail closed: raise unless Click is enabled, configured for this service and the
        signature matches. Then check the action belongs to this endpoint."""
        config = self.__config_provider()
        if not config.enabled or not config.secret_key:
            raise ClickShopError(ClickShopCode.SIGN_CHECK_FAILED,
                                 "Click is disabled or CLICK_SECRET_KEY is not set: cannot verify")
        if callback.service_id != config.service_id:
            # In SaaS mode this is where the tenant will be chosen by service_id.
            raise ClickShopError(ClickShopCode.ERROR_IN_REQUEST_FROM_CLICK,
                                 f"service_id {callback.service_id} is not this deployment's service")
        expected = sign_string(click_trans_id=callback.click_trans_id, service_id=callback.service_id,
                               secret_key=config.secret_key, merchant_trans_id=callback.merchant_trans_id,
                               merchant_prepare_id=callback.merchant_prepare_id, amount=callback.amount,
                               action=callback.action, sign_time=callback.sign_time)
        if not is_valid_signature(callback.sign_string, expected):
            raise ClickShopError(ClickShopCode.SIGN_CHECK_FAILED, "signature does not match")
        if callback.action not in (ACTION_PREPARE, ACTION_COMPLETE) or callback.action != endpoint_action:
            raise ClickShopError(ClickShopCode.ACTION_NOT_FOUND,
                                 f"action {callback.action} sent to the "
                                 f"{'Prepare' if endpoint_action == ACTION_PREPARE else 'Complete'} URL")

    # ------------------------------------------------------------------ Prepare

    def process_prepare(self, callback: ClickCallbackRequest) -> str:
        """May Click charge this order? Returns merchant_prepare_id on yes, raises on no.

        No money has moved yet, so every check runs here, and a refusal costs nothing.
        """
        if callback.error_code < 0:
            # Click already failed on its side; the order stays pending so the
            # customer can try again from the app.
            raise ClickShopError(ClickShopCode.TRANSACTION_CANCELLED,
                                 f"Click reported error {callback.error} at Prepare: {callback.error_note!r}")
        order = self.__find_order(callback)
        self.__refuse_if_not_pending(order)
        self.__check_amount(order, callback)

        if order.payment_intent_code and order.payment_intent_code != callback.click_trans_id:
            # A new Click attempt for the same order (e.g. the first one was abandoned).
            # The latest Prepare wins; a late Complete for the old attempt is refused.
            logger.warning(f"{LOG} order {order.id}: new Click payment {callback.click_trans_id} replaces "
                           f"{order.payment_intent_code}")
        stored = self.__user_order_repo.update_by(
            where={"id": order.id, "payment_status": OrderStatusEnum.PENDING},
            data={"payment_intent_code": callback.click_trans_id, "callback_time": self.__now()})
        if not stored:
            # Paid or cancelled between our read and our write.
            raise ClickShopError(ClickShopCode.TRANSACTION_CANCELLED,
                                 f"order {order.id} stopped being pending during Prepare")
        logger.info(f"{LOG} order {order.id}: Prepare accepted for Click payment {callback.click_trans_id}")
        return callback.click_trans_id

    # ------------------------------------------------------------------ Complete

    def process_complete(self, callback: ClickCallbackRequest) -> str:
        """Click charged: claim the order once, schedule provisioning. Returns merchant_confirm_id.

        Any refusal other than -4 / -9 becomes -9 (Click's rule after the money is withdrawn),
        logged as an error because the customer may have paid for nothing.
        """
        try:
            return self.__complete(callback)
        except ClickShopError as exc:
            if exc.code in (ClickShopCode.ALREADY_PAID, ClickShopCode.TRANSACTION_CANCELLED):
                raise
            logger.error(f"{LOG} Complete for order {callback.merchant_trans_id!r} refused "
                         f"({int(exc.code)} {exc.note}: {exc.reason}); answering -9 so Click cancels the payment")
            raise ClickShopError(ClickShopCode.TRANSACTION_CANCELLED, exc.reason)

    def __complete(self, callback: ClickCallbackRequest) -> str:
        order = self.__find_order(callback)

        if callback.merchant_prepare_id != callback.click_trans_id or \
                order.payment_intent_code != callback.click_trans_id:
            raise ClickShopError(ClickShopCode.TRANSACTION_DOES_NOT_EXIST,
                                 f"Complete for Click payment {callback.click_trans_id} does not match the "
                                 f"Prepare accepted for order {order.id} ({order.payment_intent_code})")

        if callback.error_code < 0:
            self.__cancel_on_click_error(order, callback)
            raise ClickShopError(ClickShopCode.TRANSACTION_CANCELLED,
                                 f"Click reported error {callback.error}: {callback.error_note!r}")

        if order.payment_status == OrderStatusEnum.SUCCESS:
            raise ClickShopError(ClickShopCode.ALREADY_PAID, f"order {order.id} is already paid (duplicate)")
        if order.payment_status != OrderStatusEnum.PENDING:
            logger.error(f"{LOG} order {order.id} is {order.payment_status} but Click charged it: answering -9 "
                         f"so Click cancels the payment")
            raise ClickShopError(ClickShopCode.TRANSACTION_CANCELLED, f"order {order.id} is {order.payment_status}")
        self.__check_amount(order, callback)

        if not self.__claim_for_provisioning(order):
            current = self.__user_order_repo.get_by_id(order.id)
            if current and current.payment_status == OrderStatusEnum.SUCCESS:
                raise ClickShopError(ClickShopCode.ALREADY_PAID, f"order {order.id} claimed by a concurrent Complete")
            raise ClickShopError(ClickShopCode.TRANSACTION_CANCELLED,
                                 f"order {order.id} stopped being pending during Complete")

        self.__schedule_provisioning(order)
        logger.info(f"{LOG} order {order.id}: paid (Click payment {callback.click_trans_id}), provisioning queued")
        return callback.click_trans_id

    # ------------------------------------------------------------------ checks

    def __find_order(self, callback: ClickCallbackRequest) -> UserOrderModel:
        """Our order for `merchant_trans_id`; it must be a Click order. -5 otherwise."""
        try:
            uuid.UUID(callback.merchant_trans_id)
        except ValueError:
            raise ClickShopError(ClickShopCode.USER_DOES_NOT_EXIST,
                                 f"merchant_trans_id {callback.merchant_trans_id!r} is not an order id")
        order = self.__user_order_repo.get_by_id(callback.merchant_trans_id)
        if not order:
            raise ClickShopError(ClickShopCode.USER_DOES_NOT_EXIST, f"no order {callback.merchant_trans_id}")
        if order.payment_type != PaymentTypeEnum.CLICK:
            # A Click callback must never settle an order paid another way.
            raise ClickShopError(ClickShopCode.USER_DOES_NOT_EXIST,
                                 f"order {order.id} is a {order.payment_type} order, not Click")
        return order

    @staticmethod
    def __refuse_if_not_pending(order: UserOrderModel) -> None:
        if order.payment_status == OrderStatusEnum.SUCCESS:
            raise ClickShopError(ClickShopCode.ALREADY_PAID, f"order {order.id} is already paid")
        if order.payment_status != OrderStatusEnum.PENDING:
            raise ClickShopError(ClickShopCode.TRANSACTION_CANCELLED, f"order {order.id} is {order.payment_status}")

    @staticmethod
    def __check_amount(order: UserOrderModel, callback: ClickCallbackRequest) -> None:
        """Click's amount must equal the quote saved when the link was built ("139024" == "139024.00").

        Today's rate is deliberately not consulted. No stored quote -> refused (fail closed).
        """
        quote = read_order_data(order.bundle_data)
        if quote is None:
            raise ClickShopError(ClickShopCode.INCORRECT_AMOUNT, f"order {order.id} has no stored Click amount")
        if callback.amount_value != Decimal(quote.amount):
            raise ClickShopError(ClickShopCode.INCORRECT_AMOUNT,
                                 f"order {order.id}: Click amount {callback.amount}, stored {quote.amount} "
                                 f"{quote.currency} (rate {quote.usd_to_uzs_rate})")

    # ------------------------------------------------------------------ state changes

    def __cancel_on_click_error(self, order: UserOrderModel, callback: ClickCallbackRequest) -> None:
        """Click says the payment failed: a pending order becomes failed (conditional update)."""
        if order.payment_status != OrderStatusEnum.PENDING:
            logger.warning(f"{LOG} order {order.id} is {order.payment_status}; Click error {callback.error} "
                           f"changes nothing")
            return
        self.__user_order_repo.update_by(
            where={"id": order.id, "payment_status": OrderStatusEnum.PENDING},
            data={"payment_status": OrderStatusEnum.FAILURE, "order_status": OrderStatusEnum.FAILURE,
                  "callback_time": self.__now()})
        logger.info(f"{LOG} order {order.id}: marked failed after Click error {callback.error}")

    def __claim_for_provisioning(self, order: UserOrderModel) -> bool:
        """Atomically pending -> success. True only for the caller that won.

        `order_status` is left to BundleService, which sets it after provisioning.
        """
        now = self.__now()
        data = {"payment_status": OrderStatusEnum.SUCCESS, "payment_time": now, "callback_time": now}
        claimed = self.__user_order_repo.update_by(
            where={"id": order.id, "payment_status": OrderStatusEnum.PENDING}, data=data)
        if claimed:
            for field, value in data.items():
                setattr(order, field, value)
        return bool(claimed)

    # ------------------------------------------------------------------ provisioning

    def __schedule_provisioning(self, order: UserOrderModel) -> None:
        """Run provisioning after the reply, on the shared task executor (like Stripe and LinkAja).

        If the queue is full it runs on its own thread: a paid order is never left unprovisioned.
        """
        order_id = order.id

        def task():
            logger.info(f"{LOG} provisioning order {order_id} after Complete")
            return asyncio.run(self.provision(order))

        if not self.__task_executor.add_task(task):
            logger.error(f"{LOG} task executor queue is full; provisioning order {order_id} on a dedicated thread")
            threading.Thread(target=task, name="click-provision", daemon=True).start()

    async def provision(self, order: UserOrderModel):
        """Buy or top up through BundleService. The order is paid when this runs, so any
        failure is flagged for manual review (refund from merchant.click.uz)."""
        try:
            result = await self.__provision(order)
        except Exception as error:
            self.__refunds().flag_hub_failure_for_review(order=order, payment_type=PaymentTypeEnum.CLICK,
                                                         error=error)
            raise
        if isinstance(result, OrderFulfilmentFailedException):
            self.__refunds().flag_hub_failure_for_review(order=order, payment_type=PaymentTypeEnum.CLICK,
                                                         failure=result)
        return result

    async def __provision(self, order: UserOrderModel):
        bundle = self.__load_bundle(order)
        bundles = self.__bundles()
        if order.order_type == UserOrderType.ASSIGN:
            return await bundles.buy_bundle(user_order=order, bundle=bundle, user_id=order.user_id,
                                            payment_status=OrderStatusEnum.SUCCESS,
                                            payment_type=PaymentTypeEnum.CLICK)
        if order.order_type == UserOrderType.BUNDLE_TOP_UP:
            iccid = read_top_up_iccid(order.bundle_data)
            if not iccid:
                raise CustomException(code=400, name=ErrorMessages.REQUEST_FAILED,
                                      details=f"Click top-up order {order.id} has no stored iccid to top up")
            return await bundles.top_up_bundle(bundle=bundle, user_order=order, iccid=iccid,
                                               user_id=order.user_id, payment_status=OrderStatusEnum.SUCCESS,
                                               payment_type=PaymentTypeEnum.CLICK)
        raise CustomException(code=400, name=ErrorMessages.REQUEST_FAILED,
                              details=f"Unsupported order type {order.order_type} for a Click payment")

    # ------------------------------------------------------------------ helpers

    def __bundles(self):
        if self.__bundle_service is None:
            from app.services.bundle_service import BundleService
            self.__bundle_service = BundleService()
        return self.__bundle_service

    def __refunds(self) -> OrderRefundService:
        if self.__order_refund_service is None:
            self.__order_refund_service = OrderRefundService()
        return self.__order_refund_service

    @staticmethod
    def __load_bundle(order: UserOrderModel) -> BundleDTO:
        if not order.bundle_data:
            raise CustomException(code=400, name=ErrorMessages.REQUEST_FAILED,
                                  details=f"Order {order.id} has no stored bundle data to provision")
        return BundleDTO.model_validate_json(order.bundle_data)

    @staticmethod
    def __now() -> str:
        return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
