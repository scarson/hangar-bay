# ABOUTME: Fetches the items of public contracts and works out what they are and hold.
# ABOUTME: Decides the ship flag and records on each contract how far its enrichment got.
import logging
from collections import Counter
from datetime import datetime, timezone
from typing import List

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import Settings
from ..core.esi_client_class import ESIClient
from ..core.exceptions import ESIRequestFailedError, ESIWorkStoppedError
from ..core.metrics import (
    ingest_contract_item_fetches_total,
    ingest_items_fetched_total,
)
from ..models.contracts import Contract, ContractItem, EsiTaxonomyCache
from ..schemas.contracts import ITEM_BEARING_CONTRACT_TYPES
from .db_upsert import bulk_upsert, chunk_ids
from .enrichment_version import ENRICHMENT_VERSION
from .esi_lookups import resolve_esi_objects

logger = logging.getLogger(__name__)


def _failed_item_fetch_result(error: Exception) -> str:
    """Whether ESI refused the contract itself ("gone") or the fetch simply failed."""
    if isinstance(error, ESIRequestFailedError) and error.status_code in (403, 404):
        return "gone"
    return "failed"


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
    """Reads contracts' items from ESI, looks up what they are, and stores the result."""

    def __init__(self, esi_client: ESIClient, settings: Settings):
        self.esi_client = esi_client
        self.settings = settings
        # Contracts whose items are stored as this process's ENRICHMENT_VERSION reads them
        # and lack only a type or group lookup that failed. Held in memory rather than on
        # the row: after a restart each is fetched once more, and nothing stored can be
        # wrong about which version fetched it. unresolved_after_run is what this becomes
        # if the run in progress commits.
        self.awaiting_lookups: set[int] = set()
        self.unresolved_after_run: set[int] = set()

    async def select_already_enriched(
        self, db_session: AsyncSession, contracts: List[dict]
    ) -> set[int]:
        """Return the contract IDs already enriched at the current ENRICHMENT_VERSION.

        Public contracts are immutable, so a contract already enriched at the current
        version never needs re-fetching. This is what turns a corpus-sized run into a
        churn-sized one. Reads back the status column that enrichment writes; a
        contract at any other status (PENDING_ITEMS from a failed fetch,
        ENRICHMENT_INCOMPLETE from degraded type resolution) is tried again, so transient
        failures keep recovering on the next run. Its items are fetched again too, unless
        select_items_awaiting_lookups finds them stored.
        """
        already_enriched: set[int] = set()
        for chunk in chunk_ids(c["contract_id"] for c in contracts):
            rows = await db_session.execute(
                select(Contract.contract_id).where(
                    Contract.contract_id.in_(chunk),
                    Contract.item_processing_status == "COMPLETED",
                    Contract.enrichment_version == ENRICHMENT_VERSION,
                )
            )
            already_enriched.update(rows.scalars())
        return already_enriched

    async def select_items_awaiting_lookups(
        self, db_session: AsyncSession, contracts: List[dict]
    ) -> list[dict]:
        """The stored items of the contracts that lack only a type or group lookup.

        Shaped like the rows fetch_item_rows returns, enrichment columns included, which
        looking them up again overwrites. This is what keeps a type ESI can never describe
        from costing an item fetch per contract on every run.
        """
        awaiting = {c["contract_id"] for c in contracts} & self.awaiting_lookups
        items: list[dict] = []
        for chunk in chunk_ids(awaiting):
            rows = await db_session.execute(
                select(ContractItem.__table__).where(
                    ContractItem.contract_id.in_(chunk)
                )
            )
            items.extend(dict(row) for row in rows.mappings())
        return items

    async def keep_stored_lookups(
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

    async def fetch_item_rows(
        self,
        contracts: List[dict],
        already_enriched: set[int],
        item_fetch_results: Counter[str] | None = None,
    ) -> tuple[list[dict], set[int]]:
        """Fetch contract items from ESI, returning the item rows and the contract IDs reached.

        A per-contract fetch failure is isolated: that contract is left out of the
        processed set and the run continues. Contracts in already_enriched are not
        fetched at all, and are likewise absent from the processed set — the status
        bookkeeping keys off that set, so their existing COMPLETED status stands.

        Each contract asked for its items is counted once, under one of
        ITEM_FETCH_RESULTS, in the metric and in item_fetch_results when given.

        Stops when the time for item fetching is up, or when ESI's rate limits hold it back
        for longer than the client will wait. The contracts left over, one whose
        fetch was cut short included, are neither processed nor counted: they keep their
        status, and the next run fetches them.
        """
        if item_fetch_results is None:
            item_fetch_results = Counter()
        all_items: List[dict] = []
        processed_contract_ids: set[int] = set()
        to_fetch = [
            contract
            for contract in contracts
            if contract["type"] in ITEM_BEARING_CONTRACT_TYPES
            and contract["contract_id"] not in already_enriched
        ]
        for position, contract in enumerate(to_fetch):
            try:
                items = await self.esi_client.get_contract_items(
                    contract["contract_id"]
                )
                processed_contract_ids.add(contract["contract_id"])
                logger.debug(
                    f"Fetched {len(items)} items for contract {contract['contract_id']}."
                )

                item_values = [
                    {
                        "record_id": i["record_id"],
                        "contract_id": contract["contract_id"],
                        "type_id": i["type_id"],
                        "quantity": i["quantity"],
                        "is_included": i["is_included"],
                        "is_singleton": i.get("is_singleton", False),
                        # ESI item payloads carry is_blueprint_copy; without this
                        # mapping the column stayed NULL and the is_bpc filter was
                        # dead on real data (same class as the ship-flag gap).
                        "is_blueprint_copy": i.get("is_blueprint_copy"),
                        "raw_quantity": i.get("raw_quantity"),
                        # Blueprint stats and the dynamic-item join key. A blueprint
                        # ORIGINAL omits `runs` rather than sending a sentinel, so
                        # absence must stay NULL (ESI-3).
                        "runs": i.get("runs"),
                        "material_efficiency": i.get("material_efficiency"),
                        "time_efficiency": i.get("time_efficiency"),
                        "item_id": i.get("item_id"),
                    }
                    for i in items
                ]
                all_items.extend(item_values)
                # Counted only once the rows are mapped: a row the mapping cannot read
                # makes this a failed fetch, and must not also have counted as complete.
                result = "complete" if item_values else "empty"
                ingest_items_fetched_total.inc(len(item_values))
            except ESIWorkStoppedError as e:
                logger.warning(
                    "Item fetching stopped with %s contracts left for the next run: %s",
                    len(to_fetch) - position,
                    e,
                )
                break
            except Exception as e:
                logger.error(
                    f"Failed to fetch items for contract {contract['contract_id']}: {e}",
                    exc_info=True,
                )
                result = _failed_item_fetch_result(e)
            item_fetch_results[result] += 1
            ingest_contract_item_fetches_total.labels(result).inc()

        return all_items, processed_contract_ids

    async def update_item_processing_status(
        self,
        db_session: AsyncSession,
        processed_contract_ids: set[int],
        all_items: list[dict],
        ship_contract_ids: set[int],
        incomplete_contract_ids: set[int],
    ) -> None:
        """Record per-contract item enrichment outcome on the Contract rows."""
        # item_processing_status must not imply enrichment SUCCESS: a contract
        # whose type/group resolution failed keeps NULL or last-known enrichment
        # (the graceful-degrade path), so a future consumer trusting 'COMPLETED' would
        # skip re-enriching a transiently-failed row. Mark COMPLETED only when every
        # fetched item resolved a type_name AND a category; the rest are
        # ENRICHMENT_INCOMPLETE. An unresolved category is a half-done enrichment
        # exactly like an unresolved type — it decides the ship flag and the
        # per-category rendering of both contract sides — and stamping it COMPLETED
        # would hand it to the skip, which withholds it from every later run:
        # silently unenriched with no route back.
        # incomplete_contract_ids records what this run failed to look up. The items
        # cannot show it, since they carry stored values where a lookup failed.
        # A contract that produced NO items cannot have succeeded: item_exchange and
        # auction contracts always carry at least one item. Excluding it from the
        # COMPLETED set means it is not recorded as successfully enriched, so it
        # remains in the re-fetch set. COMPLETED must mean the items were actually
        # fetched; a zero-item result must not claim success.
        contracts_with_items = {item["contract_id"] for item in all_items}
        empty_contract_ids = processed_contract_ids - contracts_with_items
        completed_contract_ids = (
            processed_contract_ids - incomplete_contract_ids - empty_contract_ids
        )
        for chunk in chunk_ids(completed_contract_ids):
            await db_session.execute(
                update(Contract)
                .where(Contract.contract_id.in_(chunk))
                .values(
                    item_processing_status="COMPLETED",
                    enrichment_version=ENRICHMENT_VERSION,
                )
            )
        # A completed contract's ship verdict is authoritative in BOTH directions, so
        # it may clear the flag as well as set it: without this the flag is monotonic
        # and a false positive from a past enrichment bug survives every re-enrichment,
        # which is precisely what an ENRICHMENT_VERSION bump is meant to repair.
        # "Could not tell" never reaches here to begin with: an unresolved category
        # makes the contract incomplete above, and completed excludes incomplete. That
        # is what keeps a degraded group lookup — which reads as "not a ship" while the
        # type_name still resolves — from stripping correct flags off the ships-only
        # default view during an ESI blip.
        non_ship_completed = completed_contract_ids - ship_contract_ids
        for chunk in chunk_ids(non_ship_completed):
            await db_session.execute(
                update(Contract)
                .where(Contract.contract_id.in_(chunk))
                .values(is_ship_contract=False)
            )
        for chunk in chunk_ids(incomplete_contract_ids):
            await db_session.execute(
                update(Contract)
                .where(Contract.contract_id.in_(chunk))
                .values(item_processing_status="ENRICHMENT_INCOMPLETE")
            )
        if incomplete_contract_ids:
            logger.info(
                f"{len(incomplete_contract_ids)} contracts left ENRICHMENT_INCOMPLETE "
                "(item type or category resolution degraded)."
            )
        if empty_contract_ids:
            logger.warning(
                f"{len(empty_contract_ids)} contracts returned zero items and were not "
                "marked COMPLETED (an item_exchange/auction contract cannot be empty); "
                "they stay in the item re-fetch set."
            )

    async def upsert_taxonomy_names(
        self, db_session: AsyncSession, group_info: dict[int, dict]
    ) -> None:
        """Persist dogma names for the taxonomy option list (spec §5.2).

        Group names ride payloads enrichment already fetched. Category names need
        the one ESI call this feature adds — issued cache-first, because the set is
        tiny and immutable, so steady state fetches zero categories.

        Both levels consider this run's payloads PLUS every id observed on stored
        items that has no cache row yet. That second source is what makes the cache
        self-healing: a contract stamped COMPLETED is withheld from the item
        re-fetch, so its payloads never reach this writer again, and a name whose
        first fetch failed (or a group payload that arrived nameless) would
        otherwise stay absent until some unrelated contract happened to carry it.
        """
        now = datetime.now(timezone.utc)
        group_rows = [
            {
                "kind": "group",
                "esi_id": group_id,
                "name": info["name"],
                "parent_category_id": info.get("category_id"),
                "fetched_at": now,
            }
            for group_id, info in group_info.items()
            if info.get("name") is not None
        ]
        if group_rows:
            await bulk_upsert(db_session, EsiTaxonomyCache, group_rows)

        # Groups get the same DB-observed retry as categories: a payload that
        # carried category_id but no name resolved its item (so the contract is
        # COMPLETED and skipped forever) while writing no cache row above.
        observed_groups = await _observed_group_ids(db_session)
        if observed_groups:
            cached_groups = set(
                (
                    await db_session.execute(
                        select(EsiTaxonomyCache.esi_id).where(
                            EsiTaxonomyCache.kind == "group",
                            EsiTaxonomyCache.esi_id.in_(sorted(observed_groups)),
                        )
                    )
                ).scalars()
            )
            missing_groups = observed_groups - cached_groups
            if missing_groups:
                group_payloads = await resolve_esi_objects(
                    self.esi_client.get_universe_group, missing_groups, "Group"
                )
                repair_rows = [
                    {
                        "kind": "group",
                        "esi_id": group_id,
                        "name": payload["name"],
                        "parent_category_id": payload.get("category_id"),
                        "fetched_at": now,
                    }
                    for group_id, payload in group_payloads.items()
                    if payload.get("name") is not None
                ]
                if repair_rows:
                    await bulk_upsert(db_session, EsiTaxonomyCache, repair_rows)
                # Their categories join the fetch set below so a repaired group
                # never dangles without its parent's name.
                group_info = dict(group_info)
                group_info.update(group_payloads)

        category_ids = {
            info["category_id"]
            for info in group_info.values()
            if info.get("category_id") is not None
        }
        category_ids |= await _observed_category_ids(db_session)
        if not category_ids:
            return
        cached = set(
            (
                await db_session.execute(
                    select(EsiTaxonomyCache.esi_id).where(
                        EsiTaxonomyCache.kind == "category",
                        EsiTaxonomyCache.esi_id.in_(sorted(category_ids)),
                    )
                )
            ).scalars()
        )
        missing = category_ids - cached
        if not missing:
            return
        payloads = await resolve_esi_objects(
            self.esi_client.get_universe_category, missing, "Category"
        )
        category_rows = [
            {
                "kind": "category",
                "esi_id": category_id,
                "name": payload["name"],
                "parent_category_id": None,
                "fetched_at": now,
            }
            for category_id, payload in payloads.items()
            if payload.get("name") is not None
        ]
        if category_rows:
            await bulk_upsert(db_session, EsiTaxonomyCache, category_rows)

    SHIP_CATEGORY_ID = 6  # EVE static category: Ship

    async def enrich_items_and_find_ships(
        self, item_values: List[dict], stopped_contract_ids: set[int] | None = None
    ) -> tuple[set[int], set[int], dict[int, dict]]:
        """Resolve type -> group -> category for fetched items (ESI static data,
        ETag-cached in Valkey, so repeat runs are near-free), enrich the item
        dicts in place (type_name, market_group_id, category, group_id,
        category_id), and return
        (ship_contract_ids, unresolved_category_contract_ids, group_info): the
        contract_ids whose INCLUDED items contain a ship (EVE category 6), those
        with ANY item whose category could not be determined, and the group
        payloads this run resolved, keyed by group_id.

        Resolution failures degrade gracefully: the item keeps NULL enrichment
        and the contract stays unflagged; the aggregation run never dies here.
        The second set is what keeps "not a ship" distinguishable from "we could
        not tell" — only the former may clear an existing flag. The third value
        carries the group names and owning categories on to the name cache, which
        would otherwise need a second fan-out over the same ids.

        stopped_contract_ids, when given, is filled with the contracts holding an item
        whose type or group a limit of our own kept from being looked up.
        """
        if not item_values:
            return set(), set(), {}

        stopped_type_ids: set[int] = set()
        stopped_group_ids: set[int] = set()
        type_info = await resolve_esi_objects(
            self.esi_client.get_universe_type,
            {item["type_id"] for item in item_values},
            "Type",
            stopped_type_ids,
        )

        group_ids = {
            info.get("group_id")
            for info in type_info.values()
            if info.get("group_id") is not None
        }
        group_info = await resolve_esi_objects(
            self.esi_client.get_universe_group, group_ids, "Group", stopped_group_ids
        )
        if stopped_contract_ids is not None:
            stopped_contract_ids.update(
                item["contract_id"]
                for item in item_values
                if item["type_id"] in stopped_type_ids
                or type_info.get(item["type_id"], {}).get("group_id")
                in stopped_group_ids
            )

        ship_contract_ids: set[int] = set()
        unresolved_category_contract_ids: set[int] = set()
        for item in item_values:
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
                ship_contract_ids.add(item["contract_id"])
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
            elif item["category_id"] is None:
                unresolved_category_contract_ids.add(item["contract_id"])
        return ship_contract_ids, unresolved_category_contract_ids, group_info
