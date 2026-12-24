from typing import Optional

from fastapi import APIRouter, Request
from fastapi.params import Query
from loguru import logger
from starlette.responses import JSONResponse, RedirectResponse

from app.schemas.response import ResponseHelper
from app.services.callback_service import CallbackService
from app.services.integration.link_aja import (LinkAjaConfig, frontend_return_url, frontend_top_up_return_url,
                                               is_link_aja_enabled, valid_order_id)
from app.services.link_aja_callback_service import LinkAjaCallbackService

router = APIRouter()

service = CallbackService()

# Constructed lazily rather than at import: on the overwhelming majority of
# deployments LinkAja is disabled, and building the provisioning collaborators
# for a route that will only ever reject requests is pure waste.
__link_aja_service: LinkAjaCallbackService | None = None


def get_link_aja_callback_service() -> LinkAjaCallbackService:
    global __link_aja_service
    if __link_aja_service is None:
        __link_aja_service = LinkAjaCallbackService()
    return __link_aja_service


@router.post("/payment-webhook")
async def payment_webhook(request: Request):
    await service.handle_payment_webhook(request)


@router.post("/linkaja")
async def link_aja_callback(request: Request):
    """LinkAja Inform Payment (notify) callback.

    Deliberately separate from `/payment-webhook`, which belongs to Stripe.

    Answers in LinkAja's own SNAP format (2005600 + approvalCode on success),
    not the API envelope. Fails closed: until LinkAja's notify public key is
    configured every request is rejected and no provisioning occurs.
    """
    return await get_link_aja_callback_service().handle_callback(request)


@router.get("/linkaja", include_in_schema=False)
async def link_aja_return(order_id: Optional[str] = Query(default=None)):
    """LinkAja sends the customer back to the urlParams URL (the same URL as
    the notify, opened as a GET), then this redirects to
    LINKAJA_FRONTEND_RETURN_URL, or for a LinkAja top-up to
    LINKAJA_FRONTEND_TOPUP_RETURN_URL (the eSIM page) when that is set.

    The customer usually arrives before the reconciliation job has run, so for
    a pending LinkAja order this first asks LinkAja for the status once (short
    timeout). The query string is not trusted for state: only LinkAja's own
    00 answer, via the same atomic claim as the job, marks the order paid.
    Whatever happens, the customer is redirected.
    """
    order_id = valid_order_id(order_id)
    if order_id and is_link_aja_enabled():
        try:
            await get_link_aja_callback_service().settle_on_return(order_id)
        except Exception as exc:  # the redirect must never depend on the inquiry
            logger.error(f"[LinkAja] return inquiry for order {order_id} could not run: {type(exc).__name__}")
    config = LinkAjaConfig.from_env()
    target = _top_up_return_target(config, order_id) or frontend_return_url(config.frontend_return_url, order_id)
    if not target:
        logger.warning("[LinkAja] return redirect not possible: LINKAJA_FRONTEND_RETURN_URL is not set "
                       "or is not an http(s) URL")
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    logger.info(f"[LinkAja] customer returned (order_id={order_id or 'missing or invalid'})")
    return RedirectResponse(url=target, status_code=302, headers={"Cache-Control": "no-store"})


def _top_up_return_target(config: LinkAjaConfig, order_id: Optional[str]) -> Optional[str]:
    """The eSIM page for a LinkAja top-up ("/esim/{iccid}", or "/esim" without a
    stored iccid), or None to use the default return page.

    Nothing is read unless LINKAJA_FRONTEND_TOPUP_RETURN_URL is set and the
    order id is valid, so deployments without it behave exactly as before. Any
    failure reading the order falls back to the default page.
    """
    if not order_id or not config.frontend_top_up_return_url:
        return None
    try:
        is_top_up, iccid = get_link_aja_callback_service().top_up_return(order_id)
    except Exception as exc:  # the redirect must never depend on this lookup
        logger.error(f"[LinkAja] return: order {order_id} could not be read for the top-up page: "
                     f"{type(exc).__name__}")
        return None
    if not is_top_up:
        return None
    if not iccid:
        logger.warning(f"[LinkAja] return: top-up order {order_id} has no stored iccid, sending to the eSIM list")
    return frontend_top_up_return_url(config.frontend_top_up_return_url, iccid, order_id)


# LinkAja's spec names the notify URI "…/bi/applink/v1.0/debit/notify" (v1.1
# §4.3). This router is mounted at the application root, with no /api/v1
# prefix, so that exact path is served by the same handler as /callback/linkaja.
link_aja_notify_router = APIRouter()


@link_aja_notify_router.post("/bi/applink/v1.0/debit/notify")
async def link_aja_notify(request: Request):
    """Alias of `POST /api/v1/callback/linkaja` at the spec's own path."""
    return await get_link_aja_callback_service().handle_callback(request)


# Click Shop API callbacks. Built lazily like LinkAja's: most deployments never use Click.
__click_service = None


def get_click_callback_service():
    global __click_service
    if __click_service is None:
        from app.services.click_callback_service import ClickCallbackService
        __click_service = ClickCallbackService()
    return __click_service


@router.post("/click/prepare")
async def click_prepare(request: Request):
    """Click Prepare (action=0): "may I charge this order?". Set as the Prepare URL in merchant.click.uz.

    Answers in Click's format (always HTTP 200, `error` 0 or a negative code), not the API
    envelope. Fails closed: while Click is disabled or has no Secret Key, every request gets -1.
    """
    return await get_click_callback_service().handle_prepare(request)


@router.post("/click/complete")
async def click_complete(request: Request):
    """Click Complete (action=1): "I charged, finalize the order". Set as the Complete URL.

    Marks the order paid once (duplicates get -4) and provisions the eSIM after the reply.
    """
    return await get_click_callback_service().handle_complete(request)


@router.post("/payment-webhook-fake")
async def payment_webhook(request: Request):
    await service.handle_payment_webhook_fake(request)


@router.post("/plan_status_callback")
async def consumption_limit(request: Request):
    await service.handle_plan_event_callback(callback_request=request)
    return ResponseHelper.success_response()


@router.post("/bundle/sync-all")
def bundle_sync_all(request: Request, page_index=Query(default=1, description="Page Index")):
    return service.handle_sync_all_bundles(page_index=page_index)


@router.post("/bundle/sync-one")
async def bundle_sync_all(request: Request):
    return await service.handle_sync_one_bundle(request=request)


@router.post("/bundle/sync-one-by-id/{id}")
def bundle_sync_all(request: Request, id: str):
    return service.handle_sync_one_bundle_by_id(request=request, id=id)


@router.post("/currency/exchange_rate")
async def currency_exchange_rate(request: Request):
    return await service.handle_exchange_rate_update(request=request)
