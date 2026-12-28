import asyncio
import functools
import logging
from datetime import datetime, timezone

from ..core.cache import CacheManager
from ..core.config import settings
from ..db import AsyncSessionLocal as async_session_factory
from .background_aggregation import ContractAggregationService
from .contract_enrichment import ContractEnrichmentService
from .ingestion_backlog import publish_enrichment_backlog
from ..core.esi_client_class import ESIClient
import httpx

logger = logging.getLogger(__name__)

# The jobs running now, so that a shutdown can wait for them. The scheduler has no public
# way to ask: its own shutdown cancels them and returns at once.
_running: set[asyncio.Task] = set()

ENRICHMENT_JOB_ID = "enrich_contracts"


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


def cancel_running_jobs() -> None:
    """Cancel every job running now."""
    for job in _running:
        job.cancel()


@_awaited_on_shutdown
async def run_discovery_job(aggregation_service: ContractAggregationService, scheduler):
    """Scheduler job entrypoint for contract discovery; never propagates exceptions.

    Discovery that committed wakes the enrichment job, so that contracts seen for the first
    time do not wait for its next interval.
    """
    logger.info("Executing scheduled job: run_discovery_job")
    try:
        if await aggregation_service.run_discovery():
            # A run of it in progress is not disturbed: the scheduler skips the extra one with
            # a warning, and the run in progress finds the contracts by itself.
            scheduler.modify_job(ENRICHMENT_JOB_ID, next_run_time=datetime.now(timezone.utc))
    except Exception as e:
        logger.error(f"An error occurred during the scheduled discovery job: {e}", exc_info=True)
    finally:
        logger.info("Finished scheduled job: run_discovery_job")

    await publish_enrichment_backlog()


@_awaited_on_shutdown
async def run_enrichment_job(enrichment_service: ContractEnrichmentService):
    """Scheduler job entrypoint for item enrichment; never propagates exceptions."""
    logger.info("Executing scheduled job: run_enrichment_job")
    try:
        await enrichment_service.run_enrichment()
    except Exception as e:
        logger.error(f"An error occurred during the scheduled enrichment job: {e}", exc_info=True)
    finally:
        logger.info("Finished scheduled job: run_enrichment_job")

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
    """Scheduler job entrypoint for the Jita price refresh; never propagates exceptions.

    Logs nothing on success, because the service logs its own event.
    """
    try:
        await refresh_service.run_refresh()
    except Exception as e:
        logger.error(f"An error occurred during the scheduled price refresh job: {e}", exc_info=True)
