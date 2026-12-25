# ABOUTME: Times the stages of an ingestion run, for the metric and for the log.
# ABOUTME: Shared by the discovery and the enrichment job.
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

from ..core.metrics import ingest_stage_duration_seconds

logger = logging.getLogger(__name__)


@contextmanager
def ingest_stage(name: str) -> Iterator[None]:
    """Record how long one stage of a run took, whether it finished or raised.

    Logged as well as observed because production has no metrics scraper: the log is
    where these timings can be read.
    """
    started_at = time.perf_counter()
    try:
        yield
    finally:
        duration = time.perf_counter() - started_at
        ingest_stage_duration_seconds.labels(name).observe(duration)
        logger.info("Ingest stage finished: stage=%s duration=%.1fs", name, duration)
