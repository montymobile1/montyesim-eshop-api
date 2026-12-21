"""Inbound LinkAja notify (Inform Payment, spec v1.1 §4.3) handling.

Deliberately a separate service and a separate route from the Stripe webhook
(`CallbackService.handle_payment_webhook` / `POST /callback/payment-webhook`).
Nothing here touches Stripe, and Stripe's handler is untouched by this file.

## Reserve-then-commit

The §3.1 flow diagram (p.7) shows LinkAja reserving the payment, informing us,
and committing it only after our acknowledgement. So the notify handler must
answer fast: it verifies the signature, parses and reconciles the body, claims
the order (pending -> success, atomically) and replies 2005600. Provisioning
the eSIM through `BundleService` is slow (eSIM Hub round-trips) and is run
AFTER the response, on the existing `TaskExecutor` queue - the same mechanism
the Stripe webhook uses.

## Fail-closed guarantee

`LinkAjaService.verify_callback` raises until LinkAja's notify public key is
configured, and raises on any signature that does not verify. Because
verification happens *before* anything else in `handle_callback`, an
unauthenticated request can never reach the order or `BundleService`. An
unauthenticated provisioning webhook would let anyone mint free eSIMs.

## Idempotency

The duplicate guard is the conditional UPDATE `payment_status = pending ->
success`: of N deliveries of the same notify exactly one claims the row and
schedules provisioning; the others are acknowledged with the same 2005600 so
LinkAja stops retrying.

## Reconciliation

LinkAja does not retry a notify. `reconcile_from_status` is the entry point
for the reconciliation job (`LinkAjaReconciliationService`): it applies a
status inquiry answer to a pending order through the same atomic claim, so a
notify and the job can never both provision the same order.

## approvalCode

LinkAja's `approvalCode` is required to request a refund (§4.5). It is stored
on the order under `bundle_data.linkaja_payment` (see `order_data.py`): by the
claim when the notify or inquiry carries it, and otherwise by the first later
notify or inquiry that does (`record_approval_code`). Once set it is never
overwritten.

## Response contract

The notify route answers in LinkAja's format, not our API envelope: on success
exactly `{"responseCode":"2005600","responseMessage":"Successful",
"approvalCode":"<echoed>"}` (p.15-16); on failure the §5.2 code for service 56
(e.g. 4015600 invalid signature, 4045601 unknown order).
"""

import asyncio
import json
import threading
from datetime import datetime
from decimal import Decimal
from typing import Callable, Optional, Tuple

from fastapi import Request
from fastapi.responses import JSONResponse
from loguru import logger
from starlette.concurrency import run_in_threadpool

from app.config.constants import ErrorMessages
from app.config.db import OrderStatusEnum, PaymentTypeEnum, UserOrderType
from app.exceptions import CustomException, OrderFulfilmentFailedException
from app.models.user import UserOrderModel
from app.repo import UserOrderRepo
from app.schemas.home import BundleDTO
from app.services.bundle_service import BundleService
from app.services.order_refund_service import OrderRefundService
from app.services.integration.link_aja import (
    NON_FINAL_STATUSES,
    NOTIFY_SUCCESS_CODE,
    NOTIFY_SUCCESS_MESSAGE,
    LinkAjaCallbackInvalidException,
    LinkAjaCallbackResult,
    LinkAjaCallbackVerificationException,
    LinkAjaException,
    LinkAjaNotifyAck,
    LinkAjaOrderNotFoundException,
    LinkAjaProviderException,
    LinkAjaPaymentStatus,
    LinkAjaService,
    LinkAjaStatusResult,
    is_provisioning_status,
    read_order_data,
    read_top_up_iccid,
    tenant_guid_from_query,
    with_approval_code,
)
from app.services.task_executor import TaskExecutor
from app.tenancy import (TenantConfig, TenantNotFoundError, bind_current_tenant, get_tenant_provider, is_env_mode,
                         resolve_tenant_for_callback, tenant_resource, tenant_scope)


def notify_success_body(approval_code: str) -> dict:
    """Exactly what LinkAja expects back (p.15-16), key order included."""
    return {"responseCode": NOTIFY_SUCCESS_CODE, "responseMessage": NOTIFY_SUCCESS_MESSAGE,
            "approvalCode": approval_code}


def notify_error_response(exc: Exception) -> JSONResponse:
    """Translate a failure into LinkAja's SNAP error shape (§5.2).

    Our API envelope is never used on this route: LinkAja parses responseCode.
    Details are deliberately not echoed to the caller.
    """
    if isinstance(exc, LinkAjaException):
        status, code, message = exc.code, exc.snap_response_code, exc.snap_response_message
    else:
        status, code, message = 500, "5005600", "General Error"
    return JSONResponse(status_code=status, content={"responseCode": code, "responseMessage": message})


def notify_tenant(query_string: str, raw_body: bytes) -> Optional[TenantConfig]:
    """Multi-tenant mode: the tenant an inbound notify belongs to, or None.

    Nothing found here is trusted: it only selects which tenant's LinkAja public
    key must then verify the signature (a notify pointing at another tenant
    fails verification).

    1. `tenant_guid` in the query string: added to urlParams[0].url at payment
       creation (with_tenant_guid). LinkAja calls that URL as given.
    2. Otherwise `merchantId` of the body (mandatory in the notify, spec 4.3):
       the single live tenant whose LINKAJA_MERCHANT_ID matches. Covers a notify
       sent to the fixed /bi/applink/v1.0/debit/notify path without our query.
    """
    tenant_guid = tenant_guid_from_query(query_string)
    if tenant_guid:
        try:
            return resolve_tenant_for_callback(tenant_guid=tenant_guid)
        except TenantNotFoundError:
            logger.warning(f"[LinkAja] notify for unknown tenant {tenant_guid}")
            return None
    try:
        payload = json.loads(raw_body or b"{}")
    except ValueError:
        return None
    merchant_id = payload.get("merchantId") if isinstance(payload, dict) else None
    if not isinstance(merchant_id, str) or not merchant_id.strip():
        logger.warning("[LinkAja] notify without tenant_guid or merchantId")
        return None
    merchant_id = merchant_id.strip()
    matches = [t for t in get_tenant_provider().list_live()
               if (t.setting("LINKAJA_MERCHANT_ID") or "").strip() == merchant_id]
    if len(matches) != 1:
        logger.warning(f"[LinkAja] notify for merchantId {merchant_id}: {len(matches)} matching tenant(s)")
        return None
    return matches[0]


def tenant_callback_service() -> "LinkAjaCallbackService":
    """Multi-tenant mode: the current tenant's callback service, built inside its scope once per tenant
    (its repos and services are that tenant's). NoTenantError when no tenant is set."""
    return tenant_resource("link_aja_callback_service", lambda tenant: LinkAjaCallbackService(
        link_aja_service=LinkAjaService(), user_order_repo=UserOrderRepo(), bundle_service=BundleService(),
        task_executor=TaskExecutor()))


class LinkAjaCallbackService:
    """Turns an authenticated LinkAja notify into (at most one) provisioning."""

    def __init__(self, link_aja_service: LinkAjaService = None,
                 user_order_repo: UserOrderRepo = None,
                 bundle_service: BundleService = None,
                 task_executor: Optional[TaskExecutor] = None,
                 order_refund_service: Optional[OrderRefundService] = None):
        # Multi-tenant mode: an instance built without dependencies (the routes' singleton, created outside any
        # tenant) holds none of its own; its entry points (handle_callback, settle_on_return, top_up_return,
        # settle_by_inquiry) run on the current tenant's instance (tenant_callback_service).
        self.__shared = (not is_env_mode() and link_aja_service is None and user_order_repo is None
                         and bundle_service is None and task_executor is None and order_refund_service is None)
        if self.__shared:
            self.__order_refund_service = None
            return
        # Lazily defaulted so constructing this never requires LinkAja config.
        self.__link_aja_service = link_aja_service or LinkAjaService()
        self.__user_order_repo = user_order_repo or UserOrderRepo()
        self.__bundle_service = bundle_service or BundleService()
        self.__task_executor = task_executor or TaskExecutor()
        self.__order_refund_service = order_refund_service  # created on first failure

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    async def handle_callback(self, request: Request) -> JSONResponse:
        """Authenticate, reconcile and acknowledge an inbound LinkAja notify.

        Verification comes first and is not optional - see the module docstring.
        Every outcome is rendered in LinkAja's response format.

        Multi-tenant mode: the tenant is found first (notify_tenant), and the
        notify is verified and handled inside tenant_scope, so it is checked
        with that tenant's LinkAja public key and touches only its orders.
        """
        if is_env_mode():
            return await self.__handle_callback(request)
        raw_body = await request.body()  # cached by Starlette: read again below
        tenant = await run_in_threadpool(notify_tenant, request.url.query or "", raw_body)
        if tenant is None:
            return notify_error_response(LinkAjaCallbackVerificationException(
                details="LinkAja notify names no known tenant"))
        with tenant_scope(tenant):
            target = await run_in_threadpool(tenant_callback_service) if self.__shared else self
            return await target.__handle_callback(request)

    async def __handle_callback(self, request: Request) -> JSONResponse:
        raw_body = await request.body()
        headers = dict(request.headers)
        path = request.url.path
        # The query string (?order_id=..., see return_url.py) only matters for
        # the signature's EndpointUrl. The order is always taken from the
        # signed body (originalPartnerReferenceNo), never from the query.
        query = request.url.query or ""

        logger.info(f"[LinkAja] notify received on {path} ({len(raw_body)} bytes)")

        try:
            # Fails closed: nothing below this line runs for an unauthenticated request.
            result = self.__link_aja_service.verify_callback(raw_body=raw_body, headers=headers,
                                                             request_path=path, query_string=query,
                                                             request_url=str(request.url))
            ack = await self.process_verified_callback(result)
        except (LinkAjaException, CustomException) as exc:
            logger.error(f"[LinkAja] notify rejected: {exc.name}: {exc.details}")
            return notify_error_response(exc)

        return JSONResponse(status_code=200, content=notify_success_body(ack.approval_code))

    # ------------------------------------------------------------------
    # Post-verification pipeline
    # ------------------------------------------------------------------

    async def process_verified_callback(self, result: LinkAjaCallbackResult) -> LinkAjaNotifyAck:
        """Resolve the order, enforce idempotency, reconcile the amount, claim
        the order and schedule provisioning if - and only if - the payment is
        verified successful. Returns what to acknowledge with."""

        # 1. Never trust an unverified result, even internally.
        if not result.verified:
            logger.error(f"[LinkAja] refusing unverified callback for order {result.merchant_order_id}")
            raise LinkAjaCallbackVerificationException(
                details="LinkAja callback was not verified; refusing to process")

        order = self.__resolve_order(result)
        approval_code = result.approval_code or ""

        # 2. Idempotency fast path: already-successful payment, nothing to do.
        #    Acknowledged identically so LinkAja stops retrying.
        if order.payment_status == OrderStatusEnum.SUCCESS:
            logger.info(f"[LinkAja] duplicate notify for order {order.id}: payment already "
                        f"successful, not provisioning again")
            self.record_approval_code(order, approval_code)
            return LinkAjaNotifyAck(approval_code=approval_code)

        # 3. Only a verified SUCCESS may provision. Everything else - PENDING,
        #    NOT_FOUND, UNKNOWN, FAILED, REFUNDED, ... - records state and stops.
        if not is_provisioning_status(result.status):
            self.__record_non_success(order=order, status=result.status)
            return LinkAjaNotifyAck(approval_code=approval_code)

        # 4. The amount LinkAja collected must be the amount we asked for.
        self.__reconcile_amount(order=order, result=result)

        # 5. Atomically claim the order. This is the real duplicate guard: the
        #    UPDATE ... WHERE payment_status = 'pending' is atomic in Postgres,
        #    so of two concurrent success notifies exactly one matches a row.
        if not self.__claim_for_provisioning(order=order, provider_reference=result.provider_reference,
                                             approval_code=approval_code):
            logger.info(f"[LinkAja] concurrent duplicate notify for order {order.id}: "
                        f"another notify already claimed it")
            # The winner may have been an inquiry without an approval code; re-read so a
            # code it did store is never overwritten.
            claimed_order = self.__user_order_repo.get_by_id(order.id)
            if claimed_order and claimed_order.payment_status != OrderStatusEnum.SUCCESS:
                # Not a duplicate: e.g. the order was canceled as expired and the
                # customer paid anyway. Paid but not provisioned.
                logger.error(f"[LinkAja] success notify for order {order.id} whose payment_status is "
                             f"{claimed_order.payment_status}: paid but not provisioned, needs manual review")
            elif claimed_order:
                self.record_approval_code(claimed_order, approval_code)
            return LinkAjaNotifyAck(approval_code=approval_code)

        # 6. Provision AFTER the response: LinkAja commits the payment on our
        #    acknowledgement (p.7), so the slow eSIM Hub work must not delay it.
        self.__schedule_provisioning(order=order)
        return LinkAjaNotifyAck(approval_code=approval_code, provisioning_scheduled=True)

    async def reconcile_from_status(self, order: UserOrderModel, status: LinkAjaStatusResult) -> bool:
        """Apply a status inquiry answer (spec §4.4) to a pending LinkAja order.

        Used by the reconciliation job, because LinkAja does not retry a
        notify. The inquiry is our own authenticated call to LinkAja, keyed by
        our order id. It carries no amount, so instead of comparing amounts the
        order must hold the IDR quote stored when the payment was created: that
        quote is what LinkAja was asked to collect. Provisioning goes through
        the same atomic pending -> success claim as the notify, so whichever of
        the two runs second does nothing.

        Returns True when this call claimed the order and scheduled provisioning.
        """
        if order.payment_type != PaymentTypeEnum.LINK_AJA or order.payment_status != OrderStatusEnum.PENDING:
            return False

        if (status.provider_reference and order.payment_intent_code
                and status.provider_reference != order.payment_intent_code):
            logger.error(f"[LinkAja] reconciliation: provider reference mismatch for order {order.id}; "
                         f"leaving it pending")
            return False

        if not is_provisioning_status(status.status):
            if status.status in NON_FINAL_STATUSES or status.status == LinkAjaPaymentStatus.REFUNDED:
                return False
            logger.info(f"[LinkAja] reconciliation: order {order.id} is {status.status}; recording failure")
            # Guarded on pending so a success claimed in the meantime is never overwritten.
            self.__user_order_repo.update_by(
                where={"id": order.id, "payment_status": OrderStatusEnum.PENDING},
                data={"payment_status": OrderStatusEnum.FAILURE,
                      "order_status": OrderStatusEnum.FAILURE,
                      "callback_time": self.__now()})
            return False

        if read_order_data(order.bundle_data) is None:
            logger.error(f"[LinkAja] reconciliation: order {order.id} is paid per LinkAja but has no stored "
                         f"LinkAja amount; not provisioning, needs manual review")
            return False

        if not self.__claim_for_provisioning(order=order, provider_reference=status.provider_reference,
                                             approval_code=status.approval_code):
            logger.info(f"[LinkAja] reconciliation: order {order.id} was already claimed")
            return False

        logger.info(f"[LinkAja] reconciliation: order {order.id} paid per status inquiry; provisioning")
        self.__schedule_provisioning(order=order)
        return True

    def expire_unpaid_from_status(self, order: UserOrderModel, status: LinkAjaStatusResult) -> bool:
        """Cancel a pending LinkAja order that LinkAja explicitly reports as not found (07).

        For the reconciliation job, once the order is well past the payment URL's lifetime:
        the customer never paid, and without this the order would be polled until it
        leaves the job's age window and then stay pending forever. Only NOT_FOUND
        qualifies; pending, unknown or a failed inquiry keep the order pending. Guarded on
        `payment_status = pending`, so a success claimed in the meantime is never
        overwritten. Returns True when the order was canceled.
        """
        if order.payment_type != PaymentTypeEnum.LINK_AJA or order.payment_status != OrderStatusEnum.PENDING:
            return False
        if status.status != LinkAjaPaymentStatus.NOT_FOUND:
            return False
        updated = self.__user_order_repo.update_by(
            where={"id": order.id, "payment_status": OrderStatusEnum.PENDING},
            data={"payment_status": OrderStatusEnum.CANCELED,
                  "order_status": OrderStatusEnum.CANCELED,
                  "callback_time": self.__now()})
        if updated:
            logger.info(f"[LinkAja] reconciliation: order {order.id} was never paid and its payment has "
                        f"expired; canceled")
        return bool(updated)

    async def settle_on_return(self, order_id: str) -> bool:
        """One bounded Inquiry Status for a pending LinkAja order whose customer just came back.

        The customer usually returns before the reconciliation job's next run, and the
        frontend then sees the order unpaid. So the GET return asks LinkAja once, with
        `LINKAJA_RETURN_INQUIRY_TIMEOUT_SECONDS` (default 5) as the limit, before redirecting.

        Only an explicit success (00) does anything, and it goes through
        `reconcile_from_status`: the same atomic pending -> success claim as the notify and
        the job, so the three can never provision the same order twice. Any other answer,
        a timeout or an error changes nothing; the job still covers the order later.
        Never raises: the caller redirects whatever happens.

        Returns True when this call claimed the order and scheduled provisioning.
        """
        if self.__shared:
            try:
                target = tenant_callback_service()
            except Exception as exc:  # e.g. no tenant set: nothing to settle, the caller still redirects
                logger.warning(f"[LinkAja] return inquiry for order {order_id} skipped ({type(exc).__name__})")
                return False
            return await target.settle_on_return(order_id)
        config = self.__link_aja_service.config
        if not config.enabled or not config.return_inquiry_enabled:
            return False
        try:
            order = self.__user_order_repo.get_by_id(order_id)
        except Exception as exc:
            logger.warning(f"[LinkAja] return inquiry: order {order_id} could not be read ({type(exc).__name__})")
            return False
        if not order:
            return False
        return await self.settle_by_inquiry(order, timeout=config.return_inquiry_timeout, source="return inquiry")

    def top_up_return(self, order_id: str) -> Tuple[bool, Optional[str]]:
        """`(is_top_up, iccid)` for the GET return redirect.

        Only a LinkAja bundle top-up counts as a top-up here; `iccid` is the one
        stored on the order when it was created (None when absent or unreadable).
        Read after `settle_on_return`, so it reflects the order as it is now.
        May raise if the order cannot be read: the caller falls back to the
        default return page.
        """
        if self.__shared:
            return tenant_callback_service().top_up_return(order_id)
        order = self.__user_order_repo.get_by_id(order_id)
        if (not order or order.payment_type != PaymentTypeEnum.LINK_AJA
                or order.order_type != UserOrderType.BUNDLE_TOP_UP):
            return False, None
        return True, read_top_up_iccid(order.bundle_data)

    async def settle_by_inquiry(self, order: UserOrderModel, timeout: float, source: str) -> bool:
        """One Inquiry Status, at most `timeout` seconds, for a pending LinkAja order.

        Only an explicit success (00) changes anything, through `reconcile_from_status` (the
        reconciliation job's atomic claim + async provisioning). Any other answer, a timeout or
        an error leaves the order as it is. Never raises. True when this call claimed the order.
        """
        if self.__shared:
            try:
                target = tenant_callback_service()
            except Exception as exc:
                logger.warning(f"[LinkAja] {source} for order {order.id} skipped ({type(exc).__name__})")
                return False
            return await target.settle_by_inquiry(order, timeout=timeout, source=source)
        order_id = order.id
        if (order.payment_type != PaymentTypeEnum.LINK_AJA or order.payment_status != OrderStatusEnum.PENDING
                or read_order_data(order.bundle_data) is None):
            return False
        try:
            status = await asyncio.wait_for(self.__link_aja_service.get_payment_status(order_id), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(f"[LinkAja] {source} for order {order_id} timed out after {timeout}s; "
                           f"reconciliation will retry")
            return False
        except Exception as exc:
            logger.warning(f"[LinkAja] {source} for order {order_id} failed ({type(exc).__name__}); "
                           f"reconciliation will retry")
            return False

        if not is_provisioning_status(status.status):
            logger.info(f"[LinkAja] {source}: order {order_id} is {status.status}; leaving it pending")
            return False
        try:
            claimed = await self.reconcile_from_status(order, status)
        except Exception as exc:
            logger.error(f"[LinkAja] {source}: settling order {order_id} failed ({type(exc).__name__})")
            return False
        if claimed:
            logger.info(f"[LinkAja] {source}: order {order_id} paid; provisioning scheduled")
        return claimed

    def record_approval_code(self, order: UserOrderModel, approval_code: Optional[str]) -> bool:
        """Store LinkAja's approvalCode on an already-successful order that has none yet.

        Only `bundle_data` is written, guarded on `payment_status = success`, so this can
        never change payment state. Returns True when the code was written.
        """
        bundle_data = self.__bundle_data_with_approval_code(order, approval_code)
        if bundle_data is None:
            return False
        updated = self.__user_order_repo.update_by(
            where={"id": order.id, "payment_status": OrderStatusEnum.SUCCESS},
            data={"bundle_data": bundle_data})
        if updated:
            order.bundle_data = bundle_data
            logger.info(f"[LinkAja] recorded approvalCode for order {order.id}")
        return bool(updated)

    def record_approval_code_from_status(self, order: UserOrderModel, status: LinkAjaStatusResult) -> bool:
        """Apply the approvalCode of a status inquiry answer to a successful order.

        The inquiry must report the order paid and, when both are known, name the same
        LinkAja transaction as the one stored on the order.
        """
        if order.payment_type != PaymentTypeEnum.LINK_AJA or order.payment_status != OrderStatusEnum.SUCCESS:
            return False
        if not is_provisioning_status(status.status):
            return False
        if (status.provider_reference and order.payment_intent_code
                and status.provider_reference != order.payment_intent_code):
            logger.error(f"[LinkAja] approvalCode inquiry: provider reference mismatch for order {order.id}")
            return False
        return self.record_approval_code(order, status.approval_code)

    async def ensure_approval_code(self, order: UserOrderModel) -> str:
        """The order's approvalCode, asking LinkAja for it when it is not stored yet.

        For the refund flow (§4.5 requires it): raises rather than returning an empty
        code, so a refund is never sent without one.
        """
        quote = read_order_data(order.bundle_data)
        if quote and quote.approval_code:
            return quote.approval_code
        status = await self.__link_aja_service.get_payment_status(order.id)
        if self.record_approval_code_from_status(order, status):
            return read_order_data(order.bundle_data).approval_code
        raise LinkAjaProviderException(
            details=f"No LinkAja approvalCode is available for order {order.id}")

    # ------------------------------------------------------------------
    # Steps
    # ------------------------------------------------------------------

    def __resolve_order(self, result: LinkAjaCallbackResult) -> UserOrderModel:
        """Look the order up by our own reference and sanity-check it."""
        order = self.__user_order_repo.get_by_id(result.merchant_order_id)
        if not order:
            logger.error(f"[LinkAja] callback referenced unknown order {result.merchant_order_id}")
            raise LinkAjaOrderNotFoundException(
                details=f"No order found for LinkAja callback reference {result.merchant_order_id}")

        # Guard against a callback being applied to an order paid for by another
        # provider - that would let a LinkAja callback settle a Stripe order.
        if order.payment_type != PaymentTypeEnum.LINK_AJA:
            logger.error(f"[LinkAja] callback for order {order.id} whose payment_type is "
                         f"{order.payment_type}, not LinkAja")
            raise LinkAjaOrderNotFoundException(
                details=f"Order {order.id} was not paid with LinkAja")

        # If we stored a provider reference at creation time, it must match.
        if (result.provider_reference and order.payment_intent_code
                and result.provider_reference != order.payment_intent_code):
            logger.error(f"[LinkAja] provider reference mismatch for order {order.id}")
            raise LinkAjaOrderNotFoundException(
                details=f"LinkAja transaction reference does not match order {order.id}")

        return order

    @staticmethod
    def __reconcile_amount(order: UserOrderModel, result: LinkAjaCallbackResult) -> None:
        """The notified amount must equal the IDR amount stored on the order
        when the payment was created ("6000" == "6000.00").

        The stored quote is the only reference: the current
        LINKAJA_USD_TO_IDR_RATE is deliberately not consulted, so a rate change
        between creation and notify changes nothing. An order without a stored
        quote (or a notify without an amount) cannot be reconciled and is
        rejected - fail closed.
        """
        if result.amount is None:
            raise LinkAjaCallbackInvalidException(
                details=f"LinkAja notify for order {order.id} carries no amount to reconcile",
                snap_response_code="4005602", snap_response_message="Invalid Mandatory Field amount.value")
        quote = read_order_data(order.bundle_data)
        if quote is None:
            logger.error(f"[LinkAja] order {order.id} has no stored LinkAja amount; cannot reconcile the notify")
            raise LinkAjaCallbackInvalidException(
                details=f"Order {order.id} has no stored LinkAja amount to reconcile against",
                snap_response_code="4045613", snap_response_message="Invalid Amount")
        expected = Decimal(quote.amount)
        if result.amount != expected or (result.currency or "") != quote.currency:
            logger.error(f"[LinkAja] amount mismatch for order {order.id}: notified {result.amount} "
                         f"{result.currency}, stored {quote.amount} {quote.currency} "
                         f"(rate at creation {quote.usd_to_idr_rate})")
            raise LinkAjaCallbackInvalidException(
                details=f"LinkAja notify amount does not match order {order.id}",
                snap_response_code="4045613", snap_response_message="Invalid Amount")

    def __record_non_success(self, order: UserOrderModel, status: LinkAjaPaymentStatus) -> None:
        """Persist a non-provisioning outcome.

        Non-final statuses (pending / not found / unknown) leave the order
        pending: "not found" is simply "not paid yet" (spec §5.4), and an
        unmapped status means our map is incomplete, not that the payment
        failed. Failed / canceled / expired become failures. Refunded is logged
        and left alone: a refund of a pending order changes nothing here.
        """
        logger.info(f"[LinkAja] order {order.id} callback status {status}: not provisioning")

        if status in NON_FINAL_STATUSES:
            if status == LinkAjaPaymentStatus.UNKNOWN:
                logger.error(f"[LinkAja] unmapped provider status for order {order.id}; the "
                             f"provider->internal status map is incomplete. Leaving order pending")
            return

        if status == LinkAjaPaymentStatus.REFUNDED:
            logger.warning(f"[LinkAja] order {order.id} reported refunded while not successful; "
                           f"leaving it unchanged")
            return

        self.__user_order_repo.update_by(
            where={"id": order.id},
            data={"payment_status": OrderStatusEnum.FAILURE,
                  "order_status": OrderStatusEnum.FAILURE,
                  "callback_time": self.__now()})

    def __claim_for_provisioning(self, order: UserOrderModel, provider_reference: Optional[str],
                                 approval_code: Optional[str] = None) -> bool:
        """Atomically transition payment_status pending -> success.

        Returns True for the caller that won the claim, False for duplicates.
        `order_status` is deliberately left alone: `BundleService.buy_bundle`
        owns it, and setting it here would mask a provisioning failure.
        The approvalCode, when known, is stored in the same conditional UPDATE.
        """
        now = self.__now()
        data = {
            "payment_status": OrderStatusEnum.SUCCESS,
            "payment_time": now,
            "callback_time": now,
        }
        if provider_reference and not order.payment_intent_code:
            data["payment_intent_code"] = provider_reference
        bundle_data = self.__bundle_data_with_approval_code(order, approval_code)
        if bundle_data is not None:
            data["bundle_data"] = bundle_data

        claimed = self.__user_order_repo.update_by(
            where={"id": order.id, "payment_status": OrderStatusEnum.PENDING},
            data=data)

        if claimed:
            # Keep the in-memory model consistent with what we just persisted.
            # BundleService no longer writes these columns back for a LinkAja order
            # (CLAIM_OWNED_ORDER_FIELDS), but it reads the model for emails.
            for field, value in data.items():
                setattr(order, field, value)
        return bool(claimed)

    def __schedule_provisioning(self, order: UserOrderModel) -> None:
        """Queue provisioning on the shared task executor, exactly like the
        Stripe webhook does, so the 2005600 goes out first.

        The executor runs tasks on worker threads without an event loop, hence
        `asyncio.run`. If the queue is full the task is run on a dedicated
        thread instead: the order is already claimed as paid, and a paid order
        must never be left unprovisioned because of back-pressure.
        """
        order_id = order.id

        def task():
            logger.info(f"[LinkAja] provisioning order {order_id} after acknowledgement")
            return asyncio.run(self.provision(order))

        if not self.__task_executor.add_task(task):
            logger.error(f"[LinkAja] task executor queue is full; provisioning order {order_id} "
                         f"on a dedicated thread")
            self.__run_detached(task)

    def __refunds(self) -> OrderRefundService:
        if self.__order_refund_service is None and not is_env_mode():
            # This service may be shared by every tenant: the refund service (its repos) is the current tenant's.
            return tenant_resource("order_refund_service", lambda tenant: OrderRefundService())
        if self.__order_refund_service is None:
            self.__order_refund_service = OrderRefundService()
        return self.__order_refund_service

    @staticmethod
    def __run_detached(task: Callable[[], object]) -> None:
        # A new thread does not inherit the tenant: run the task for the tenant current now.
        threading.Thread(target=bind_current_tenant(task), name="linkaja-provision", daemon=True).start()

    async def provision(self, order: UserOrderModel):
        """Route to the existing provisioning layer. No eSIM logic lives here.

        Public so the background task (and tests) can run exactly what the
        notify scheduled; it is never reachable from the network directly.

        The order is paid when this runs: any failure (raised or returned) is flagged for
        manual review, since there is no automatic LinkAja refund yet. Results pass through as is.
        """
        try:
            result = await self.__provision(order)
        except Exception as error:
            self.__refunds().flag_hub_failure_for_review(order=order, payment_type=PaymentTypeEnum.LINK_AJA,
                                                         error=error)
            raise
        if isinstance(result, OrderFulfilmentFailedException):
            self.__refunds().flag_hub_failure_for_review(order=order, payment_type=PaymentTypeEnum.LINK_AJA,
                                                         failure=result)
        return result

    async def __provision(self, order: UserOrderModel):
        bundle = self.__load_bundle(order)

        if order.order_type == UserOrderType.ASSIGN:
            logger.info(f"[LinkAja] provisioning assign order {order.id}")
            return await self.__bundle_service.buy_bundle(
                user_order=order, bundle=bundle, user_id=order.user_id,
                payment_status=OrderStatusEnum.SUCCESS,
                payment_type=PaymentTypeEnum.LINK_AJA)

        if order.order_type == UserOrderType.BUNDLE_TOP_UP:
            # The iccid was stored on the order with the quote, before LinkAja was
            # called (`embed_top_up_iccid`). Without it the top-up cannot be
            # addressed: fail loudly (flagged for review by `provision`) rather
            # than top up the wrong eSIM.
            iccid = read_top_up_iccid(order.bundle_data)
            if not iccid:
                logger.error(f"[LinkAja] top-up order {order.id} is paid but has no stored iccid; "
                             f"not provisioning, needs manual review")
                raise CustomException(
                    code=400, name=ErrorMessages.REQUEST_FAILED,
                    details=f"LinkAja top-up order {order.id} has no stored iccid to top up")
            logger.info(f"[LinkAja] provisioning top-up order {order.id}")
            return await self.__bundle_service.top_up_bundle(
                bundle=bundle, user_order=order, iccid=iccid, user_id=order.user_id,
                payment_status=OrderStatusEnum.SUCCESS,
                payment_type=PaymentTypeEnum.LINK_AJA)

        logger.error(f"[LinkAja] order {order.id} has unsupported order_type {order.order_type}")
        raise CustomException(
            code=400, name=ErrorMessages.REQUEST_FAILED,
            details=f"Unsupported order type {order.order_type} for a LinkAja callback")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def __load_bundle(order: UserOrderModel) -> BundleDTO:
        """Rehydrate the bundle snapshot stored on the order at creation time."""
        if not order.bundle_data:
            raise CustomException(
                code=400, name=ErrorMessages.REQUEST_FAILED,
                details=f"Order {order.id} has no stored bundle data to provision")
        return BundleDTO.model_validate_json(order.bundle_data)

    @staticmethod
    def __bundle_data_with_approval_code(order: UserOrderModel, approval_code: Optional[str]) -> Optional[str]:
        """`order.bundle_data` with the approvalCode added, or None when there is nothing to
        write: no code, no stored quote, or a code already stored (never overwritten)."""
        if not approval_code:
            return None
        quote = read_order_data(order.bundle_data)
        if quote is None:
            return None
        if quote.approval_code:
            if quote.approval_code != approval_code:
                logger.warning(f"[LinkAja] order {order.id} already has a different approvalCode; "
                               f"keeping the stored one")
            return None
        return with_approval_code(order.bundle_data, approval_code)

    @staticmethod
    def __now() -> str:
        return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
