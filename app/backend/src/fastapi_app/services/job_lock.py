# ABOUTME: The Valkey lock that keeps a scheduled job from running twice at once.
# ABOUTME: Released only by the runner that holds it, also when that runner is cancelled.
import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import redis.asyncio as aioredis

from ..core.config import Settings

logger = logging.getLogger(__name__)

# Atomic compare-and-delete: only release the lock if THIS runner still holds it
# (the stored value equals our token). Guards against the TTL expiring mid-run
# and a second scheduler tick reacquiring the key — an unconditional DELETE would
# then drop the other runner's lock and cascade into concurrent runs.
_RELEASE_LOCK_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


class ConcurrencyLockError(Exception):
    """Raised when a job's lock cannot be acquired, because another run holds it."""


@asynccontextmanager
async def job_lock(
    settings: Settings, key: str, ttl_seconds: int, job_name: str
) -> AsyncIterator[aioredis.Redis]:
    """Hold a job's lock for one block, or raise ConcurrencyLockError if it is taken.

    Yields the client that holds it, so that a run can record its outcome while the lock is
    still held. Creates its own client on demand and closes it last.
    """
    redis_client = aioredis.from_url(str(settings.CACHE_URL))
    # Unique fencing token: the lock value identifies THIS runner so release
    # can verify ownership (see _RELEASE_LOCK_LUA) instead of blindly deleting.
    lock_token = uuid.uuid4().hex
    lock_acquired = False
    try:
        try:
            lock_acquired = await redis_client.set(
                key, lock_token, nx=True, ex=ttl_seconds
            )
        except asyncio.CancelledError:
            # The lock may have been granted without the reply being read.
            await redis_client.eval(_RELEASE_LOCK_LUA, 1, key, lock_token)
            raise
        if not lock_acquired:
            raise ConcurrencyLockError(f"Could not acquire {job_name} lock.")
        yield redis_client  # If this raises, the finally block below still runs
    finally:
        if lock_acquired:
            # Compare-and-delete: release only if we still hold the token. A
            # zero result means the TTL expired mid-run and another runner
            # reacquired the key — deleting it would drop THEIR lock.
            released = await redis_client.eval(_RELEASE_LOCK_LUA, 1, key, lock_token)
            if not released:
                logger.warning(
                    "%s lock token mismatch on release: the %ss lock TTL "
                    "likely expired mid-run and was reacquired by another runner. "
                    "Leaving the current holder's lock intact.",
                    job_name.capitalize(),
                    ttl_seconds,
                )
        await redis_client.aclose()  # Ensure redis client is closed
