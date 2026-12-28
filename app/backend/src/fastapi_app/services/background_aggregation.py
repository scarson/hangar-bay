import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import List
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import Settings  # Settings type for hinting
from ..core.deadline import Deadline
from ..core.esi_client_class import ESIClient  # ESIClient class for type hint
from ..core.metrics import (
    contracts_skipped_total,
    ingest_run_duration_seconds,
    last_ingest_success_timestamp,
)

from ..db import AsyncSessionLocal
from ..models.contracts import Contract  # Models
from ..schemas.contracts import ContractType
# Removed incorrect import: from ..services.esi_client import ESIClient as ESIClientService
from .db_upsert import bulk_upsert, chunk_ids  # Upsert utility
from .esi_lookups import resolve_esi_objects
from .ingestion_stage import ingest_stage
from .job_limits import DISCOVERY_LIMITS, time_limit
from .job_lock import ConcurrencyLockError, job_lock
from .route_graph import UNKNOWN_ROUTE, solar_system_map

logger = logging.getLogger(__name__)

# Lock key for Redis to ensure only one discovery job runs at a time.
DISCOVERY_LOCK_KEY = "hangar-bay:discovery:lock"
# Freshness record for the last discovery run (design spec §8.2): JSON
# {finished_at, outcome, regions_ok, regions_failed, last_success_at}, no TTL —
# overwritten each run; lost on cache restart, which self-heals within one tick.
INGEST_LAST_RUN_KEY = "hangar-bay:ingest:last_run"

# Rows per upsert statement, sized against the same 32767 bind-parameter ceiling.
# Contract rows supply ~28 columns, so 500 rows bind ~14,000 parameters. Item rows are of
# another width and have a constant of their own (services/contract_enrichment.py).
CONTRACT_UPSERT_BATCH_SIZE = 500

# EVE assigns NPC stations (and the conquerable outposts sharing their ESI route) ids
# in [60,000,000, 64,000,000). GET /v2/universe/stations/ answers for those without a
# token. Player-owned Upwell structures fall outside the range and have no tokenless
# route, so they are never requested: a guaranteed-401 lookup would spend ESI error
# budget (100 errors/60s buys a 420) on a location it still could not resolve.
NPC_STATION_ID_MIN = 60_000_000
NPC_STATION_ID_MAX = 64_000_000


class MalformedContractDate(ValueError):
    """A date ESI marks REQUIRED could not be parsed, named down to the field.

    Carries the contract id and the field so the log line can say which contract and
    which date, rather than only the offending string — a bare ValueError leaves an
    operator unable to aim the one workaround available to them (dropping the region
    from AGGREGATION_REGION_IDS), because nothing in it names a region or a contract.
    """

    def __init__(self, contract_id, field: str, detail: str):
        # Every argument goes to super() so the exception survives pickle/copy with its
        # fields intact; the readable form is built in __str__ rather than baked into
        # args, which would make the round-tripped copy carry a different message.
        super().__init__(contract_id, field, detail)
        self.contract_id = contract_id
        self.field = field
        self.detail = detail

    def __str__(self) -> str:
        return f"contract {self.contract_id}: unparseable {self.field}: {self.detail}"


def _parse_esi_datetime(date_string: str | None) -> datetime | None:
    """Parse ESI's ISO 8601 date strings into datetime objects."""
    if date_string is None:
        return None
    # ESI dates are like "2024-05-20T14:47:32Z". The 'Z' means UTC.
    # fromisoformat handles this correctly if we replace 'Z' with '+00:00'.
    return datetime.fromisoformat(date_string.replace("Z", "+00:00"))


# Every way a JSON value can fail to be a readable date. Narrower than this and the
# isolation is only about unparseable STRINGS: an absent key raises KeyError, and a
# number or a list raises AttributeError on `.replace()` — each of which aborts the run
# exactly as the string case used to, under a different traceback.
_UNREADABLE_DATE_ERRORS = (AttributeError, KeyError, TypeError, ValueError)


def _parse_required_esi_datetime(contract: dict, field: str) -> datetime:
    """Parse a date the contract cannot be stored without, naming it if it fails.

    Both required dates back NOT NULL columns and `date_expired` is the liveness
    predicate and the default sort, so there is no honest value to substitute for an
    unparseable one — the caller drops the contract instead.

    An explicit `null` is treated as malformed rather than passed along: it parses
    cleanly to None and would then fail the NOT NULL insert, which aborts the whole
    transaction — the outage this policy exists to prevent, reached from inside the
    parser that is supposed to prevent it.
    """
    try:
        parsed = _parse_esi_datetime(contract[field])
    except _UNREADABLE_DATE_ERRORS as exc:
        raise MalformedContractDate(contract.get("contract_id"), field, str(exc)) from exc
    if parsed is None:
        raise MalformedContractDate(
            contract.get("contract_id"), field, "required date is null or absent"
        )
    return parsed


def _parse_optional_esi_datetime(date_string) -> datetime | None:
    """Parse a date whose column is nullable, serving NULL when it cannot be read.

    Only `date_completed` qualifies: ESI marks it optional, the public route never
    sends it at all, and no read path consults it. A contract is not worth withholding
    from the site over a field that would have been NULL had ESI simply omitted it.
    """
    try:
        return _parse_esi_datetime(date_string)
    except _UNREADABLE_DATE_ERRORS:
        logger.warning("Unreadable optional date %r; storing NULL.", date_string)
        return None


def _collect_resolvable_ids(contracts: List[dict]) -> list[int]:
    """Collect the unique issuer/corporation/location IDs resolvable to names."""
    issuer_ids = {c['issuer_id'] for c in contracts}
    corporation_ids = {c['issuer_corporation_id'] for c in contracts}
    start_location_ids = {c.get('start_location_id') for c in contracts if c.get('start_location_id')}
    end_location_ids = {c.get('end_location_id') for c in contracts if c.get('end_location_id')}

    all_ids_to_resolve = list(
        issuer_ids.union(corporation_ids).union(start_location_ids).union(end_location_ids)
    )

    # Player-owned structures have IDs > 10^11 and are not resolvable
    # by the public /universe/names/ endpoint. We filter them out.
    original_id_count = len(all_ids_to_resolve)
    all_ids_to_resolve = [
        id_ for id_ in all_ids_to_resolve if id_ < 100_000_000_000
    ]
    filtered_count = len(all_ids_to_resolve)
    if original_id_count > filtered_count:
        logger.info(f"Filtered out {original_id_count - filtered_count} unresolvable structure IDs.")
    return all_ids_to_resolve


def _npc_station_ids(contracts: List[dict]) -> set[int]:
    """The distinct start and end locations /universe/stations/ can answer for."""
    return {
        location_id
        for contract in contracts
        for location_id in (contract.get("start_location_id"), contract.get("end_location_id"))
        if location_id is not None
        and NPC_STATION_ID_MIN <= location_id < NPC_STATION_ID_MAX
    }


# Denormalized display names re-resolve from /universe/names on every sighting,
# and the ESI client swallows per-chunk failures into a partial map — so a
# degraded run supplies NULL for anything it couldn't resolve. These columns
# upsert with preserve_on_null so that NULL keeps the last resolved value
# instead of blanking it until the next successful run (F008 decision log D10).
NAME_COLUMNS_PRESERVED_ON_NULL = frozenset({
    "start_location_name",
    "end_location_name",
    "issuer_name",
    "issuer_corporation_name",
})


def _build_contract_rows(
    contracts: List[dict],
    id_to_name_map: dict,
    station_to_system: dict[int, int] | None = None,
    seen_at: datetime | None = None,
) -> list[dict]:
    """Transform ESI contract payloads into Contract upsert rows, enriched with names.

    Every row carries the SAME seen_at for the whole run: a contract is judged present
    by matching the newest stamp in its region, which only works if one run writes one
    value. The upsert copies mapped columns on conflict, so re-sighting restamps.

    A contract whose REQUIRED dates cannot be parsed is dropped from the batch rather
    than taking the batch with it. `_fetch_regions` concatenates every page of every
    configured region before a single call here, so an exception escaping this function
    discards the whole run's ingest — and the same contract would re-fail every run for
    as long as it stayed listed, which for a public contract is up to two weeks.
    Skips are counted and named (see MalformedContractDate) so the loss is visible.
    """
    seen_at = seen_at or datetime.now(timezone.utc)
    station_to_system = station_to_system or {}
    rows = []
    for contract in contracts:
        try:
            rows.append(
                _build_one_contract_row(
                    contract, id_to_name_map, station_to_system, seen_at
                )
            )
        except MalformedContractDate as exc:
            contracts_skipped_total.labels(reason="malformed_date").inc()
            logger.warning("Skipping contract with an unreadable date: %s", exc)
    return rows


def _build_one_contract_row(
    c: dict,
    id_to_name_map: dict,
    station_to_system: dict[int, int],
    seen_at: datetime,
) -> dict:
    """One contract's upsert row. Raises MalformedContractDate if a required date is unreadable."""
    start_system_id = station_to_system.get(c.get("start_location_id"))
    end_system_id = station_to_system.get(c.get("end_location_id"))
    jumps = (
        solar_system_map().jump_counts(start_system_id, end_system_id)
        if c["type"] == ContractType.courier.value
        else UNKNOWN_ROUTE
    )
    return (
        {
            "contract_id": c["contract_id"],
            "issuer_id": c["issuer_id"],
            "issuer_corporation_id": c["issuer_corporation_id"],
            "start_location_id": c.get("start_location_id"),
            # NULL for anything the station route cannot answer for — chiefly
            # player-owned structures. The system_ids filter is honest about that
            # gap rather than silent: the list response publishes how many rows it
            # excluded for want of a system.
            "start_location_system_id": start_system_id,
            "start_location_region_id": c.get("_hb_region_id"),
            "end_location_id": c.get("end_location_id"),
            "end_location_system_id": end_system_id,
            "type": c["type"],  # Direct mapping - field names now match
            "status": c.get("status", "unknown"),
            "title": c.get("title"),
            "for_corporation": c.get("for_corporation", False),
            "date_issued": _parse_required_esi_datetime(c, "date_issued"),
            "date_expired": _parse_required_esi_datetime(c, "date_expired"),
            "date_completed": _parse_optional_esi_datetime(c.get("date_completed")),
            "price": c.get("price"),
            "collateral": c.get("collateral", 0.0),  # Default to 0.0 if null
            "last_seen_at": seen_at,
            "reward": c.get("reward"),
            "volume": c.get("volume"),
            "buyout": c.get("buyout"),
            "days_to_complete": c.get("days_to_complete"),
            # Plain copy on conflict, NULL included: the counts follow from the two systems
            # above and a static map, so a NULL means this route has no known count, never
            # that a lookup failed and the stored one still holds (SQLA-5).
            "shortest_jumps": jumps.shortest,
            "high_sec_jumps": jumps.high_sec_only,
            # Denormalized data for search performance
            "start_location_name": id_to_name_map.get(c.get("start_location_id")),
            "end_location_name": id_to_name_map.get(c.get("end_location_id")),
            "issuer_name": id_to_name_map.get(c.get('issuer_id')),
            "issuer_corporation_name": id_to_name_map.get(c.get('issuer_corporation_id')),
            # is_ship_contract, item_processing_status and enrichment_version are
            # deliberately ABSENT: they are maintained by item enrichment, and the
            # upsert copies every mapped column on conflict — including them here
            # decayed ship flags to False whenever a re-sighted contract
            # skipped re-enrichment, and would likewise reset a stamped
            # enrichment_version to 0 on every re-sighting, re-queueing the corpus
            # forever. Column defaults cover fresh inserts.
        }
    )


@dataclass
class _DiscoveryRun:
    """What one discovery run has done so far, for reporting it however it ends."""

    started_at: float
    regions_ok: int = 0
    regions_failed: int = 0
    # "not started", "interrupted" while the commit is in progress, or "done".
    commit_state: str = "not started"
    ingested_nothing: bool = False


class ContractAggregationService:
    """
    Service responsible for aggregating public contract data from the ESI API
    and storing it in the local database.

    It stores the contracts alone. ContractEnrichmentService fetches their items, in a job
    of its own that may run at the same time. Both update rows of `contracts`, in different
    orders, which would deadlock. The asyncio.Lock they share prevents that, and is enough
    only because one process runs them both (pitfall DEPLOY-2).
    """

    def __init__(
        self,
        # session_factory: Callable[..., AbstractAsyncContextManager[AsyncSession]], # Removed
        # cache: Redis, # Removed cache client from constructor
        esi_client: ESIClient,
        settings: Settings,  # Settings will now be injected
        write_lock: asyncio.Lock,
    ):
        # self.session_factory = session_factory # Removed
        # self.cache = cache # Removed cache client attribute
        self.esi_client = esi_client
        self.settings = settings  # Assign the injected settings
        # Held while writing contracts, and by the enrichment job while it does the same.
        self._write_lock = write_lock

    @asynccontextmanager
    async def _concurrency_lock(self):
        """
        Hold the discovery lock for one run, or raise ConcurrencyLockError if it is taken.
        """
        try:
            async with job_lock(
                self.settings, DISCOVERY_LOCK_KEY, DISCOVERY_LIMITS.lock_ttl_seconds, "discovery"
            ) as redis_client:
                logger.info("Concurrency lock acquired for contract discovery.")
                # The live client is yielded so run-outcome recording (freshness) can
                # happen INSIDE the lock context, before release closes the client.
                try:
                    yield redis_client
                finally:
                    logger.info("Releasing concurrency lock for contract discovery.")
        except ConcurrencyLockError:
            logger.warning("Contract discovery job is already running. Skipping this run.")
            raise

    def _usable_region_ids(self) -> List[int] | None:
        """Validate the configured region list, or None when the run must be skipped.

        A non-list (or non-int-element) config is a deployment error and aborts at
        ERROR; an empty list is a benign no-op and skips at WARNING. Both bail out
        before the concurrency lock so a misconfigured deployment cannot occupy the
        lock slot.
        """
        current_region_ids = self.settings.AGGREGATION_REGION_IDS

        if not isinstance(current_region_ids, list) or not all(isinstance(x, int) for x in current_region_ids):
            logger.error(f"CRITICAL_ERROR_AGG_SERVICE: AGGREGATION_REGION_IDS is not a list of int: {current_region_ids!r} (type: {type(current_region_ids)}) Aborting aggregation.")
            return None

        if not current_region_ids:
            logger.warning("AGGREGATION_REGION_IDS is empty. Skipping aggregation.")
            return None

        return current_region_ids

    async def _fetch_regions(self, region_ids: List[int]) -> tuple[List[dict], int, int]:
        """Fetch public contracts for each region, returning (contracts, ok, failed).

        The counters feed the freshness record. A region is ok only when its whole list
        was read, which may be an empty one. Anything less is a fetch error, which
        isolates that one region without aborting the others: it contributes no
        contracts, so none of its stored ones is restamped and all of them stay listed.

        A region configured twice is read once. A contract that two regions list is kept
        under the one read first, because one upsert cannot write the same row twice.
        """
        all_contracts_data: List[dict] = []
        read_contract_ids: set[int] = set()
        regions_ok = 0
        regions_failed = 0

        for region_id in dict.fromkeys(region_ids):
            try:
                contracts_page = await self.esi_client.get_public_contracts(region_id)
                logger.info(f"Fetched {len(contracts_page)} contracts for region {region_id}.")
                listed = len(contracts_page)
                contracts_page = [
                    contract
                    for contract in contracts_page
                    if contract["contract_id"] not in read_contract_ids
                ]
                if len(contracts_page) != listed:
                    logger.warning(
                        "Region %s lists %s contracts already read from another region; "
                        "each is kept under the region read first.",
                        region_id, listed - len(contracts_page),
                    )
                read_contract_ids.update(c["contract_id"] for c in contracts_page)
                # ESI contract payloads carry no region; stamp the
                # fetch region so it survives into the DB (the
                # region_ids filter reads start_location_region_id).
                for contract_data in contracts_page:
                    contract_data["_hb_region_id"] = region_id
                all_contracts_data.extend(contracts_page)
                regions_ok += 1
            except Exception as e:
                logger.error(f"Failed to fetch contracts for region {region_id}: {e}", exc_info=True)
                regions_failed += 1

        return all_contracts_data, regions_ok, regions_failed

    def _apply_dev_limit(self, contracts: List[dict]) -> List[dict]:
        """Truncate the batch to AGGREGATION_DEV_CONTRACT_LIMIT when one is configured."""
        if self.settings.AGGREGATION_DEV_CONTRACT_LIMIT and self.settings.AGGREGATION_DEV_CONTRACT_LIMIT > 0:
            limit = self.settings.AGGREGATION_DEV_CONTRACT_LIMIT
            if len(contracts) > limit:
                logger.warning(f"DEV_MODE: Limiting contracts to process from {len(contracts)} to {limit}.")
                return contracts[:limit]
        return contracts

    async def run_discovery(self) -> bool:
        """Read every configured region's contracts and store them. Never raises.

        True when the contracts were committed, which is when there may be new ones for the
        enrichment job. No database session is open while it waits for ESI.
        """
        current_region_ids = self._usable_region_ids()
        if current_region_ids is None:
            return False

        try:
            async with self._concurrency_lock() as redis_client:  # Handles concurrent job runs
                return await self._run_under_lock(redis_client, current_region_ids)
        except ConcurrencyLockError:
            # This is expected if another job is running, so we just log and return.
            logger.info("Discovery job did not run due to existing concurrency lock.")
        except Exception as e:
            logger.error(f"An unexpected error occurred during contract discovery: {e}", exc_info=True)
            logger.info("Discovery run failed. Its database changes, if any, were rolled back.")
        return False

    async def _run_under_lock(self, redis_client, region_ids: List[int]) -> bool:
        """Run discovery within its hard limit and record how it went. True if it committed."""
        run = _DiscoveryRun(started_at=time.perf_counter())
        self.esi_client.deadline = Deadline.after(DISCOVERY_LIMITS.esi_budget_seconds)
        try:
            async with time_limit(DISCOVERY_LIMITS.hard_limit_seconds) as hard_limit:
                await self._discover(region_ids, run)
        except asyncio.CancelledError:
            # A shutdown. The transaction is stored whole or not at all, and only a
            # commit seen to finish counts as stored: one that was interrupted may
            # have landed, but claiming so could freshen the staleness clock over
            # data that was dropped.
            logger.warning(
                "Discovery run cancelled; commit of its database changes: %s.",
                run.commit_state,
            )
            await self._record_run_outcome(
                redis_client, run,
                forced_failure=run.ingested_nothing or run.commit_state != "done",
            )
            raise
        except Exception:
            # Any processing/commit/top-level abort is a failed run no matter
            # what the fetch counters say; record while the lock is still held.
            if hard_limit.expired():
                logger.error(
                    "Discovery run cut off after %ss; commit of its database changes: %s.",
                    DISCOVERY_LIMITS.hard_limit_seconds, run.commit_state,
                )
            await self._record_run_outcome(redis_client, run, forced_failure=True)
            raise
        # The transaction committed (or completed as a valid no-op — no region had any
        # contract); outcome derives from the counters. Outside the try, so that a
        # cancellation arriving here does not report the run a second time.
        await self._record_run_outcome(
            redis_client, run, forced_failure=run.ingested_nothing
        )
        return run.commit_state == "done"

    async def _discover(self, region_ids: List[int], run: _DiscoveryRun) -> None:
        """Sweep the regions, look up names and stations, and store every contract at once."""
        # Use the ESIClient as a context manager to ensure its http_client is initialized.
        async with self.esi_client:
            logger.info(f"Starting contract discovery for region IDs: {region_ids}")
            with ingest_stage("sweep"):
                contracts, run.regions_ok, run.regions_failed = await self._fetch_regions(region_ids)

            if not contracts:
                logger.info("No new contracts found across all specified regions.")
                return
            contracts = self._apply_dev_limit(contracts)
            with ingest_stage("resolve_names"):
                contract_values = await self._look_up_contract_rows(contracts)
            run.ingested_nothing = not contract_values

        # One transaction for all of them. The first contract stamped moves its region's
        # watermark, and until the rest are stamped too they would read as delisted.
        async with self._write_lock, AsyncSessionLocal() as db_session:
            await self._persist_contracts(db_session, contract_values)
            run.commit_state = "interrupted"
            await db_session.commit()
            run.commit_state = "done"
        logger.info("Public contract discovery run finished successfully and changes committed.")

        # Fetched contracts but stored none: the run ingested nothing, whatever the reason,
        # and reporting success would freshen the staleness clock over an empty write. The
        # realistic cause of wholesale rejection is an upstream FORMAT change, which
        # corrupts every contract at once rather than one — so this is the shape a silent
        # outage would actually take.
        if run.ingested_nothing:
            logger.error(
                "Fetched %s contracts and persisted none; recording this run as a failure.",
                len(contracts),
            )

    async def _record_run_outcome(
        self,
        redis_client,
        run: _DiscoveryRun,
        *,
        forced_failure: bool = False,
    ) -> None:
        """Report the finished run, write the freshness record (INGEST_LAST_RUN_KEY) and
        advance the success gauge.

        The run's duration and log line come first and do not depend on the cache.

        last_success_at survives failure records unchanged so staleness is always
        measured against the last real refresh. A failure of the outcome WRITE itself
        is logged and swallowed — freshness recording must never turn a successful
        ingest into a failed job.
        """
        ok, failed = run.regions_ok, run.regions_failed
        if forced_failure:
            outcome = "failure"
        else:
            outcome = "success" if failed == 0 and ok > 0 else ("partial" if ok > 0 else "failure")
        duration = time.perf_counter() - run.started_at
        ingest_run_duration_seconds.labels("discovery", outcome).observe(duration)
        logger.info("Discovery run finished: outcome=%s duration=%.1fs", outcome, duration)
        try:
            now = datetime.now(timezone.utc).isoformat()
            prior_raw = await redis_client.get(INGEST_LAST_RUN_KEY)
            prior_success = None
            if prior_raw:
                try:
                    prior_record = json.loads(prior_raw)
                    # Valid-but-non-object JSON (null, [], "str") is corrupt: treat as
                    # no-prior so this SET repairs the key instead of raising forever.
                    if isinstance(prior_record, dict):
                        prior_success = prior_record.get("last_success_at")
                except (ValueError, TypeError):
                    prior_success = None
            last_success_at = now if outcome in ("success", "partial") else prior_success
            await redis_client.set(INGEST_LAST_RUN_KEY, json.dumps({
                "finished_at": now,
                "outcome": outcome,
                "regions_ok": ok,
                "regions_failed": failed,
                "last_success_at": last_success_at,
            }))
            if outcome in ("success", "partial"):
                last_ingest_success_timestamp.set_to_current_time()
        except Exception:
            logger.warning("failed to record ingest outcome", exc_info=True)

    async def _look_up_contract_rows(self, contracts: List[dict]) -> List[dict]:
        """The database rows of a batch of contracts, with the names and systems they refer to.

        A contract that cannot be read is left out, so the rows may be fewer.
        """
        # Step 1: Collect all unique IDs from the current batch of contracts.
        all_ids_to_resolve = _collect_resolvable_ids(contracts)

        # Step 2: Resolve all IDs to names in a single batch operation.
        id_to_name_map = {}
        if all_ids_to_resolve:
            logger.info(f"Resolving {len(all_ids_to_resolve)} unique IDs to names.")
            id_to_name_map = await self.esi_client.resolve_ids_to_names(all_ids_to_resolve)
            logger.info(f"Successfully resolved {len(id_to_name_map)} names.")

        # Step 3: Resolve start locations to solar systems, then transform contracts
        # into the format for the database model, enriching with names and systems.
        station_to_system = await self._resolve_station_systems(contracts)
        return _build_contract_rows(contracts, id_to_name_map, station_to_system)

    async def _persist_contracts(
        self, db_session: AsyncSession, contract_values: List[dict]
    ) -> None:
        """Upsert the rows of a whole sweep, in the caller's transaction."""
        batch_size = CONTRACT_UPSERT_BATCH_SIZE
        total_contracts = len(contract_values)
        logger.info(f"Upserting {total_contracts} contracts in batches of {batch_size}.")

        with ingest_stage("persist_contracts"):
            for i in range(0, total_contracts, batch_size):
                batch = contract_values[i:i + batch_size]
                logger.info(f"Processing batch {i // batch_size + 1}/{(total_contracts + batch_size - 1) // batch_size} ({len(batch)} contracts)")
                await bulk_upsert(
                    db_session, Contract, batch,
                    preserve_on_null=NAME_COLUMNS_PRESERVED_ON_NULL,
                    # An older sweep can commit after a newer one, from another process.
                    # Lowering the stamps would hide every contract but the newest.
                    never_lowered={"last_seen_at"},
                )
                logger.info(f"Successfully upserted batch {i // batch_size + 1}.")

        logger.info(f"Finished upserting all {total_contracts} contracts.")

    async def _resolve_station_systems(self, contracts: List[dict]) -> dict[int, int]:
        """Map the batch's NPC stations — start and end alike — to their solar system ids.

        ESI's public contract payload carries a location id and no system id, so
        without this the system_ids filter has nothing to match. Station→system is
        static universe data: a pair resolved once is correct forever, which is why
        pairs already stored on contract rows are read back instead of re-fetched.

        Structures are absent from the result and their contracts keep a NULL system
        (see NPC_STATION_ID_MIN/MAX). A station whose lookup fails is likewise absent
        and gets retried next run, since no pair for it lands in the table.
        """
        station_ids = _npc_station_ids(contracts)
        if not station_ids:
            return {}

        async with AsyncSessionLocal() as db_session:
            station_to_system = await self._select_known_station_systems(db_session, station_ids)
        unresolved = station_ids - station_to_system.keys()
        if not unresolved:
            return station_to_system

        payloads = await resolve_esi_objects(
            self.esi_client.get_universe_station, unresolved, "Station"
        )
        for station_id, payload in payloads.items():
            # ESI omits fields rather than sending falsy ones (pitfall ESI-3), so an
            # absent system_id means unresolved — not system 0.
            system_id = payload.get("system_id")
            if system_id is not None:
                station_to_system[station_id] = system_id

        logger.info(
            f"Resolved {len(payloads)} new station→system pairs "
            f"({len(station_ids) - len(unresolved)} already known)."
        )
        return station_to_system

    async def _select_known_station_systems(
        self, db_session: AsyncSession, station_ids: set[int]
    ) -> dict[int, int]:
        """Station→system pairs already recorded on stored contracts, in either role.

        Makes the contracts table its own durable cache for a lookup whose answer never
        changes, so steady state costs zero station requests. It is also what keeps an
        ESI outage from blanking the filter: the upsert copies every supplied column on
        conflict, so a run that re-resolved from scratch and came back empty would write
        NULL over every system the site already knew — the same decay that skipped
        enrichment once inflicted on is_ship_contract. Both the start and the end column
        pair are read back for exactly that reason: a station known only as some contract's
        destination would otherwise be re-fetched forever, and blanked whenever the fetch
        failed.
        """
        known: dict[int, int] = {}
        for chunk in chunk_ids(station_ids):
            for location_column, system_column in (
                (Contract.start_location_id, Contract.start_location_system_id),
                (Contract.end_location_id, Contract.end_location_system_id),
            ):
                rows = await db_session.execute(
                    select(location_column, system_column)
                    .where(
                        location_column.in_(chunk),
                        system_column.is_not(None),
                    )
                    .distinct()
                )
                known.update({station_id: system_id for station_id, system_id in rows})
        return known
