import asyncio
import functools
import logging

from ..core.cache import CacheManager
from ..core.config import settings
from ..db import AsyncSessionLocal as async_session_factory
from .background_aggregation import ContractAggregationService
from .ingestion_backlog import publish_enrichment_backlog
from ..core.esi_client_class import ESIClient
import httpx

logger = logging.getLogger(__name__)

# The jobs running now, so that a shutdown can wait for them. The scheduler has no public
# way to ask: its own shutdown cancels them and returns at once.
_running: set[asyncio.Task] = set()


def _awaited_on_shutdown(job):
    """Include a job's task in what `wait_for_running_jobs` waits for."""

    @functools.wraps(job)
    async def tracked(*args, **kwargs):
        task = asyncio.current_task()
        _running.add(task)
        try:
            return await job(*args, **kwargs)
        finally:
            _running.discard(task)

    return tracked


async def wait_for_running_jobs(timeout: float) -> int:
    """Wait for the jobs running now to end, and return how many still have not."""
    if not _running:
        return 0
    _, still_running = await asyncio.wait(_running, timeout=timeout)
    return len(still_running)


@_awaited_on_shutdown
async def run_aggregation_job(aggregation_service: ContractAggregationService):
    """
    A top-level, importable function to run the contract aggregation service.
    This function now expects an already initialized ContractAggregationService instance.
    """
    logger.info("Executing scheduled job: run_aggregation_job with injected service")

    try:
        await aggregation_service.run_aggregation()
    except Exception as e:
        logger.error(f"An error occurred during the scheduled aggregation job: {e}", exc_info=True)
    finally:
        logger.info("Finished scheduled job: run_aggregation_job")

    await publish_enrichment_backlog()


@_awaited_on_shutdown
async def run_watchlist_matcher_job(matcher_service):
    """Scheduler job entrypoint for the watchlist matcher; never propagates exceptions."""
    logger.info("Executing scheduled job: run_watchlist_matcher_job")
    try:
        await matcher_service.run_matching()
    except Exception as e:
        logger.error(f"An error occurred during the scheduled watchlist matcher job: {e}", exc_info=True)
    finally:
        logger.info("Finished scheduled job: run_watchlist_matcher_job")


@_awaited_on_shutdown
async def run_discord_delivery_job(delivery_service):
    """Scheduler job entrypoint for Discord delivery; never propagates exceptions.

    Logs nothing on success: it runs every minute, and the service logs its own event.
    """
    try:
        await delivery_service.run_delivery()
    except Exception as e:
        logger.error(f"An error occurred during the scheduled Discord delivery job: {e}", exc_info=True)


@_awaited_on_shutdown
async def run_market_price_refresh_job(refresh_service):
    """Scheduler job entrypoint for reading Jita prices; never propagates exceptions."""
    logger.info("Executing scheduled job: run_market_price_refresh_job")
    try:
        await refresh_service.run_refresh()
    except Exception as e:
        logger.error(f"An error occurred during the scheduled market price refresh job: {e}", exc_info=True)
    finally:
        logger.info("Finished scheduled job: run_market_price_refresh_job")
