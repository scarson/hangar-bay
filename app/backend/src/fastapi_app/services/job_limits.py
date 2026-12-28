# ABOUTME: How long each ingestion job may run, and how long its lock then has to last.
# ABOUTME: Also ends a block of work at its limit even while the database does not answer.
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

# What a job may take on top of its ESI budget: its database work, and waiting for the
# other job to finish writing.
DATABASE_WORK_SECONDS = 300
# A job that is cut off still has to roll back, record its outcome and release its lock.
LOCK_MARGIN_SECONDS = 60
# How long work that was cancelled at its limit may take to roll back before it is cancelled
# again. Well within LOCK_MARGIN_SECONDS.
UNWIND_SECONDS = 10


class TimeLimit:
    """The time a block of work has left. Made by `time_limit`."""

    def __init__(self, cut_off: asyncio.Timeout, second_cancellation: asyncio.Timeout):
        self._cut_off = cut_off
        self._second_cancellation = second_cancellation

    def expired(self) -> bool:
        return self._cut_off.expired()

    def restart(self, seconds: float) -> None:
        """Allow the rest of the block `seconds` from now, whatever was left."""
        now = asyncio.get_running_loop().time()
        self._second_cancellation.reschedule(now + seconds + UNWIND_SECONDS)
        self._cut_off.reschedule(now + seconds)


@asynccontextmanager
async def time_limit(seconds: float) -> AsyncIterator[TimeLimit]:
    """End the block after `seconds` with a TimeoutError, whatever it is waiting for.

    One cancellation is not enough. When a query is cancelled, asyncpg waits for the server to
    confirm it, and a server that is gone or frozen never does (pitfall DEPLOY-9). A second
    cancellation makes it drop the connection. Yields the limit, whose `expired()` tells
    it from a TimeoutError raised inside the block.
    """
    async with asyncio.timeout(seconds + UNWIND_SECONDS) as second_cancellation:
        async with asyncio.timeout(seconds) as cut_off:
            yield TimeLimit(cut_off, second_cancellation)


@dataclass(frozen=True)
class JobLimits:
    """The time limits of one job. Its lock always outlives its longest run."""

    esi_budget_seconds: float

    @property
    def hard_limit_seconds(self) -> float:
        """When the job is cut off, whatever it is doing."""
        return self.esi_budget_seconds + DATABASE_WORK_SECONDS

    @property
    def lock_ttl_seconds(self) -> int:
        """How long a killed process can keep the job from running."""
        return int(self.hard_limit_seconds + LOCK_MARGIN_SECONDS)


# To be compared with production's stage timings before they are relied on: discovery's
# database work has to fit into DATABASE_WORK_SECONDS.
DISCOVERY_LIMITS = JobLimits(esi_budget_seconds=600)
ENRICHMENT_LIMITS = JobLimits(esi_budget_seconds=240)
