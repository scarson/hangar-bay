# ABOUTME: Looks many single ESI objects up at once: types, groups, categories and stations.
# ABOUTME: A failed lookup costs its own id only, and is never mistaken for an answer.
import asyncio
import logging
from typing import Callable, Iterable

from ..core.exceptions import ESIWorkStoppedError

logger = logging.getLogger(__name__)

# Bounded concurrency for the cold-cache type/group enrichment fan-out: without
# it, thousands of unique types resolve as strictly sequential ESI round-trips,
# minutes of added runtime that also push a run past the lock TTL.
ENRICHMENT_CONCURRENCY = 8


async def resolve_esi_objects(
    fetch: Callable,
    obj_ids: Iterable[int],
    kind: str,
    stopped_ids: set[int] | None = None,
) -> dict[int, dict]:
    """Fan single-object ESI lookups out under bounded concurrency, dropping failures.

    Bounded because without it thousands of unique ids resolve as strictly sequential
    round-trips — minutes of added runtime that can also push a run past the lock TTL.
    Each lookup keeps its own try/except and shape guard, so one bad or failing id
    degrades to an absent entry rather than killing the run; gather never sees an
    exception. An absent id means "could not resolve", which callers must not conflate
    with a resolved falsy value.

    stopped_ids, when given, is filled with the ids that a limit of our own kept from
    being looked up. They are absent from the result like any failure, but nothing was
    learned about them. A cached id still resolves after the limit is reached.
    """
    if stopped_ids is None:
        stopped_ids = set()
    semaphore = asyncio.Semaphore(ENRICHMENT_CONCURRENCY)

    async def _resolve(obj_id: int) -> tuple[int, dict | None]:
        async with semaphore:
            try:
                payload = await fetch(obj_id)
            except ESIWorkStoppedError:
                stopped_ids.add(obj_id)
                return obj_id, None
            except Exception as e:
                logger.warning(
                    f"{kind} resolution failed for {kind.lower()} {obj_id}: {e}"
                )
                return obj_id, None
        # Shape guard (outside the semaphore): a surprise payload must degrade this
        # one id, never kill the run (this happened live when the list-shaped ETag
        # helper flattened object payloads into keys).
        if isinstance(payload, dict):
            return obj_id, payload
        logger.warning(
            f"Unexpected {kind.lower()} payload shape for {obj_id}: {type(payload).__name__}"
        )
        return obj_id, None

    results = await asyncio.gather(*(_resolve(obj_id) for obj_id in obj_ids))
    if stopped_ids:
        logger.warning(
            "%s resolution stopped with %s of %s ids left.",
            kind,
            len(stopped_ids),
            len(results),
        )
    return {obj_id: payload for obj_id, payload in results if payload is not None}
