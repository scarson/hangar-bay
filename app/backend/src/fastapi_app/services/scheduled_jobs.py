import logging

from ..core.cache import CacheManager
from ..core.config import settings
from ..db import AsyncSessionLocal as async_session_factory
from .background_aggregation import ContractAggregationService
from ..core.esi_client_class import ESIClient
import httpx

logger = logging.getLogger(__name__)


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


async def run_watchlist_matcher_job(matcher_service):
    """Scheduler job entrypoint for the watchlist matcher; never propagates exceptions."""
    logger.info("Executing scheduled job: run_watchlist_matcher_job")
    try:
        await matcher_service.run_matching()
    except Exception as e:
        logger.error(f"An error occurred during the scheduled watchlist matcher job: {e}", exc_info=True)
    finally:
        logger.info("Finished scheduled job: run_watchlist_matcher_job")


async def run_discord_delivery_job(delivery_service):
    """Scheduler job entrypoint for Discord delivery; never propagates exceptions.

    Logs nothing on success: it runs every minute, and the service logs its own event.
    """
    try:
        await delivery_service.run_delivery()
    except Exception as e:
        logger.error(f"An error occurred during the scheduled Discord delivery job: {e}", exc_info=True)
