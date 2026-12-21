import asyncio
import datetime

from fastapi import APIRouter
from loguru import logger
from starlette.concurrency import run_in_threadpool

from app.config.config import supabase_client, esim_hub_service_instance
from app.tenancy import get_tenant_provider, is_env_mode, tenant_scope

router = APIRouter()

#: Multi-tenant mode: "supabase" value when there is no live tenant to check.
NO_LIVE_TENANTS = "no_live_tenants"


@router.get("/")
async def health_check():
    if not is_env_mode():
        return await _multi_tenant_health_check()
    supabase_status = await __check_supabase_connection()
    esim_hub_status = await __check_esim_hub_connection()
    response = {
        "status": "ok",
        "server_time": datetime.datetime.strftime(datetime.datetime.now(), "%Y-%m-%d %H:%M:%S"),
        "supabase": supabase_status,
        "esim_hub": esim_hub_status
    }
    return response


async def __check_supabase_connection():
    try:
        client = supabase_client()
        response = (client.table("users_copy").select("*").limit(1).execute())
        logger.info(response)
        return "ok"
    except Exception as e:
        logger.error(f"error on healthcheck for supabase connection: {e}")
        return "failed"


async def __check_esim_hub_connection():
    try:
        esim_hub_service = esim_hub_service_instance()
        return await esim_hub_service.health_check()
    except Exception as e:
        logger.error(f"error on healthcheck for esimhub connection: {e}")
        return "failed"


# ---------- multi-tenant mode ----------
# The health check is called without a tenant (it is exempt from the tenant header). It keeps the same response
# keys and adds "tenants" with counts only (no tenant GUID is exposed on this public endpoint):
#   supabase: "ok" when every live tenant's database answers, "failed" when one does not,
#             "no_live_tenants" when there is none;
#   esim_hub: checked once, with the first live tenant's credentials (MM Hub is shared by every tenant).


async def _multi_tenant_health_check():
    try:
        tenants = await run_in_threadpool(get_tenant_provider().list_live)
    except Exception as e:
        logger.error(f"error on healthcheck listing the live tenants: {e.__class__.__name__}")
        tenants = None
    if tenants is None:
        supabase_status, esim_hub_status, live, failed = "failed", "failed", 0, 0
    elif not tenants:
        supabase_status, esim_hub_status, live, failed = NO_LIVE_TENANTS, NO_LIVE_TENANTS, 0, 0
    else:
        results = await asyncio.gather(*(run_in_threadpool(_check_tenant_supabase, t) for t in tenants))
        live, failed = len(tenants), sum(1 for ok in results if not ok)
        supabase_status = "ok" if failed == 0 else "failed"
        with tenant_scope(tenants[0]):
            esim_hub_status = await __check_esim_hub_connection()
    return {
        "status": "ok",
        "server_time": datetime.datetime.strftime(datetime.datetime.now(), "%Y-%m-%d %H:%M:%S"),
        "supabase": supabase_status,
        "esim_hub": esim_hub_status,
        "tenants": {"live": live, "supabase_ok": live - failed, "supabase_failed": failed},
    }


def _check_tenant_supabase(tenant) -> bool:
    try:
        with tenant_scope(tenant):
            supabase_client().table("users_copy").select("*").limit(1).execute()
        return True
    except Exception as e:
        logger.error(f"error on healthcheck for supabase connection of tenant {tenant.guid}: {e.__class__.__name__}")
        return False
