import asyncio
import logging
from datetime import datetime, timedelta  # Added for next_run_time

from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI

from ..core.config import Settings  # Keep for type hint if settings obj is still passed for interval
from ..services.scheduled_jobs import (
    ENRICHMENT_JOB_ID,
    cancel_running_jobs,
    run_discord_delivery_job,
    run_discovery_job,
    run_enrichment_job,
    run_market_price_refresh_job,
    run_watchlist_matcher_job,
    wait_for_running_jobs,
)
from ..services.background_aggregation import ContractAggregationService  # Import the service
from ..services.contract_enrichment import ContractEnrichmentService
from ..services.discord_delivery import DiscordDeliveryService
from ..services.market_price_refresh import MarketPriceRefreshService
from ..services.watchlist_matcher import WatchlistMatcherService

logger = logging.getLogger(__name__)

# How long a stopping process waits for cancelled jobs to roll back and release their locks.
# Render kills a service 30 s after asking it to stop, and open requests are drained first.
JOB_STOP_TIMEOUT_SECONDS = 10

ENRICHMENT_INTERVAL_SECONDS = 300


def create_scheduler(app: FastAPI, settings: Settings) -> AsyncIOScheduler:
    """Creates and configures the APScheduler instance."""
    # In-memory jobstore, deliberately: the lifespan re-registers every job on
    # boot (replace_existing=True), so persisting job records buys nothing —
    # and a cache-backed store colocates them with a Valkey instance running
    # allkeys-lru, where memory pressure silently evicts the jobs and the
    # scheduler ticks nothing, with zero errors (DEPLOY-3).
    jobstores = {"default": MemoryJobStore()}
    scheduler = AsyncIOScheduler(jobstores=jobstores)
    app.state.scheduler = scheduler
    return scheduler


async def stop_scheduler(scheduler: AsyncIOScheduler) -> None:
    """Cancel the running jobs and wait for them to clean up.

    The process exits as soon as the application's shutdown returns. A job that has not
    finished by then leaves its lock behind, and the next process skips its first run.
    """
    scheduler.shutdown()
    # The scheduler cancels its jobs from a callback, which has to run before the wait can
    # tell the jobs that are stopping from any that were about to start.
    await asyncio.sleep(0)
    # One cancellation does not end a query on a database that has stopped answering
    # (DEPLOY-9), so a job that has not ended half way through the wait gets a second one.
    if await wait_for_running_jobs(JOB_STOP_TIMEOUT_SECONDS / 2):
        cancel_running_jobs()
    still_running = await wait_for_running_jobs(JOB_STOP_TIMEOUT_SECONDS / 2)
    if still_running:
        logger.warning(
            "%s scheduled job(s) still running %ss after being cancelled; their locks may "
            "outlive this process.",
            still_running, JOB_STOP_TIMEOUT_SECONDS,
        )


def add_discovery_job(
    scheduler: AsyncIOScheduler, aggregation_service: ContractAggregationService, settings: Settings
):
    """Adds the contract discovery job to the scheduler."""
    scheduler.add_job(
        run_discovery_job,
        trigger="interval",
        args=[aggregation_service, scheduler],
        seconds=settings.AGGREGATION_SCHEDULER_INTERVAL_SECONDS,
        id="discover_contracts",
        replace_existing=True,
        misfire_grace_time=300,  # 5 minutes
        # Serializes runs in-process. Explicit, though it matches the library default,
        # because the run's deadline is kept on a client that two runs at once would
        # share (services/background_aggregation.py).
        max_instances=1,
        next_run_time=datetime.now()  # Run immediately on startup
    )
    logger.info(
        f"Scheduled contract discovery job to run every "
        f"{settings.AGGREGATION_SCHEDULER_INTERVAL_SECONDS} seconds."
    )


def add_enrichment_job(
    scheduler: AsyncIOScheduler, enrichment_service: ContractEnrichmentService, settings: Settings
):
    """Adds the item enrichment job to the scheduler.

    Discovery wakes it whenever it has committed. The interval is for what is due without a
    new contract to announce it: retries, and a queue that one run did not empty.
    """
    scheduler.add_job(
        run_enrichment_job,
        trigger="interval",
        args=[enrichment_service],
        seconds=ENRICHMENT_INTERVAL_SECONDS,
        id=ENRICHMENT_JOB_ID,
        replace_existing=True,
        misfire_grace_time=300,
        # For the reason given at the discovery job: its runs share a client too.
        max_instances=1,
    )
    logger.info(
        f"Scheduled item enrichment job to run every {ENRICHMENT_INTERVAL_SECONDS} seconds "
        "and after each discovery."
    )


def add_watchlist_matcher_job(
    scheduler: AsyncIOScheduler, matcher_service: WatchlistMatcherService, settings: Settings
):
    """Register the watchlist matcher as a second interval job (own id/lock/interval).

    First run is offset now+120s so boot-time ingestion gets a head start; jobs don't chain, so the
    matcher just reads whatever is committed (a first pass over last cycle's data self-corrects).
    """
    scheduler.add_job(
        run_watchlist_matcher_job,
        trigger="interval",
        args=[matcher_service],
        seconds=settings.WATCHLIST_MATCH_INTERVAL_SECONDS,
        id="match_watchlists",
        replace_existing=True,
        misfire_grace_time=300,
        next_run_time=datetime.now() + timedelta(seconds=120),
    )
    logger.info(
        f"Scheduled watchlist matcher job to run every "
        f"{settings.WATCHLIST_MATCH_INTERVAL_SECONDS} seconds (first run in 120s)."
    )


def add_discord_delivery_job(
    scheduler: AsyncIOScheduler, delivery_service: DiscordDeliveryService, settings: Settings
):
    """Register Discord delivery. Registered even with the feature off: the job then only
    reports that it runs, and the switch needs no scheduler change.

    First run is offset now+180s, after the matcher's first run.
    """
    scheduler.add_job(
        run_discord_delivery_job,
        trigger="interval",
        args=[delivery_service],
        seconds=settings.DISCORD_DELIVERY_INTERVAL_SECONDS,
        id="deliver_discord_alerts",
        replace_existing=True,
        misfire_grace_time=60,
        max_instances=1,
        next_run_time=datetime.now() + timedelta(seconds=180),
    )
    logger.info(
        f"Scheduled Discord delivery job to run every "
        f"{settings.DISCORD_DELIVERY_INTERVAL_SECONDS} seconds (first run in 180s)."
    )


def add_market_price_refresh_job(
    scheduler: AsyncIOScheduler, refresh_service: MarketPriceRefreshService, settings: Settings
):
    """Register the Jita price refresh, if it is turned on.

    First run is offset now+300s, so that contract ingestion starts first. It holds no Valkey
    lock: one worker runs (DEPLOY-2), and each run replaces every price in one transaction.
    """
    if not settings.MARKET_PRICE_REFRESH_ENABLED:
        logger.info("Market price refresh is off (MARKET_PRICE_REFRESH_ENABLED).")
        return
    scheduler.add_job(
        run_market_price_refresh_job,
        trigger="interval",
        args=[refresh_service],
        seconds=settings.MARKET_PRICE_REFRESH_INTERVAL_SECONDS,
        id="refresh_market_prices",
        replace_existing=True,
        misfire_grace_time=300,
        max_instances=1,
        next_run_time=datetime.now() + timedelta(seconds=300),
    )
    logger.info(
        f"Scheduled market price refresh job to run every "
        f"{settings.MARKET_PRICE_REFRESH_INTERVAL_SECONDS} seconds (first run in 300s)."
    )
