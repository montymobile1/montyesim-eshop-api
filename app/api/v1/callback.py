from contextlib import nullcontext
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.params import Query
from loguru import logger
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, RedirectResponse

from app.schemas.response import ResponseHelper
from app.services.callback_service import CallbackService
from app.services.integration.link_aja import (TENANT_GUID_PARAM, LinkAjaConfig, frontend_return_url,
                                               frontend_top_up_return_url, is_link_aja_enabled,
                                               tenant_guid_from_query, valid_order_id)
from app.services.link_aja_callback_service import LinkAjaCallbackService
from app.tenancy import TenantConfig, TenantNotFoundError, TenantStatus, is_env_mode, resolve_tenant_for_callback
from app.tenancy.context import tenant_scope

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
async def link_aja_return(request: Request, order_id: Optional[str] = Query(default=None)):
    """LinkAja sends the customer back to the urlParams URL (the same URL as
    the notify, opened as a GET), then this redirects to
    LINKAJA_FRONTEND_RETURN_URL, or for a LinkAja top-up to
    LINKAJA_FRONTEND_TOPUP_RETURN_URL (the eSIM page) when that is set.

    The customer usually arrives before the reconciliation job has run, so for
    a pending LinkAja order this first asks LinkAja for the status once (short
    timeout). The query string is not trusted for state: only LinkAja's own
    00 answer, via the same atomic claim as the job, marks the order paid.
    Whatever happens, the customer is redirected.

    Single-tenant mode: exactly as before. Multi-tenant mode: the whole return runs inside the tenant already
    set for this request (/t/{tenant_guid}/ path prefix) or else the one named by the tenant_guid query
    parameter (put on the URL when the payment was created); none, unknown, draft or archived -> 404.
    """
    if is_env_mode():
        return await _link_aja_return(order_id)
    tenant = await _link_aja_return_tenant(request)
    if tenant is None:
        logger.warning(f"[LinkAja] return without a known tenant ({TENANT_GUID_PARAM} missing or unknown)")
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    with tenant_scope(tenant):
        return await _link_aja_return(order_id)


async def _link_aja_return_tenant(request: Request) -> Optional[TenantConfig]:
    """Multi-tenant mode: the tenant of a LinkAja browser return, or None."""
    from app.tenancy import current_tenant_or_none
    tenant = current_tenant_or_none()
    if tenant is None:
        guid = tenant_guid_from_query(request.url.query)
        if not guid:
            return None
        try:
            tenant = await run_in_threadpool(lambda: resolve_tenant_for_callback(tenant_guid=guid))
        except TenantNotFoundError:
            return None
    if tenant.status in (TenantStatus.DRAFT, TenantStatus.ARCHIVED):
        return None
    return tenant


async def _link_aja_return(order_id: Optional[str]):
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


@router.post("/payment-webhook-fake")
async def payment_webhook(request: Request):
    await service.handle_payment_webhook_fake(request)


# ---------- MM Hub callbacks ----------
# Single-tenant mode (TENANT_PROVIDER=env): hub_tenant() returns None without reading anything and the routes run
# exactly as before.
# Multi-tenant mode: these routes are called without a tenant header (see app/tenancy/middleware.py). The tenant
# is found from the reseller ID MM Hub sends, read in this order:
#   1. the JSON body: "resellerId" (exchange_rate sends it) or "reseller_id" (bundle/sync-one sends it);
#   2. the query string: ?resellerId=... or ?reseller_id=... (for bundle/sync-all, bundle/sync-one-by-id and
#      plan_status_callback, whose payload has no reseller ID today).
# The service call then runs inside tenant_scope(tenant), so the database, secrets (RESELLER_ID) and queued
# tasks are those of that tenant. Missing reseller ID -> 400 tenant_reseller_id_required; no tenant for it
# (or a draft / archived tenant) -> 400 tenant_reseller_id_unknown.

#: Names under which the reseller ID is accepted, in the body and in the query string.
HUB_RESELLER_ID_FIELDS = ("resellerId", "reseller_id")
TENANT_RESELLER_ID_REQUIRED = "tenant_reseller_id_required"
TENANT_RESELLER_ID_UNKNOWN = "tenant_reseller_id_unknown"


async def _hub_reseller_id(request: Request) -> Optional[str]:
    try:
        body = await request.json()  # cached by Starlette: the service reads the same parsed body again
    except Exception:
        body = None
    sources = (body if isinstance(body, dict) else {}, request.query_params)
    for source in sources:
        for field in HUB_RESELLER_ID_FIELDS:
            value = source.get(field)
            if value is not None and str(value).strip():
                return str(value).strip()
    return None


async def hub_tenant(request: Request) -> Optional[TenantConfig]:
    """The tenant of an MM Hub callback (multi-tenant mode), or None in single-tenant mode."""
    if is_env_mode():
        return None
    reseller_id = await _hub_reseller_id(request)
    if not reseller_id:
        logger.warning(f"MM Hub callback {request.url.path} without a reseller ID")
        raise HTTPException(status_code=400, detail=TENANT_RESELLER_ID_REQUIRED)
    try:
        # The provider may reach a remote source on a cache miss: keep it off the event loop.
        tenant = await run_in_threadpool(lambda: resolve_tenant_for_callback(reseller_id=reseller_id))
    except TenantNotFoundError:
        tenant = None
    if tenant is None or tenant.status in (TenantStatus.DRAFT, TenantStatus.ARCHIVED):
        logger.warning(f"MM Hub callback {request.url.path} for reseller {reseller_id}: no active tenant")
        raise HTTPException(status_code=400, detail=TENANT_RESELLER_ID_UNKNOWN)
    return tenant


def _scope(tenant: Optional[TenantConfig]):
    return tenant_scope(tenant) if tenant is not None else nullcontext()


@router.post("/plan_status_callback")
async def consumption_limit(request: Request, tenant: Optional[TenantConfig] = Depends(hub_tenant)):
    with _scope(tenant):
        await service.handle_plan_event_callback(callback_request=request)
    return ResponseHelper.success_response()


@router.post("/bundle/sync-all")
def bundle_sync_all(request: Request, page_index=Query(default=1, description="Page Index"),
                    tenant: Optional[TenantConfig] = Depends(hub_tenant)):
    with _scope(tenant):
        return service.handle_sync_all_bundles(page_index=page_index)


@router.post("/bundle/sync-one")
async def bundle_sync_all(request: Request, tenant: Optional[TenantConfig] = Depends(hub_tenant)):
    with _scope(tenant):
        return await service.handle_sync_one_bundle(request=request)


@router.post("/bundle/sync-one-by-id/{id}")
def bundle_sync_all(request: Request, id: str, tenant: Optional[TenantConfig] = Depends(hub_tenant)):
    with _scope(tenant):
        return service.handle_sync_one_bundle_by_id(request=request, id=id)


@router.post("/currency/exchange_rate")
async def currency_exchange_rate(request: Request, tenant: Optional[TenantConfig] = Depends(hub_tenant)):
    with _scope(tenant):
        return await service.handle_exchange_rate_update(request=request)
