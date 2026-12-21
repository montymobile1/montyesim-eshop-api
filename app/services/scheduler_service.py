import asyncio
import os
import time

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from dotenv import load_dotenv
from loguru import logger

from app.config.config import esim_hub_service_instance
from app.config.utils import truncate_two_decimals_decimal_rounded
from app.repo.currency_repo import CurrencyRepo
from app.schemas.app import ExchangeRate
from app.services.sync_service import SyncService
from app.tenancy import get_tenant_provider, is_env_mode, tenant_scope

load_dotenv()


class SchedulerService:
    """Exchange rates job (every 12 h by default).

    Single-tenant mode (TENANT_PROVIDER=env): exactly as before, one run with the repos and eSIM Hub service
    built here at startup.
    Multi-tenant mode: there is no tenant at startup, so nothing tenant-specific is built here. Each run loops
    over the Live tenants and, inside tenant_scope(tenant), builds that tenant's repos and eSIM Hub service and
    updates its rates. A failing tenant is logged and the loop goes on with the next one.
    """

    def __init__(self):
        if is_env_mode():
            self.__currency_repo = CurrencyRepo()
            self.scheduler = BackgroundScheduler()
            self.__esim_hub_service = esim_hub_service_instance()
            self.__started = False
            self.__sync_service = SyncService()
        else:
            # Built per tenant on each run (_run_for_tenant).
            self.__currency_repo = None
            self.scheduler = BackgroundScheduler()
            self.__esim_hub_service = None
            self.__started = False
            self.__sync_service = None

    async def _async_scheduled_task(self):
        if not is_env_mode():
            await self._async_scheduled_task_all_tenants()
            return
        await self.__update_rates(self.__currency_repo, self.__esim_hub_service, self.__sync_service)

    async def _async_scheduled_task_all_tenants(self) -> dict[str, str]:
        """Multi-tenant mode: run the job for every Live tenant, each in its own scope. Returns guid -> ok/failed."""
        try:
            tenants = get_tenant_provider().list_live()
        except Exception as e:
            logger.error(f"Scheduled task: cannot list the live tenants: {e.__class__.__name__}: {e}")
            return {}
        results: dict[str, str] = {}
        for tenant in tenants:
            try:
                with tenant_scope(tenant):
                    await self._run_for_tenant()
                results[tenant.guid] = "ok"
            except Exception as e:
                # Logged and skipped: one tenant's failure never stops the others.
                logger.error(f"Scheduled task failed for tenant {tenant.guid}: {e.__class__.__name__}: {e}")
                results[tenant.guid] = "failed"
        logger.info(f"Scheduled task ran for {len(tenants)} live tenant(s): "
                    f"{sum(1 for r in results.values() if r == 'ok')} ok, "
                    f"{sum(1 for r in results.values() if r == 'failed')} failed")
        return results

    async def _run_for_tenant(self):
        """The job for the current tenant, with repos and eSIM Hub service built for that tenant."""
        await self.__update_rates(CurrencyRepo(), esim_hub_service_instance(), SyncService())

    async def __update_rates(self, currency_repo: CurrencyRepo, esim_hub_service, sync_service: SyncService):
        logger.info(f"Scheduled task execution start at {time.strftime('%X')}")
        currencies = currency_repo.list(where={"default_currency": "USD"})
        if not currencies:
            return
        names = [currency.name for currency in currencies]
        rates = await esim_hub_service.get_exchange_rates(currency_codes=names)
        logger.info(f"exchange from esim hub: {rates}")
        for rate in rates:
            logger.info(
                f"updating currency {rate.currency_code=} to  {rate.current_rate=}")
            self.__handle_exchange_rate(rate, currency_repo)
            self.__handle_inverse_rate(rate, currency_repo)

        sync_service.update_sync_version()
        logger.info(f"Scheduled task execution ends at {time.strftime('%X')}")

    def __handle_exchange_rate(self, rate: ExchangeRate, currency_repo: CurrencyRepo):
        logger.info(
            f"updating currency {rate.currency_code=} to USD with rate {rate.current_rate=}")

        old_record = currency_repo.get_first_by(
            where={"default_currency": "USD", "name": rate.currency_code})
        if old_record:
            currency_repo.update_by(
                {"default_currency": "USD", "name": rate.currency_code},
                data={'rate': rate.current_rate}
            )
        else:
            currency_repo.create(
                data={"default_currency": "USD", "name": rate.currency_code, "rate": rate.current_rate}
            )

    def __handle_inverse_rate(self, rate: ExchangeRate, currency_repo: CurrencyRepo):
        inverse_rate = truncate_two_decimals_decimal_rounded(1 / rate.current_rate if rate.current_rate != 0 else 0)
        logger.info(
            f"updating currency USD to  {rate.currency_code=} with inverse rate {inverse_rate=}")

        old_record = currency_repo.get_first_by(
            where={"default_currency": rate.currency_code, "name": "USD"})
        if old_record:
            currency_repo.update_by(
                {"default_currency": rate.currency_code, "name": "USD"},
                data={'rate': inverse_rate}
            )
        else:
            currency_repo.create(
                data={"default_currency": rate.currency_code, "name": "USD", "rate": inverse_rate}
            )

    def scheduled_task(self):
        try:
            # Run the async task within the scheduler's background thread
            asyncio.run(self._async_scheduled_task())
        except Exception as e:
            logger.error(f"Error in scheduled task: {e}")

    def start_scheduler(self):
        if self.__started:
            logger.info("Scheduler already started; skipping duplicate start.")
            return
        interval_seconds = int(os.getenv("SCHEDULER_INTERVAL_SECONDS", 60 * 60 * 12))  # default to 12 hours
        misfire_grace = int(os.getenv("SCHEDULER_MISFIRE_GRACE_SECONDS", 60))
        max_instances = int(os.getenv("SCHEDULER_MAX_INSTANCES", 1))
        self.scheduler.add_job(
            self.scheduled_task,
            trigger=IntervalTrigger(seconds=interval_seconds),
            id="my_task",
            name="Update exchange rates",
            replace_existing=True,
            max_instances=max_instances,
            coalesce=True,
            misfire_grace_time=misfire_grace,
        )
        self.scheduler.start()
        self.__started = True
        logger.info("Scheduler started")

    def shutdown_scheduler(self):
        self.scheduler.shutdown(wait=False)
        self.__started = False
        logger.info("Scheduler shut down")
