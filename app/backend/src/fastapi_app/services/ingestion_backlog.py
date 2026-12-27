# ABOUTME: Measures how many live contracts still await item enrichment, by state, and
# ABOUTME: publishes the counts as the ingestion queue-depth gauge.
import logging

from sqlalchemy import and_, func, not_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.metrics import ingest_queue_depth
from ..db import AsyncSessionLocal
from ..models.contracts import Contract
from .background_aggregation import ENRICHMENT_VERSION
from .contract_service import live_item_bearing_contracts

logger = logging.getLogger(__name__)


async def measure_enrichment_backlog(db_session: AsyncSession) -> dict[str, int]:
    """Live item-bearing contracts not enriched at the current version, by state.

    Every state is always present, 0 included. `stale_version` rows were enriched by an
    earlier ENRICHMENT_VERSION; `incomplete` rows had a type or category that did not
    resolve; everything else has never been enriched and is `pending`.
    """
    completed = Contract.item_processing_status == "COMPLETED"
    incomplete = Contract.item_processing_status == "ENRICHMENT_INCOMPLETE"
    counts = await db_session.execute(
        select(
            func.count().filter(not_(completed), not_(incomplete)).label("pending"),
            func.count().filter(incomplete).label("incomplete"),
            func.count().filter(completed).label("stale_version"),
        )
        .select_from(Contract)
        .where(
            *live_item_bearing_contracts(),
            not_(and_(completed, Contract.enrichment_version == ENRICHMENT_VERSION)),
        )
    )
    return dict(counts.one()._mapping)


async def publish_enrichment_backlog() -> None:
    """Set the queue-depth gauge from the database. Never raises.

    The gauge is an observation about ingestion, so failing to take it must not fail
    the job that asked.
    """
    try:
        async with AsyncSessionLocal() as db_session:
            backlog = await measure_enrichment_backlog(db_session)
        for state, depth in backlog.items():
            ingest_queue_depth.labels(state).set(depth)
    except Exception:
        logger.warning(
            "Failed to measure the enrichment backlog; the queue depth gauge keeps its "
            "last reading.",
            exc_info=True,
        )
