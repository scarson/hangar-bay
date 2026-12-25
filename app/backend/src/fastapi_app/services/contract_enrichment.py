# ABOUTME: Fetches the items of public contracts and works out what they are and hold.
# ABOUTME: Decides the ship flag and records on each contract how far its enrichment got.
import asyncio
import logging
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import Settings
from ..core.deadline import Deadline
from ..core.esi_client_class import RATE_LIMIT_STATUSES, ESIClient
from ..core.exceptions import ESIRequestFailedError, ESIWorkStoppedError
from ..core.metrics import (
    ITEM_FETCH_RESULTS,
    ingest_contract_item_fetches_total,
    ingest_items_fetched_total,
    ingest_run_duration_seconds,
)
from ..db import AsyncSessionLocal
from ..models.contracts import Contract, ContractItem, EsiTaxonomyCache
from .contract_service import live_item_bearing_contracts
from .db_upsert import bulk_upsert, chunk_ids
from .enrichment_version import ENRICHMENT_VERSION
from .esi_lookups import resolve_esi_objects
from .ingestion_backlog import measure_enrichment_backlog
from .ingestion_stage import ingest_stage
from .job_limits import ENRICHMENT_LIMITS, time_limit
from .job_lock import ConcurrencyLockError, job_lock
from .watchlist_matcher import WatchlistMatcherService

logger = logging.getLogger(__name__)

# Lock key for Redis to ensure only one enrichment job runs at a time.
ENRICHMENT_LOCK_KEY = "hangar-bay:enrichment:lock"
# How many contracts are fetched, looked up and stored together. A run that is cut off
# loses at most this much work.
ENRICHMENT_BATCH_SIZE = 200
# How many runs in a row may be stopped before they could try any contract, although some
# were due. ESI's rate limits can do that to a run without anything being wrong here.
MAX_RUNS_WITHOUT_AN_ATTEMPT = 2
# Item fetching stops this long before the run's ESI budget ends. Items are worth storing
# only once their types are looked up, which comes afterwards.
ITEM_FETCH_RESERVE_SECONDS = 60

# How long a contract waits after its first failed attempt. Each further one doubles it.
# ESI is asked again soon after a fault of its own. Any other answer is likely to be the
# same next time: an item list is cached for an hour, and refetching it sooner is not allowed.
TRANSIENT_RETRY_SECONDS = 300
LASTING_RETRY_SECONDS = 3600
MAX_RETRY_SECONDS = 86_400

# Rows per upsert statement, sized against asyncpg's ceiling of 32767 bind parameters.
# Item rows bind ~17 columns each, so 500 of them ~8,500: 12 mapped from the ESI payload
# plus the five keys enrichment adds before the upsert.
ITEM_UPSERT_BATCH_SIZE = 500


def _failed_item_fetch_result(error: Exception) -> str:
    """Whether ESI refused the contract itself ("gone") or the fetch simply failed."""
    if isinstance(error, ESIRequestFailedError) and error.status_code in (403, 404):
        return "gone"
    return "failed"


def _first_retry_seconds(error: Exception) -> int:
    """How long to wait after a contract's first item fetch failed this way."""
    if isinstance(error, httpx.TransportError):
        return TRANSIENT_RETRY_SECONDS
    if isinstance(error, ESIRequestFailedError) and (
        # 0 is a request that got no answer at all.
        error.status_code == 0
        or error.status_code >= 500
        or error.status_code in RATE_LIMIT_STATUSES
    ):
        return TRANSIENT_RETRY_SECONDS
    return LASTING_RETRY_SECONDS


def _item_row(contract_id: int, item: dict) -> dict:
    """One item of an ESI payload as a database row, before enrichment.

    Raises on an item that cannot be one, which fails its contract alone. Values that only
    the database can judge are left to it.
    """
    if not isinstance(item["type_id"], int):
        raise ValueError(f"item {item['record_id']} has no usable type_id")
    return {
        "record_id": item["record_id"],
        "contract_id": contract_id,
        "type_id": item["type_id"],
        "quantity": item["quantity"],
        "is_included": item["is_included"],
        "is_singleton": item.get("is_singleton", False),
        # ESI item payloads carry is_blueprint_copy; without this
        # mapping the column stayed NULL and the is_bpc filter was
        # dead on real data (same class as the ship-flag gap).
        "is_blueprint_copy": item.get("is_blueprint_copy"),
        "raw_quantity": item.get("raw_quantity"),
        # Blueprint stats and the dynamic-item join key. A blueprint
        # ORIGINAL omits `runs` rather than sending a sentinel, so
        # absence must stay NULL (ESI-3).
        "runs": item.get("runs"),
        "material_efficiency": item.get("material_efficiency"),
        "time_efficiency": item.get("time_efficiency"),
        "item_id": item.get("item_id"),
    }


@dataclass
class _EnrichmentRun:
    """What one enrichment run has done so far, and what it has learned."""

    started_at: datetime
    # Set once a limit of our own ends ESI work. The run then stores what it has and ends.
    stopped: bool = False
    item_fetch_results: Counter[str] = field(default_factory=Counter)
    # Whether any contract was due.
    found_work: bool = False
    attempted: int = 0
    completed: int = 0
    # Whether an attempt failed in a way that a contract disappearing does not explain.
    met_a_fault: bool = False
    # The ids ESI gave no usable answer for, by kind. Asking again for each batch would
    # spend the error budget on the same answer.
    unanswered: dict[str, set[int]] = field(default_factory=dict)


@dataclass
class _ContractBatch:
    """The outcome of one batch, by contract, ready to be stored."""

    items: list[dict] = field(default_factory=list)
    completed: set[int] = field(default_factory=set)
    # Contracts whose items are stored although a type or category stayed unknown.
    incomplete: set[int] = field(default_factory=set)
    # Contracts with an included ship.
    ships: set[int] = field(default_factory=set)
    # What to wait after a first failure, for every contract that was not completed.
    retry_seconds: dict[int, int] = field(default_factory=dict)

    @property
    def with_items(self) -> set[int]:
        return self.completed | self.incomplete

    @property
    def contract_ids(self) -> list[int]:
        return sorted(self.completed | self.retry_seconds.keys())

    def only(self, contract_id: int) -> "_ContractBatch":
        """The part of the batch that concerns one contract."""
        return _ContractBatch(
            items=[item for item in self.items if item["contract_id"] == contract_id],
            completed=self.completed & {contract_id},
            incomplete=self.incomplete & {contract_id},
            ships=self.ships & {contract_id},
            retry_seconds={
                failed: seconds
                for failed, seconds in self.retry_seconds.items()
                if failed == contract_id
            },
        )


# Loose index scan over ix_contract_items_category_id. SELECT DISTINCT category_id
# reads the whole index on a corpus this size (the contract-list perf audit,
# docs/perf-audits/2026-08-02-contract-list-watermark-subquery.md §4, measured the
# equivalent region query at 602 ms; PG18's btree skip scan does not engage), while
# the recursive CTE costs one index probe per distinct category — a set of a few dozen.
# min() ignores NULLs, so items whose taxonomy never resolved drop out on their own.
_OBSERVED_CATEGORY_IDS_SQL = text("""
    WITH RECURSIVE categories(category_id) AS (
        SELECT min(category_id) FROM contract_items
        UNION ALL
        SELECT (SELECT min(category_id) FROM contract_items
                 WHERE category_id > categories.category_id)
        FROM categories WHERE categories.category_id IS NOT NULL
    )
    SELECT category_id FROM categories WHERE category_id IS NOT NULL
""")

# Same loose-index-scan shape over ix_contract_items_group_id: the distinct group
# set is O(hundreds), so the CTE costs one probe per group where DISTINCT would
# read the whole index.
_OBSERVED_GROUP_IDS_SQL = text("""
    WITH RECURSIVE groups(group_id) AS (
        SELECT min(group_id) FROM contract_items
        UNION ALL
        SELECT (SELECT min(group_id) FROM contract_items
                 WHERE group_id > groups.group_id)
        FROM groups WHERE groups.group_id IS NOT NULL
    )
    SELECT group_id FROM groups WHERE group_id IS NOT NULL
""")


async def _observed_category_ids(db_session: AsyncSession) -> set[int]:
    """The distinct dogma categories present on stored contract items.

    Feeds the name-cache writer's retry set. Deliberately unscoped to live
    contracts: fetching a name for a category seen only on delisted rows is a
    harmless one-time cost, and names are immutable. The taxonomy endpoint's
    readiness condition asks a different question (live contracts only) and owns
    its own query.
    """
    rows = await db_session.execute(_OBSERVED_CATEGORY_IDS_SQL)
    return set(rows.scalars())


async def _observed_group_ids(db_session: AsyncSession) -> set[int]:
    """The distinct dogma groups present on stored contract items (same contract
    as _observed_category_ids, one taxonomy level down)."""
    rows = await db_session.execute(_OBSERVED_GROUP_IDS_SQL)
    return set(rows.scalars())


class ContractEnrichmentService:
    """Reads contracts' items from ESI, looks up what they are, and stores the result.

    Works through a queue that the contracts table itself forms: every live contract that
    can hold items, is not enriched at the current version, and is due.

    It may run at the same time as contract discovery. Both update rows of `contracts`, in
    different orders, which would deadlock. The asyncio.Lock they share prevents that, and
    is enough only because one process runs them both (pitfall DEPLOY-2). For the same
    reason nothing marks a contract as being worked on.
    """

    def __init__(
        self,
        esi_client: ESIClient,
        settings: Settings,
        write_lock: asyncio.Lock,
        matcher: WatchlistMatcherService,
    ):
        self.esi_client = esi_client
        self.settings = settings
        self.matcher = matcher
        self._write_lock = write_lock
        self._runs_without_an_attempt = 0

    # --- the run ---------------------------------------------------------------------

    async def run_enrichment(self) -> None:
        """Enrich contracts until the queue is empty or the time is up. Never raises."""
        try:
            async with job_lock(
                self.settings,
                ENRICHMENT_LOCK_KEY,
                ENRICHMENT_LIMITS.lock_ttl_seconds,
                "enrichment",
            ):
                await self._run_under_lock()
        except ConcurrencyLockError:
            logger.warning(
                "Contract enrichment job is already running. Skipping this run."
            )
        except Exception as e:
            logger.error(
                f"An unexpected error ended contract enrichment: {e}", exc_info=True
            )

    async def _run_under_lock(self) -> None:
        """Run enrichment within its hard limit and report how it went."""
        started_at = time.perf_counter()
        run = _EnrichmentRun(started_at=datetime.now(timezone.utc))
        outcome = "failure"
        try:
            async with time_limit(ENRICHMENT_LIMITS.hard_limit_seconds) as hard_limit:
                async with self.esi_client:
                    await self._work_through_queue(run)
                if stall := self._stall(run):
                    await self._report_stall(stall)
                else:
                    outcome = "success"
        except TimeoutError:
            if hard_limit.expired():
                logger.error(
                    "Enrichment run cut off after %ss; the batch in progress is not stored.",
                    ENRICHMENT_LIMITS.hard_limit_seconds,
                )
            raise
        except asyncio.CancelledError:
            logger.warning(
                "Enrichment run cancelled; the batch in progress is not stored."
            )
            raise
        finally:
            duration = time.perf_counter() - started_at
            ingest_run_duration_seconds.labels("enrichment", outcome).observe(duration)
            logger.info(
                "Enrichment run finished: outcome=%s duration=%.1fs attempted=%s completed=%s %s",
                outcome,
                duration,
                run.attempted,
                run.completed,
                " ".join(
                    f"item_fetches_{result}={run.item_fetch_results[result]}"
                    for result in ITEM_FETCH_RESULTS
                ),
            )

    def _stall(self, run: _EnrichmentRun) -> str | None:
        """How enrichment is getting nowhere although contracts were due, if it is.

        A run that was stopped before it could try one is only counted, until there have been
        too many in a row.
        """
        if run.attempted or not run.found_work:
            self._runs_without_an_attempt = 0
        else:
            self._runs_without_an_attempt += 1
        if self._runs_without_an_attempt > MAX_RUNS_WITHOUT_AN_ATTEMPT:
            return (
                "Enrichment was stopped before it could try a single contract, "
                f"{self._runs_without_an_attempt} runs in a row."
            )
        if run.attempted and not run.completed and run.met_a_fault:
            return f"Enrichment tried {run.attempted} contracts and completed none."
        return None

    async def _report_stall(self, stall: str) -> None:
        """Log a stall together with what is waiting.

        This log line is the only sign of it: `/ready` watches discovery alone.
        """
        async with AsyncSessionLocal.begin() as db_session:
            backlog = await measure_enrichment_backlog(db_session)
        logger.error(
            "%s Still to be enriched: %s.",
            stall,
            " ".join(f"{state}={depth}" for state, depth in backlog.items()),
        )

    async def _work_through_queue(self, run: _EnrichmentRun) -> None:
        """Enrich batch after batch. Contracts discovered meanwhile are taken up as well."""
        run_deadline = Deadline.after(ENRICHMENT_LIMITS.esi_budget_seconds)
        self.esi_client.deadline = run_deadline
        while True:
            async with AsyncSessionLocal.begin() as db_session:
                contract_ids = await self._next_batch(db_session, run.started_at)
            group_info: dict[int, dict] = {}
            if contract_ids:
                run.found_work = True
                with self._item_fetch_deadline(run_deadline):
                    batch = await self._fetch_items(contract_ids, run)
                group_info = await self._look_up_items(batch, run)
                with_items = await self._store(batch, run)
                await self._alert_watchers(with_items)
            await self._fill_taxonomy_names(group_info, run)
            if run.stopped or not contract_ids:
                return

    @contextmanager
    def _item_fetch_deadline(self, run_deadline: Deadline) -> Iterator[None]:
        """Hold ESI calls to the earlier deadline that item fetching has, for one block.

        Moving the client's own deadline is what keeps the reserve whole. A check between
        contracts would let one slow contract use up the time kept for type lookups.
        """
        self.esi_client.deadline = run_deadline.earlier_by(ITEM_FETCH_RESERVE_SECONDS)
        try:
            yield
        finally:
            self.esi_client.deadline = run_deadline

    async def _next_batch(
        self,
        db_session: AsyncSession,
        run_started_at: datetime,
        limit: int = ENRICHMENT_BATCH_SIZE,
    ) -> list[int]:
        """The contracts to enrich next, in order of how soon a user should see them.

        Public contracts are immutable, so a contract already enriched at the current
        version never needs re-fetching. A contract at any other status (PENDING_ITEMS from
        a failed fetch, ENRICHMENT_INCOMPLETE from degraded type resolution) is tried again
        once it is due.

        Due means due when the run started, not now. Every attempt that fails is given a
        later time than that, so no contract is attempted twice in one run.
        """
        enriched_before = or_(
            Contract.item_processing_status == "COMPLETED",
            Contract.enrichment_version > 0,
        )
        rows = await db_session.execute(
            select(Contract.contract_id)
            .where(
                *live_item_bearing_contracts(),
                or_(
                    Contract.item_processing_status != "COMPLETED",
                    Contract.enrichment_version != ENRICHMENT_VERSION,
                ),
                or_(
                    Contract.next_item_fetch_at.is_(None),
                    Contract.next_item_fetch_at <= run_started_at,
                ),
            )
            .order_by(
                enriched_before,
                Contract.item_fetch_attempts > 0,
                Contract.volume.desc().nulls_last(),
                Contract.contract_id,
            )
            .limit(limit)
        )
        return list(rows.scalars())

    async def _alert_watchers(self, contract_ids: Collection[int]) -> None:
        """Match the contracts against the watchlists now, without waiting for the next pass."""
        if not contract_ids:
            return
        try:
            await self.matcher.match_contracts(contract_ids)
        except Exception:
            logger.error(
                "Could not match %s enriched contracts against the watchlists; the next full "
                "pass will.",
                len(contract_ids),
                exc_info=True,
            )

    # --- storing a batch --------------------------------------------------------------

    @asynccontextmanager
    async def _write_transaction(self):
        """A transaction that no other writer of contracts runs beside. Commits on leaving."""
        async with self._write_lock, AsyncSessionLocal.begin() as db_session:
            yield db_session

    async def _store(self, batch: _ContractBatch, run: _EnrichmentRun) -> set[int]:
        """Store a batch and return the contracts whose items were stored.

        Whole when it can be, else one contract at a time, so that a value the database
        refuses costs its own contract only.
        """
        contract_ids = batch.contract_ids
        if not contract_ids:
            return set()
        run.attempted += len(contract_ids)
        with ingest_stage("persist_items"):
            try:
                async with self._write_transaction() as db_session:
                    await self._write(db_session, batch)
            except Exception:
                logger.warning(
                    "A batch of %s contracts could not be stored; storing them one at a time.",
                    len(contract_ids),
                    exc_info=True,
                )
            else:
                run.completed += len(batch.completed)
                return batch.with_items

            with_items: set[int] = set()
            for contract_id in contract_ids:
                if await self._store_alone(batch.only(contract_id), contract_id):
                    run.completed += contract_id in batch.completed
                    with_items |= batch.with_items & {contract_id}
                else:
                    run.met_a_fault = True
            return with_items

    async def _store_alone(self, batch: _ContractBatch, contract_id: int) -> bool:
        """Store one contract, or else put it off. Raises only if neither can be written."""
        try:
            async with self._write_transaction() as db_session:
                await self._write(db_session, batch)
        except Exception as e:
            logger.error(
                f"The items of contract {contract_id} could not be stored: {e}",
                exc_info=True,
            )
        else:
            return True
        async with self._write_transaction() as db_session:
            await self._put_off(db_session, {contract_id: LASTING_RETRY_SECONDS})
        return False

    async def _write(self, db_session: AsyncSession, batch: _ContractBatch) -> None:
        """Write a batch's items, ship flags, statuses and retry times."""
        await self._keep_stored_lookups(db_session, batch.items)
        for i in range(0, len(batch.items), ITEM_UPSERT_BATCH_SIZE):
            await bulk_upsert(
                db_session, ContractItem, batch.items[i : i + ITEM_UPSERT_BATCH_SIZE]
            )
        for chunk in chunk_ids(batch.ships):
            await db_session.execute(
                update(Contract)
                .where(Contract.contract_id.in_(chunk))
                .values(is_ship_contract=True)
            )
        await self._update_item_processing_status(db_session, batch)
        await self._put_off(db_session, batch.retry_seconds)

    async def _put_off(
        self, db_session: AsyncSession, retry_seconds: dict[int, int]
    ) -> None:
        """Count one more failed attempt for each contract, and set when the next is due."""
        now = datetime.now(timezone.utc)
        by_delay: dict[int, list[int]] = {}
        for contract_id, seconds in retry_seconds.items():
            by_delay.setdefault(seconds, []).append(contract_id)
        for first_delay, contract_ids in by_delay.items():
            # The column holds the attempts before this one, so a first failure doubles
            # nothing. The exponent is limited because power() overflows long after the
            # result has stopped mattering.
            seconds = func.least(
                first_delay
                * func.power(2, func.least(Contract.item_fetch_attempts, 20)),
                MAX_RETRY_SECONDS,
            )
            for chunk in chunk_ids(contract_ids):
                await db_session.execute(
                    update(Contract)
                    .where(Contract.contract_id.in_(chunk))
                    .values(
                        item_fetch_attempts=Contract.item_fetch_attempts + 1,
                        next_item_fetch_at=now
                        + func.make_interval(0, 0, 0, 0, 0, 0, seconds),
                    )
                )

    async def _keep_stored_lookups(
        self, db_session: AsyncSession, items: list[dict]
    ) -> None:
        """Give each item whose type or group lookup failed the values stored for it and its type.

        Without this the upsert would write "could not tell" over an answer. Filled in per
        failed lookup rather than by keeping every NULL, because a lookup that succeeded may
        itself answer NULL: a non-ship has no `category`, an unmarketed type no market group.
        """
        unresolved = {
            item["record_id"]: item
            for item in items
            if item["type_name"] is None or item["category_id"] is None
        }
        for chunk in chunk_ids(unresolved):
            rows = await db_session.execute(
                select(ContractItem.__table__).where(ContractItem.record_id.in_(chunk))
            )
            for stored in rows.mappings():
                item = unresolved[stored["record_id"]]
                if item["type_id"] != stored["type_id"]:
                    continue
                if item["type_name"] is None:
                    item["type_name"] = stored["type_name"]
                # Every type has a group, so one without came from no usable answer.
                if item["group_id"] is None:
                    item["group_id"] = stored["group_id"]
                    item["market_group_id"] = stored["market_group_id"]
                # A category belongs to a group, so it is kept only while the group is the same.
                if (
                    item["category_id"] is None
                    and item["group_id"] == stored["group_id"]
                ):
                    item["category_id"] = stored["category_id"]
                    item["category"] = stored["category"]

    async def _update_item_processing_status(
        self, db_session: AsyncSession, batch: _ContractBatch
    ) -> None:
        """Record per-contract item enrichment outcome on the Contract rows."""
        for chunk in chunk_ids(batch.completed):
            await db_session.execute(
                update(Contract)
                .where(Contract.contract_id.in_(chunk))
                .values(
                    item_processing_status="COMPLETED",
                    enrichment_version=ENRICHMENT_VERSION,
                    item_fetch_attempts=0,
                    next_item_fetch_at=None,
                )
            )
        # A completed contract's ship verdict is authoritative in BOTH directions, so
        # it may clear the flag as well as set it: without this the flag is monotonic
        # and a false positive from a past enrichment bug survives every re-enrichment,
        # which is precisely what an ENRICHMENT_VERSION bump is meant to repair.
        # "Could not tell" never reaches here to begin with: an unresolved category
        # makes the contract incomplete, and completed excludes incomplete. That
        # is what keeps a degraded group lookup — which reads as "not a ship" while the
        # type_name still resolves — from stripping correct flags off the ships-only
        # default view during an ESI blip.
        for chunk in chunk_ids(batch.completed - batch.ships):
            await db_session.execute(
                update(Contract)
                .where(Contract.contract_id.in_(chunk))
                .values(is_ship_contract=False)
            )
        for chunk in chunk_ids(batch.incomplete):
            await db_session.execute(
                update(Contract)
                .where(Contract.contract_id.in_(chunk))
                .values(item_processing_status="ENRICHMENT_INCOMPLETE")
            )
        if batch.incomplete:
            logger.info(
                f"{len(batch.incomplete)} contracts left ENRICHMENT_INCOMPLETE "
                "(item type or category resolution degraded)."
            )

    # --- asking ESI -------------------------------------------------------------------

    async def _fetch_items(
        self, contract_ids: Iterable[int], run: _EnrichmentRun
    ) -> _ContractBatch:
        """Fetch contracts' items from ESI. A batch holding them, and the fetches that failed.

        A per-contract fetch failure is isolated: that contract is put off and the run
        continues. Each contract asked for its items is counted once, under one of
        ITEM_FETCH_RESULTS, in the metric and in the run.

        Stops when the time for item fetching is up, or when ESI's rate limits hold it back
        for longer than the client will wait. The contracts left over, one whose
        fetch was cut short included, are not in the batch and are not counted: nothing was
        learned about them, and the next run fetches them. A contract that ESI itself was too
        slow with is a failure like any other, so that it cannot use up every run.
        """
        contract_ids = list(contract_ids)
        batch = _ContractBatch()
        empty_contracts = 0
        with ingest_stage("fetch_items"):
            for position, contract_id in enumerate(contract_ids):
                try:
                    payload = await self.esi_client.get_contract_items(contract_id)
                    items = [_item_row(contract_id, item) for item in payload]
                except ESIWorkStoppedError as e:
                    logger.warning(
                        "Item fetching stopped with %s contracts left for the next run: %s",
                        len(contract_ids) - position,
                        e,
                    )
                    run.stopped = True
                    break
                except Exception as e:
                    logger.error(
                        f"Failed to fetch items for contract {contract_id}: {e}",
                        exc_info=True,
                    )
                    result = _failed_item_fetch_result(e)
                    batch.retry_seconds[contract_id] = _first_retry_seconds(e)
                    run.met_a_fault = run.met_a_fault or result == "failed"
                else:
                    batch.items.extend(items)
                    result = "complete" if items else "empty"
                    if not items:
                        empty_contracts += 1
                        batch.retry_seconds[contract_id] = LASTING_RETRY_SECONDS
                    ingest_items_fetched_total.inc(len(items))
                run.item_fetch_results[result] += 1
                ingest_contract_item_fetches_total.labels(result).inc()
        if empty_contracts:
            logger.warning(
                f"{empty_contracts} contracts returned zero items and were not "
                "marked COMPLETED (an item_exchange/auction contract cannot be empty); "
                "they stay in the item re-fetch set."
            )
        return batch

    async def _look_up(
        self, kind: str, fetch: Callable, ids: Iterable[int], run: _EnrichmentRun
    ) -> tuple[dict[int, dict], set[int]]:
        """Resolve ids to their ESI objects, asking for each at most once per run.

        Returns the objects, and the ids that a limit of our own kept from being asked
        for, which also ends the run. An id in neither got no usable answer.
        """
        ids = set(ids)
        unanswered = run.unanswered.setdefault(kind, set())
        stopped_ids: set[int] = set()
        payloads = await resolve_esi_objects(fetch, ids - unanswered, kind, stopped_ids)
        unanswered |= ids - payloads.keys() - stopped_ids
        run.stopped = run.stopped or bool(stopped_ids)
        return payloads, stopped_ids

    async def _fill_taxonomy_names(
        self, group_info: dict[int, dict], run: _EnrichmentRun
    ) -> None:
        """Persist dogma names for the taxonomy option list (spec §5.2). Never raises.

        Group names ride payloads enrichment already fetched. Category names need
        the one ESI call this feature adds — issued cache-first, because the set is
        tiny and immutable, so steady state fetches zero categories.

        Both levels consider this batch's payloads PLUS every id observed on stored
        items that has no cache row yet. That second source is what makes the cache
        self-healing: a COMPLETED contract is not fetched again, so its payloads never
        reach this writer again, and a name whose first fetch failed (or a group payload
        that arrived nameless) would otherwise stay absent until some unrelated contract
        happened to carry it.

        Apart from the batch it follows, and in transactions of its own that are closed
        before each call to ESI: a wait for ESI must neither delay an alert nor hold a
        connection.
        """
        try:
            await self._store_names("group", group_info)
            # Groups get the same DB-observed retry as categories: a payload that
            # carried category_id but no name resolved its item (so the contract is
            # COMPLETED and skipped forever) while writing no cache row above.
            missing_groups = await self._ids_without_a_name("group", set())
            repaired, _ = await self._look_up(
                "Group", self.esi_client.get_universe_group, missing_groups, run
            )
            await self._store_names("group", repaired)
            # The categories of repaired groups join the fetch set so a repaired group
            # never dangles without its parent's name.
            category_ids = {
                info["category_id"]
                for info in (group_info | repaired).values()
                if info.get("category_id") is not None
            }
            missing_categories = await self._ids_without_a_name(
                "category", category_ids
            )
            categories, _ = await self._look_up(
                "Category",
                self.esi_client.get_universe_category,
                missing_categories,
                run,
            )
            await self._store_names("category", categories)
        except Exception:
            logger.error(
                "Could not fill the taxonomy name cache; the next batch tries again.",
                exc_info=True,
            )

    async def _ids_without_a_name(self, kind: str, ids: set[int]) -> set[int]:
        """These ids, and those of every stored item, that the name cache does not hold."""
        observed_ids = (
            _observed_group_ids if kind == "group" else _observed_category_ids
        )
        async with AsyncSessionLocal.begin() as db_session:
            ids = ids | await observed_ids(db_session)
            if not ids:
                return set()
            cached = await db_session.execute(
                select(EsiTaxonomyCache.esi_id).where(
                    EsiTaxonomyCache.kind == kind,
                    EsiTaxonomyCache.esi_id.in_(sorted(ids)),
                )
            )
            return ids - set(cached.scalars())

    async def _store_names(self, kind: str, payloads: dict[int, dict]) -> None:
        """Cache the names these group or category payloads carry."""
        now = datetime.now(timezone.utc)
        rows = [
            {
                "kind": kind,
                "esi_id": esi_id,
                "name": payload["name"],
                "parent_category_id": (
                    payload.get("category_id") if kind == "group" else None
                ),
                "fetched_at": now,
            }
            for esi_id, payload in payloads.items()
            if payload.get("name") is not None
        ]
        if rows:
            async with AsyncSessionLocal.begin() as db_session:
                await bulk_upsert(db_session, EsiTaxonomyCache, rows)

    SHIP_CATEGORY_ID = 6  # EVE static category: Ship

    async def _look_up_items(
        self, batch: _ContractBatch, run: _EnrichmentRun
    ) -> dict[int, dict]:
        """Resolve type -> group -> category for the batch's items, and judge each contract.

        ESI static data, cached in Valkey, so repeat runs are near-free. Enriches the item
        dicts in place (type_name, market_group_id, category, group_id, category_id), sorts
        the contracts into completed and incomplete, and notes those whose INCLUDED items
        contain a ship (EVE category 6). Returns the group payloads by group_id: they carry
        the group names and owning categories on to the name cache, which would otherwise
        need a second fan-out over the same ids.

        A lookup that ESI fails leaves its contract incomplete, to be tried again later. One
        that a limit of our own kept from being made says nothing about its contract. Such a
        contract is taken out of the batch, so its row, status and ship flag stay as they
        are, unless another of its lookups did fail.
        """
        if not batch.items:
            return {}

        with ingest_stage("enrich"):
            type_info, stopped_type_ids = await self._look_up(
                "Type",
                self.esi_client.get_universe_type,
                {item["type_id"] for item in batch.items},
                run,
            )
            group_ids = {
                info["group_id"]
                for info in type_info.values()
                if info.get("group_id") is not None
            }
            group_info, stopped_group_ids = await self._look_up(
                "Group", self.esi_client.get_universe_group, group_ids, run
            )

        fetched_contract_ids = {item["contract_id"] for item in batch.items}
        stopped_contract_ids: set[int] = set()
        for item in batch.items:
            info = type_info.get(item["type_id"]) or {}
            group = group_info.get(info.get("group_id")) or {}
            is_ship = group.get("category_id") == self.SHIP_CATEGORY_ID
            # Keys must be uniform across every dict for the bulk upsert.
            item["type_name"] = info.get("name")
            item["market_group_id"] = info.get("market_group_id")
            item["category"] = "ship" if is_ship else None
            # The taxonomy ids the ship flag already walked past, kept for the
            # category/group filter families. No extra ESI call: both payloads
            # are in hand.
            item["group_id"] = info.get("group_id")
            item["category_id"] = group.get("category_id")
            # Only INCLUDED items decide the flag, so only they classify the contract.
            if is_ship and item["is_included"]:
                batch.ships.add(item["contract_id"])
            # A NULL category_id means the category is UNKNOWN, not "not a ship": the
            # group fetch failed, the payload arrived without a category_id, or the
            # type carried no group_id. Testing the resolved value rather than the
            # group dict is what covers that middle shape — a non-empty group payload
            # missing category_id would otherwise read as success and stamp the
            # contract COMPLETED with a permanently NULL category.
            # Every item counts here, included or not: the requested side is rendered
            # and summarized by category, so a NULL there is a blank half of the
            # contract, not a missing badge. The ship-flag branch above stays
            # offered-only — only included items decide what the contract IS.
            if item["type_name"] is None or item["category_id"] is None:
                was_stopped = (
                    item["type_id"] in stopped_type_ids
                    or item["group_id"] in stopped_group_ids
                )
                unresolved = stopped_contract_ids if was_stopped else batch.incomplete
                unresolved.add(item["contract_id"])

        stopped_contract_ids -= batch.incomplete
        if stopped_contract_ids:
            logger.warning(
                "The items of %s contracts were not stored, because looking up their types "
                "was stopped; they are tried again next run.",
                len(stopped_contract_ids),
            )
            batch.items = [
                item
                for item in batch.items
                if item["contract_id"] not in stopped_contract_ids
            ]
            batch.ships -= stopped_contract_ids
        # COMPLETED must not imply more than it says: a contract whose type or category did
        # not resolve would be withheld from every later run, silently unenriched with no
        # route back.
        batch.completed = fetched_contract_ids - batch.incomplete - stopped_contract_ids
        for contract_id in batch.incomplete:
            batch.retry_seconds[contract_id] = LASTING_RETRY_SECONDS
        run.met_a_fault = run.met_a_fault or bool(batch.incomplete)
        return group_info
