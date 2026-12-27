"""Regression tests for the contract aggregation pipeline's field mapping.

Discovered during M1 Task 9 acceptance (2026-07-11): the aggregation loop
fetches contracts per region — the region ID is in hand at fetch time — but
never wrote it to Contract.start_location_region_id, leaving the column NULL
for ALL real ingested data. The region filter (part of the M1 minimum UI
surface) therefore matched nothing in production while every fixture-based
test passed (fixtures set the column by hand). See pitfall TEST-1 for the
general shape of this trap: the gap only shows up when the real pipeline,
not a hand-built fixture, writes the row.
"""

import asyncio
import json
import logging
import re
from collections.abc import Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import Select, Update, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

import fastapi_app.services.background_aggregation as bg_agg
import fastapi_app.services.contract_enrichment as contract_enrichment
import fastapi_app.services.db_upsert as db_upsert
import fastapi_app.services.esi_lookups as esi_lookups
import fastapi_app.services.job_lock as job_lock
from fastapi_app.core.esi_client_class import ESIClient, esi_route_label
from fastapi_app.core.esi_governor import ERROR_BUDGET_FLOOR, EsiGovernor, Lane
from fastapi_app.core.exceptions import ESIRequestFailedError
from fastapi_app.models.contracts import Contract, ContractItem, EsiTaxonomyCache
from fastapi_app.schemas.contracts import ITEM_BEARING_CONTRACT_TYPES, ContractType
from fastapi_app.services.background_aggregation import ContractAggregationService
from fastapi_app.services.contract_service import still_listed_by_esi
from fastapi_app.tests.clock_double import Clock, StandingStill
from fastapi_app.tests.lock_double import FakeLockRedis as _FakeLockRedis
from fastapi_app.tests.metric_samples import label_values, metric_value

pytestmark = pytest.mark.asyncio


def _recording_statements(session):
    """Capture the SQL constructs executed on `session` so a test can assert HOW MANY
    statements a chunked loop issued, not merely that every row eventually landed.

    Two different regressions live in every chunked loop here and they are invisible to
    each other. A loop that stops after its first chunk DROPS rows, which row assertions
    catch. A loop that was never chunked at all lands every row in one oversized
    statement — correct in a three-row fixture, and fatal at corpus scale where it blows
    asyncpg's 32767 bind-parameter ceiling and rolls back the run (TEST-11). Only a
    statement count catches the second, and it is the one these loops exist to prevent.
    """
    executed: list = []
    original = session.execute

    async def recording(statement, *args, **kwargs):
        executed.append(statement)
        return await original(statement, *args, **kwargs)

    session.execute = recording
    return executed, original


def _updates_setting(statements, column: str) -> list:
    """The recorded UPDATEs whose SET clause assigns `column`.

    Filtering by the assigned column rather than by SQL text keeps each loop's count
    separate: three UPDATE loops run over the same table in one pass, and a test that
    counted all of them would fail when a DIFFERENT loop changed its chunking.
    """
    return [
        s for s in statements
        if isinstance(s, Update) and column in s.compile().params
    ]


def _selects_reading(statements, column: str) -> list:
    """The recorded SELECTs that read `column` — how the station read-back is told
    apart from the enrichment-skip SELECT, which reads contract_id and chunks its own
    id list over the same table in the same pass."""
    return [
        s for s in statements
        if isinstance(s, Select)
        and column in {c.name for c in s.selected_columns}
    ]


def _make_service() -> ContractAggregationService:
    esi_client = MagicMock()
    esi_client.resolve_ids_to_names = AsyncMock(
        return_value={60003760: "Jita IV - Moon 4 - Caldari Navy Assembly Plant"}
    )
    # get_contract_items is exercised by other flows; keep it inert here.
    esi_client.get_contract_items = AsyncMock(return_value=[])
    # A resolvable default keeps captured logs free of "can't be awaited" warnings
    # from the taxonomy-name fan-out; tests that exercise failure paths override it.
    esi_client.get_universe_category = AsyncMock(return_value={"name": "Ship"})
    settings = MagicMock()
    # A run works out its deadline from these, and a mock cannot be compared with a number.
    settings.AGGREGATION_SCHEDULER_INTERVAL_SECONDS = 3600
    settings.AGGREGATION_RUN_BUDGET_SECONDS = 2700
    return ContractAggregationService(esi_client=esi_client, settings=settings)


async def test_process_contracts_persists_fetch_region_id(db_session: AsyncSession):
    """A contract fetched from region R must be stored with
    start_location_region_id == R (stamped by the fetch loop as _hb_region_id)."""
    service = _make_service()
    esi_contract = {
        "contract_id": 900001,
        "issuer_id": 1,
        "issuer_corporation_id": 1,
        "start_location_id": 60003760,
        "type": "item_exchange",
        "price": 1000000.0,
        "date_issued": "2026-07-01T00:00:00Z",
        "date_expired": "2026-07-08T00:00:00Z",
        "_hb_region_id": 10000002,
    }

    await service._process_contracts(db_session, [esi_contract])

    row = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id == 900001)
        )
    ).scalar_one()
    assert row.start_location_region_id == 10000002


async def test_process_contracts_without_region_stamp_stores_null(
    db_session: AsyncSession,
):
    """Contracts lacking the stamp (defensive path) store NULL, not garbage."""
    service = _make_service()
    esi_contract = {
        "contract_id": 900002,
        "issuer_id": 1,
        "issuer_corporation_id": 1,
        "start_location_id": 60003760,
        "type": "item_exchange",
        "price": 1000000.0,
        "date_issued": "2026-07-01T00:00:00Z",
        "date_expired": "2026-07-08T00:00:00Z",
    }

    await service._process_contracts(db_session, [esi_contract])

    row = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id == 900002)
        )
    ).scalar_one()
    assert row.start_location_region_id is None


def _ship_contract_dict(cid: int) -> dict:
    from datetime import datetime, timedelta, timezone

    # date_expired must stay in the FUTURE. The contracts list endpoint excludes expired
    # contracts, so a fixture pinned to a past date is invisible to any test that queries
    # over HTTP rather than reading rows directly — which is exactly how this helper's
    # original hardcoded 2026-07-08 expiry broke the is_bpc filter test the moment that
    # exclusion landed. Relative to now, so it cannot rot back into the past.
    live_expiry = datetime.now(timezone.utc) + timedelta(days=7)
    return {
        "contract_id": cid,
        "issuer_id": 1,
        "issuer_corporation_id": 1,
        "start_location_id": 60003760,
        "type": "item_exchange",
        "price": 1_000_000.0,
        "date_issued": "2026-07-01T00:00:00Z",
        "date_expired": live_expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "_hb_region_id": 10000002,
    }


async def test_process_contracts_flags_ships_and_resolves_type_names(
    db_session: AsyncSession,
):
    """F001/F002 enabler: is_ship_contract previously defaulted to False forever
    ('will be updated later' — later never came), so the ships-only default view
    matched nothing. Item processing must resolve type→group→category via ESI,
    enrich items (type_name, market_group_id, category), and flag contracts
    whose INCLUDED items contain a ship (EVE category 6)."""
    from fastapi_app.models.contracts import ContractItem

    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[
            {"record_id": 11, "type_id": 587, "quantity": 1, "is_included": True},
            {"record_id": 12, "type_id": 34, "quantity": 5000, "is_included": True},
        ]
    )
    service.esi_client.get_universe_type = AsyncMock(
        side_effect=lambda type_id: {
            587: {"name": "Tristan", "group_id": 25, "market_group_id": 1367},
            34: {"name": "Tritanium", "group_id": 18, "market_group_id": 1857},
        }[type_id]
    )
    service.esi_client.get_universe_group = AsyncMock(
        side_effect=lambda group_id: {
            25: {"name": "Frigate", "category_id": 6},
            18: {"name": "Mineral", "category_id": 4},
        }[group_id]
    )

    await service._process_contracts(db_session, [_ship_contract_dict(900101)])

    contract = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 900101))
    ).scalar_one()
    assert contract.is_ship_contract is True
    assert contract.item_processing_status == "COMPLETED"

    items = (
        (await db_session.execute(select(ContractItem).order_by(ContractItem.record_id)))
        .scalars()
        .all()
    )
    assert [item.type_name for item in items] == ["Tristan", "Tritanium"]
    assert items[0].category == "ship"
    assert items[1].category is None
    assert items[0].market_group_id == 1367


async def test_process_contracts_excluded_ship_does_not_flag(db_session: AsyncSession):
    """A ship that is merely ASKED FOR (is_included=False) must not make the
    contract a ship contract — only included ships count."""
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[{"record_id": 21, "type_id": 587, "quantity": 1, "is_included": False}]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Tristan", "group_id": 25, "market_group_id": 1367}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(900102)])

    contract = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 900102))
    ).scalar_one()
    assert contract.is_ship_contract is False


async def test_process_contracts_type_resolution_failure_degrades_gracefully(
    db_session: AsyncSession,
):
    """ESI type lookups can fail; items keep NULL enrichment and the contract
    stays unflagged rather than the whole aggregation run dying (assertion on
    the mechanism: rows still land — TEST-2 mechanism-over-symptom)."""
    from fastapi_app.models.contracts import ContractItem

    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[{"record_id": 31, "type_id": 99999, "quantity": 1, "is_included": True}]
    )
    service.esi_client.get_universe_type = AsyncMock(side_effect=RuntimeError("ESI down"))
    service.esi_client.get_universe_group = AsyncMock(side_effect=RuntimeError("ESI down"))

    await service._process_contracts(db_session, [_ship_contract_dict(900103)])

    contract = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 900103))
    ).scalar_one()
    assert contract.is_ship_contract is False
    # Enrichment failed for this contract's item, so its status must NOT claim
    # COMPLETED — a future consumer trusting COMPLETED would skip re-enriching it.
    assert contract.item_processing_status == "ENRICHMENT_INCOMPLETE"
    # ...and it must NOT carry the current enrichment stamp either. The stamp means
    # "enriched at this version"; stamping a degraded row would make the skip predicate
    # withhold it the moment anything repaired its status, stranding it unenriched.
    assert contract.enrichment_version == 0
    item = (
        await db_session.execute(
            select(ContractItem).where(ContractItem.record_id == 31)
        )
    ).scalar_one()
    assert item.type_name is None


async def test_reingestion_with_a_failed_item_fetch_keeps_ship_flag(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Regression: the contract upsert used to write is_ship_contract=False on
    every run, while a contract whose items were not re-read skipped enrichment — so
    ship flags decayed to False on the next aggregation cycle. The upsert must leave
    enrichment-maintained columns untouched on conflict.

    The version bump is what puts the contract back in the fetch set, so the item
    fetch is actually attempted: an already-enriched contract is skipped before ESI
    is asked at all. A failed fetch leaves the contract unenriched this cycle, so its
    stamp must stay at the old version — stamping the new one would claim an
    enrichment that never ran."""
    server = _EsiServer(item_pages={900104: [[_item_row(41, 587)]]})
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", AsyncMock())

    async with _service_over(server) as service:
        await service._process_contracts(db_session, [_ship_contract_dict(900104)])
        stamped_version = contract_enrichment.ENRICHMENT_VERSION
        assert await _enrichment_state(db_session, 900104) == (True, "COMPLETED", stamped_version)
        assert _loud_records(caplog) == []

        # Second run: same contract, re-queued by a version bump, items unreachable
        # until the client's retries are spent.
        monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", stamped_version + 1)
        server.item_pages[900104] = [_item_transport_failure]
        server.requests.clear()
        await service._process_contracts(db_session, [_ship_contract_dict(900104)])

    assert server.item_pages_requested(900104) == [1, 1, 1], (
        "the re-queued contract must actually reach ESI, or the failure is untested"
    )
    ship_flag, status, version = await _enrichment_state(db_session, 900104)
    assert ship_flag is True, "ship flag must survive a re-ingestion that read no items"
    assert status == "COMPLETED"
    assert version == stamped_version, (
        "a failed fetch enriches nothing, so the contract stays queued at the old version"
    )
    path = "/v1/contracts/public/items/900104/?page=1"
    assert _loud_records(caplog) == [
        *(
            (
                "fastapi_app.core.esi_client_class", "WARNING",
                f"Network error for {path} on attempt {n}/3: item transport unavailable",
            )
            for n in (1, 2, 3)
        ),
        (
            "fastapi_app.services.contract_enrichment", "ERROR",
            "Failed to fetch items for contract 900104: ESI request failed with status 0: "
            f"Network error for {path}: item transport unavailable",
        ),
    ]


async def test_id_list_updates_batch_across_the_chunk_boundary(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The post-enrichment is_ship_contract / item_processing_status UPDATEs must
    chunk their id lists (asyncpg 32767 bind-param cap). With the chunk size
    forced to 2 and THREE ship contracts, every contract must still be flagged
    and completed — i.e. the loop crosses the batch boundary (TEST-4 spirit).
    Before batching, one oversized IN() would have rolled back the whole run."""
    monkeypatch.setattr(db_upsert, "UPDATE_ID_CHUNK_SIZE", 2)

    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        side_effect=lambda cid: [{"record_id": cid, "type_id": 587, "quantity": 1, "is_included": True}]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Tristan", "group_id": 25, "market_group_id": 1367}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    cids = [900301, 900302, 900303]
    await service._process_contracts(db_session, [_ship_contract_dict(c) for c in cids])

    rows = (
        (await db_session.execute(select(Contract).where(Contract.contract_id.in_(cids))))
        .scalars()
        .all()
    )
    assert len(rows) == 3
    assert all(r.is_ship_contract is True for r in rows)
    assert all(r.item_processing_status == "COMPLETED" for r in rows)


async def test_lock_release_deletes_only_its_own_token():
    """Happy path: the holder acquires, then compare-and-deletes its own token."""
    store: dict = {}
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        service = _make_service()
        async with service._concurrency_lock():
            assert bg_agg.AGGREGATION_LOCK_KEY in store  # held during the run
        assert bg_agg.AGGREGATION_LOCK_KEY not in store  # released after


async def test_lock_ttl_exceeds_the_scheduler_interval():
    """The lock TTL is the mutual-exclusion window: if it is shorter than a real
    run, it expires mid-run and the next scheduler tick legally starts a second
    concurrent run (production 2026-07-23: a ~70-minute run overran a fixed
    1800s TTL). The TTL must strictly exceed the tick interval so the one
    overlapping tick always finds the lock held and skips."""
    store: dict = {}
    fake = _FakeLockRedis(store)
    with patch.object(job_lock.aioredis, "from_url", return_value=fake):
        service = _make_service()
        service.settings.AGGREGATION_SCHEDULER_INTERVAL_SECONDS = 3600
        async with service._concurrency_lock():
            pass
    assert fake.set_ttls[bg_agg.AGGREGATION_LOCK_KEY] > 3600


async def test_lock_ttl_follows_a_reconfigured_interval():
    """The window must track the configured interval — a constant merely raised
    above today's interval silently re-opens the gap when the interval grows."""
    store: dict = {}
    fake = _FakeLockRedis(store)
    with patch.object(job_lock.aioredis, "from_url", return_value=fake):
        service = _make_service()
        service.settings.AGGREGATION_SCHEDULER_INTERVAL_SECONDS = 7200
        async with service._concurrency_lock():
            pass
    assert fake.set_ttls[bg_agg.AGGREGATION_LOCK_KEY] > 7200


async def test_lock_release_does_not_delete_a_reacquired_lock(caplog):
    """If the TTL expires mid-run and a second runner reacquires the key, the
    first runner's finally must NOT delete the second runner's lock (fencing
    token mismatch), and it must warn — preventing cascading concurrent runs."""
    store: dict = {}
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        service = _make_service()
        with caplog.at_level("WARNING"):
            async with service._concurrency_lock():
                # Simulate our TTL expiring mid-run; another runner grabs the key.
                store[bg_agg.AGGREGATION_LOCK_KEY] = "second-runner-token"

    assert store.get(bg_agg.AGGREGATION_LOCK_KEY) == "second-runner-token"
    assert "token mismatch" in caplog.text


async def test_the_lock_is_released_when_the_locked_body_raises(caplog):
    """A run that dies inside the lock must still hand the lock back.

    Release-on-success is pinned; release after a FAILING body is not the same claim,
    and it is the one that matters — a lock left held by a crashed run blocks every
    later tick for a full TTL, so ingestion stops until the key expires. The
    freshness tests reach this path but assert on the freshness record, never on the
    key. Moving the release out of `finally` into the success path passes them all.
    """
    store: dict = {}
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        service = _make_service()
        with pytest.raises(RuntimeError, match="body blew up"):
            async with service._concurrency_lock():
                assert bg_agg.AGGREGATION_LOCK_KEY in store  # held while the body runs
                raise RuntimeError("body blew up")

    assert bg_agg.AGGREGATION_LOCK_KEY not in store
    assert "Releasing concurrency lock" in caplog.text


@pytest.mark.parametrize(
    "path", ["acquired_then_returned", "acquired_then_raised", "never_acquired"]
)
async def test_the_redis_client_is_closed_on_every_lock_path(path: str):
    """The lock creates its own Redis client per run, so it owns closing it.

    Three routes leave the context manager and each has to close: a clean body, a
    raising body, and the acquisition that never got the lock at all. The last is the
    easiest to lose, because it exits through a raise before the release branch and
    nothing else about that path is observable — the key belongs to another runner
    and is meant to be left alone. Leaking one connection per skipped tick is a slow
    exhaustion of Valkey's connection budget, which is a production symptom with no
    local reproduction.
    """
    already_held = {bg_agg.AGGREGATION_LOCK_KEY: "another-runners-token"}
    store: dict = already_held if path == "never_acquired" else {}
    fake = _FakeLockRedis(store)
    with patch.object(job_lock.aioredis, "from_url", return_value=fake):
        service = _make_service()
        if path == "never_acquired":
            with pytest.raises(job_lock.ConcurrencyLockError):
                async with service._concurrency_lock():
                    pass
        elif path == "acquired_then_raised":
            with pytest.raises(RuntimeError):
                async with service._concurrency_lock():
                    raise RuntimeError("body blew up")
        else:
            async with service._concurrency_lock():
                pass

    assert fake.aclose_calls == 1
    # And it must be the LAST thing the client is asked to do. A close followed by any
    # further command reopens the connection underneath it, so the client reads as
    # closed while the connection it owns is still leaked — which is the harm this test
    # is named for, and the count alone cannot see it.
    assert fake.ops[-1] == "aclose"


async def test_process_contracts_persists_bpc_flag_and_is_bpc_filter_matches(
    db_session: AsyncSession, client: AsyncClient
):
    """Ingestion must map ESI's is_blueprint_copy onto the item — it was dropped
    before, leaving the is_bpc filter dead on real data (same class as the
    ship-flag gap). Drives the full pipeline: ingest a BPC item, then match it
    over HTTP with ?is_bpc=true (TEST-1: prove the request-bound filter, not just
    the column)."""
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[
            {
                "record_id": 51,
                "type_id": 621,
                "quantity": 1,
                "is_included": True,
                "is_blueprint_copy": True,
                "raw_quantity": 10,
            }
        ]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Caracal Blueprint", "group_id": 105, "market_group_id": 2}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Cruiser Blueprint", "category_id": 9}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(900201)])
    await db_session.flush()

    item = (
        await db_session.execute(select(ContractItem).where(ContractItem.record_id == 51))
    ).scalar_one()
    assert item.is_blueprint_copy is True

    response = await client.get("/contracts/?is_bpc=true")
    assert response.status_code == 200
    matched_ids = [c["contract_id"] for c in response.json()["items"]]
    assert 900201 in matched_ids


async def test_item_fetch_failure_for_one_contract_does_not_abort_batch(db_session: AsyncSession):
    """One contract's item fetch raising must not prevent the other contract's
    items from landing, and the failed contract must never be marked processed."""
    service = _make_service()

    async def items_side_effect(contract_id):
        if contract_id == 910001:
            raise RuntimeError("simulated ESI items failure")
        return [{"record_id": 21, "type_id": 587, "quantity": 1, "is_included": True}]

    service.esi_client.get_contract_items = AsyncMock(side_effect=items_side_effect)
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 64}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )
    contracts = [
        dict(_ship_contract_dict(910001)),
        dict(_ship_contract_dict(910002)),
    ]

    await service._process_contracts(db_session, contracts)

    item_rows = (
        await db_session.execute(
            select(ContractItem).where(ContractItem.contract_id == 910002)
        )
    ).scalars().all()
    assert len(item_rows) == 1  # the healthy contract's items landed

    failed_row = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id == 910001)
        )
    ).scalar_one()
    healthy_row = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id == 910002)
        )
    ).scalar_one()
    # The model default is 'PENDING_ITEMS' (models/contracts.py) — a contract
    # whose item fetch failed keeps the default, it is NEVER marked COMPLETED
    # or ENRICHMENT_INCOMPLETE (both require membership in processed ids).
    assert failed_row.item_processing_status == "PENDING_ITEMS"
    assert healthy_row.item_processing_status == "COMPLETED"


async def test_contract_returning_no_items_is_not_marked_completed(
    db_session: AsyncSession, caplog
):
    """An item_exchange contract with zero items is impossible — the fetch failed or
    returned an evicted-cache empty page. COMPLETED must mean the items were actually
    fetched, so a zero-item result must not claim success. The exclusion is per
    contract: a healthy contract in the same batch still completes."""
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        side_effect=lambda cid: (
            []
            if cid == 930001
            # record_id is deliberately NOT the contract_id: the bookkeeping keys on
            # contract_id, and an item-keyed confusion would pass unnoticed if the two
            # were equal here.
            else [
                {
                    "record_id": cid + 500_000,
                    "type_id": 587,
                    "quantity": 1,
                    "is_included": True,
                }
            ]
        )
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Tristan", "group_id": 25, "market_group_id": 1367}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    with caplog.at_level("WARNING"):
        await service._process_contracts(
            db_session, [_ship_contract_dict(930001), _ship_contract_dict(930002)]
        )

    rows = {
        row.contract_id: row
        for row in (
            await db_session.execute(
                select(Contract).where(Contract.contract_id.in_([930001, 930002]))
            )
        ).scalars()
    }
    assert rows[930001].item_processing_status != "COMPLETED"
    # PENDING_ITEMS specifically — the model default, which the empty result leaves
    # untouched — and not a third status: a contract not marked COMPLETED stays in
    # the re-fetch set.
    assert rows[930001].item_processing_status == "PENDING_ITEMS"
    # The exclusion is per contract; it must not spill onto a healthy one.
    assert rows[930002].item_processing_status == "COMPLETED"

    # The count pins that only the empty contract was excluded.
    assert any(
        "1 contracts returned zero items and were not marked COMPLETED" in rec.getMessage()
        for rec in caplog.records
        if rec.levelname == "WARNING"
    ), f"expected the zero-item warning; got {[r.getMessage() for r in caplog.records]}"


class _EsiServer:
    """ESI at the HTTP boundary: a real `httpx` transport handler over static data.

    Everything above it — retries, pagination, the object cache, name resolution — is
    the production client's own code. `item_pages` maps a contract id to its pages,
    each either a list of rows or a callable taking the request, which returns an
    `httpx.Response` or raises a transport error. `regions` maps a region id to its
    single page of contracts, or to a callable taking the request.

    A request nobody serves raises, but the pipeline isolates most fetch failures by
    logging them, so a test must also assert the log it expects: see `_loud_records`.
    """

    TYPES = {
        34: {"name": "Tritanium", "group_id": 18, "market_group_id": 1857},
        587: {"name": "Rifter", "group_id": 25, "market_group_id": 64},
    }
    GROUPS = {
        18: {"name": "Mineral", "category_id": 4},
        25: {"name": "Frigate", "category_id": 6},
    }
    CATEGORIES = {4: {"name": "Material"}, 6: {"name": "Ship"}}
    STATIONS = {60003760: {"name": "Jita IV - Moon 4", "system_id": 30000142}}

    # What page 1 of a region names its generation by; every page of one list shares it.
    LAST_MODIFIED = "Tue, 22 Dec 2026 14:05:41 GMT"

    def __init__(
        self, item_pages: dict[int, list] | None = None, regions: dict[int, object] | None = None
    ):
        self.item_pages = item_pages or {}
        self.regions = regions or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if (request.method, path) == ("POST", "/v3/universe/names/"):
            ids = json.loads(request.content)
            return httpx.Response(200, json=[{"id": i, "name": f"Name {i}"} for i in ids])
        if match := re.fullmatch(r"/v1/contracts/public/items/(\d+)/", path):
            return self._item_page(request, int(match[1]))
        if match := re.fullmatch(r"/v1/contracts/public/(\d+)/", path):
            return self._region_page(request, int(match[1]))
        for pattern, objects in (
            (r"/v3/universe/types/(\d+)/", self.TYPES),
            (r"/v1/universe/groups/(\d+)/", self.GROUPS),
            (r"/v1/universe/categories/(\d+)/", self.CATEGORIES),
            (r"/v2/universe/stations/(\d+)/", self.STATIONS),
        ):
            if match := re.fullmatch(pattern, path):
                return httpx.Response(200, json=objects[int(match[1])])
        raise AssertionError(f"unserved ESI request: {request.method} {request.url}")

    def _item_page(self, request: httpx.Request, contract_id: int) -> httpx.Response:
        pages = self.item_pages[contract_id]
        page = pages[int(request.url.params["page"]) - 1]
        if callable(page):
            return page(request)
        return httpx.Response(200, json=page, headers={"X-Pages": str(len(pages))})

    def _region_page(self, request: httpx.Request, region_id: int) -> httpx.Response:
        page = self.regions[region_id]
        if callable(page):
            return page(request)
        return httpx.Response(
            200, json=page, headers={"X-Pages": "1", "Last-Modified": self.LAST_MODIFIED}
        )

    def regions_requested(self) -> list[int]:
        """The region ids whose contract pages were asked for, in order."""
        paths = [re.fullmatch(r"/v1/contracts/public/(\d+)/", r.url.path) for r in self.requests]
        return [int(match[1]) for match in paths if match]

    def item_pages_requested(self, contract_id: int) -> list[int]:
        """The page numbers asked of one contract, in order, repeats included."""
        path = f"/v1/contracts/public/items/{contract_id}/"
        return [int(r.url.params["page"]) for r in self.requests if r.url.path == path]


class _EsiCache:
    """The ESI client's Redis: plain get/set over a dict of cached entries."""

    def __init__(self):
        self.store: dict = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value


@asynccontextmanager
async def _service_over(
    server: _EsiServer, settings: MagicMock | None = None
):
    """An aggregation service whose real ESIClient talks to `server` and an empty cache."""
    async with httpx.AsyncClient(
        base_url="https://esi.evetech.net", transport=httpx.MockTransport(server)
    ) as http_client:
        client = ESIClient(MagicMock(), http_client, _EsiCache())
        yield ContractAggregationService(esi_client=client, settings=settings or MagicMock())


def _loud_records(caplog) -> list[tuple[str, str, str]]:
    """Every WARNING-or-worse record as (logger, level, complete message)."""
    return [
        (record.name, record.levelname, record.getMessage())
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]


def _item_row(record_id: int, type_id: int) -> dict:
    return {"record_id": record_id, "type_id": type_id, "quantity": 1, "is_included": True}


async def _enrichment_state(db_session: AsyncSession, contract_id: int) -> tuple:
    """(ship flag, status, enrichment version) as stored.

    Selecting columns rather than the entity reads the database itself: an ORM object
    the session already holds would answer from its identity map.
    """
    return tuple(
        (
            await db_session.execute(
                select(
                    Contract.is_ship_contract,
                    Contract.item_processing_status,
                    Contract.enrichment_version,
                ).where(Contract.contract_id == contract_id)
            )
        ).one()
    )


async def _stored_items(db_session: AsyncSession, contract_id: int) -> list[dict]:
    """Every column of every stored item row of one contract."""
    rows = await db_session.execute(
        select(ContractItem.__table__)
        .where(ContractItem.contract_id == contract_id)
        .order_by(ContractItem.record_id)
    )
    return [dict(row) for row in rows.mappings()]


async def test_multipage_item_fetch_persists_every_row_and_completes(
    db_session: AsyncSession, caplog
):
    """Drives _process_contracts through a REAL ESIClient over a mocked transport,
    so the pagination walk and the enrichment bookkeeping are exercised together —
    a fixture-satisfied seam between them cannot hide truncation.

    The only ship is on the LAST page: a walk that stops early loses the ship flag as
    well as the rows, while still stamping the contract complete."""
    server = _EsiServer(
        item_pages={
            940001: [[_item_row(990001, 34)], [_item_row(990002, 34)], [_item_row(990003, 587)]]
        }
    )
    async with _service_over(server) as service:
        await service._process_contracts(db_session, [_ship_contract_dict(940001)])

    assert server.item_pages_requested(940001) == [1, 2, 3]
    items = await _stored_items(db_session, 940001)
    assert {item["record_id"] for item in items} == {990001, 990002, 990003}
    assert await _enrichment_state(db_session, 940001) == (
        True, "COMPLETED", contract_enrichment.ENRICHMENT_VERSION,
    )
    assert _loud_records(caplog) == []


def _item_transport_failure(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("item transport unavailable", request=request)


@pytest.mark.parametrize(
    "last_page, error_status, error_text",
    [
        pytest.param(
            lambda request: httpx.Response(304, headers={"X-Pages": "3"}),
            304, "Unexpected item response for {path}", id="not-modified",
        ),
        pytest.param(
            lambda request: httpx.Response(204),
            204, "Unexpected item response for {path}", id="no-content",
        ),
        pytest.param([], 200, "Empty item page for {path}", id="empty-array"),
        pytest.param(
            _item_transport_failure,
            0, "Network error for {path}: item transport unavailable", id="transport-failure",
        ),
    ],
)
async def test_incomplete_item_fetch_preserves_enrichment_state(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    last_page,
    error_status: int,
    error_text: str,
):
    """An item fetch that dies on its last page changes nothing already stored.

    The pages before the failure hold no ship, so treating them as the whole contract
    would write their rows, clear a correct ship flag and stamp the contract complete —
    after which no later run would ever ask again.
    """
    seeded, fresh, healthy = 940101, 940102, 940103
    complete_pages = {
        seeded: [[_item_row(991001, 34)], [_item_row(991002, 34)], [_item_row(991003, 587)]],
        fresh: [[_item_row(992001, 34)], [_item_row(992002, 34)], [_item_row(992003, 587)]],
        healthy: [[_item_row(993001, 587)]],
    }
    server = _EsiServer(item_pages=dict(complete_pages))

    # Attributes each backoff wait to the item page whose failure caused it.
    waits: list[tuple[str, float]] = []

    async def record_wait(seconds):
        waits.append((str(server.requests[-1].url.raw_path, "ascii"), seconds))

    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", record_wait)

    async with _service_over(server) as service:
        await service._process_contracts(db_session, [_ship_contract_dict(seeded)])
        seeded_version = contract_enrichment.ENRICHMENT_VERSION
        seeded_items = await _stored_items(db_session, seeded)
        assert [item["record_id"] for item in seeded_items] == [991001, 991002, 991003]
        assert await _enrichment_state(db_session, seeded) == (True, "COMPLETED", seeded_version)
        assert _loud_records(caplog) == []

        # A version bump re-queues the seeded contract. The readable pages carry record
        # ids stored nowhere yet, so a prefix that reaches the writer adds visible rows.
        monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", seeded_version + 1)
        server.item_pages[seeded] = [[_item_row(991004, 34)], [_item_row(991005, 34)], last_page]
        server.item_pages[fresh] = [*complete_pages[fresh][:2], last_page]
        server.requests.clear()
        batch = [_ship_contract_dict(cid) for cid in (seeded, fresh, healthy)]
        await service._process_contracts(db_session, batch)

        assert await _stored_items(db_session, seeded) == seeded_items
        assert await _enrichment_state(db_session, seeded) == (True, "COMPLETED", seeded_version)
        assert await _stored_items(db_session, fresh) == []
        assert await _enrichment_state(db_session, fresh) == (False, "PENDING_ITEMS", 0)
        # The failure belongs to its own contract: the one after it still completes.
        assert await _enrichment_state(db_session, healthy) == (
            True, "COMPLETED", seeded_version + 1,
        )

        attempts = 3 if last_page is _item_transport_failure else 1
        expected_records = []
        for cid in (seeded, fresh):
            path = f"/v1/contracts/public/items/{cid}/?page=3"
            message = error_text.format(path=path)
            assert server.item_pages_requested(cid) == [1, 2, *[3] * attempts]
            assert [seconds for url, seconds in waits if url == path] == (
                [0.5, 1.0] if attempts == 3 else []
            )
            if attempts == 3:
                expected_records += [
                    (
                        "fastapi_app.core.esi_client_class", "WARNING",
                        f"Network error for {path} on attempt {n}/3: item transport unavailable",
                    )
                    for n in (1, 2, 3)
                ]
            expected_records.append(
                (
                    "fastapi_app.services.contract_enrichment", "ERROR",
                    f"Failed to fetch items for contract {cid}: "
                    f"ESI request failed with status {error_status}: {message}",
                )
            )
        assert _loud_records(caplog) == expected_records
        errors = [r.exc_info[1] for r in caplog.records if r.levelno == logging.ERROR]
        assert [(type(e), e.status_code, e.message) for e in errors] == [
            (
                ESIRequestFailedError, error_status,
                error_text.format(path=f"/v1/contracts/public/items/{cid}/?page=3"),
            )
            for cid in (seeded, fresh)
        ]

        # Nothing was stranded: the next run that reads every page completes both.
        caplog.clear()
        server.item_pages.update(complete_pages)
        await service._process_contracts(db_session, batch)

    for cid, record_ids in ((seeded, [991001, 991002, 991003]), (fresh, [992001, 992002, 992003])):
        assert [i["record_id"] for i in await _stored_items(db_session, cid)] == record_ids
        assert await _enrichment_state(db_session, cid) == (True, "COMPLETED", seeded_version + 1)
    assert _loud_records(caplog) == []


async def test_successful_enrichment_stamps_the_current_version(db_session: AsyncSession):
    """The version stamp is what lets a future enrichment bug re-queue the corpus
    deliberately, replacing the refetch loop's accidental self-healing."""
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[{"record_id": 71, "type_id": 587, "quantity": 1, "is_included": True}]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 4}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(930101)])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 930101))
    ).scalar_one()
    assert row.enrichment_version == contract_enrichment.ENRICHMENT_VERSION


async def test_already_enriched_contracts_are_not_refetched(
    db_session: AsyncSession, caplog
):
    """The whole point: public contracts are immutable, so a contract enriched at the
    current version never needs fetching again."""
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[{"record_id": 81, "type_id": 587, "quantity": 1, "is_included": True}]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 4}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(930201)])
    first_call_count = service.esi_client.get_contract_items.await_count

    # at_level only sets the capture level; records from run 1 are still in the
    # buffer, so clear it — the assertion below must only be satisfiable by run 2.
    caplog.clear()
    with caplog.at_level("INFO"):
        await service._process_contracts(db_session, [_ship_contract_dict(930201)])

    assert service.esi_client.get_contract_items.await_count == first_call_count
    # The run must REPORT the skip it performed, not the skip it intended: the fetched
    # count is what a disabled skip cannot fake.
    assert any(
        "Fetched items for 0 contracts (1 skipped as already enriched)."
        in rec.getMessage()
        for rec in caplog.records
    ), f"expected the fetched-vs-skipped line; got {[r.getMessage() for r in caplog.records]}"


async def test_a_demoted_contract_is_refetched_despite_a_current_stamp(
    db_session: AsyncSession,
):
    """The skip predicate needs BOTH arms: status AND version.

    Demoting item_processing_status is the repair lever — it is exactly what the
    zero-item repair migration pulls to put damaged rows back in the fetch set. That
    lever only works if the skip actually reads the status: a version-only predicate
    would keep skipping a demoted row forever, because a repair demotes the status
    without touching the stamp.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[{"record_id": 83, "type_id": 587, "quantity": 1, "is_included": True}]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 4}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(930203)])
    before = service.esi_client.get_contract_items.await_count

    # The repair: status demoted, stamp deliberately LEFT at the current version.
    await db_session.execute(
        update(Contract)
        .where(Contract.contract_id == 930203)
        .values(item_processing_status="PENDING_ITEMS")
    )
    db_session.expire_all()

    await service._process_contracts(db_session, [_ship_contract_dict(930203)])

    assert service.esi_client.get_contract_items.await_count == before + 1
    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 930203))
    ).scalar_one()
    assert row.item_processing_status == "COMPLETED"
    assert row.enrichment_version == contract_enrichment.ENRICHMENT_VERSION


async def test_bumping_the_enrichment_version_requeues_a_contract(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Version bump is the deliberate replacement for accidental self-healing, so it
    must actually re-fetch."""
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[{"record_id": 82, "type_id": 587, "quantity": 1, "is_included": True}]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 4}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(930202)])
    before = service.esi_client.get_contract_items.await_count

    monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", contract_enrichment.ENRICHMENT_VERSION + 1)
    await service._process_contracts(db_session, [_ship_contract_dict(930202)])

    assert service.esi_client.get_contract_items.await_count == before + 1
    # Stamp and skip must read the SAME constant. If either side hardcoded a literal
    # they would agree at version 1 forever: the re-fetch above would still happen,
    # while the contract never advanced past the old version and would be re-fetched
    # on every subsequent run — the skip silently doing nothing.
    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 930202))
    ).scalar_one()
    assert row.enrichment_version == contract_enrichment.ENRICHMENT_VERSION


async def test_a_version_bump_clears_a_stale_ship_flag(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """is_ship_contract must not be monotonic. Enrichment that only ever SET the flag
    left a false positive from a past enrichment bug surviving every re-enrichment,
    which breaks what the version bump is for: it is the deliberate repair lever for
    enrichment-logic fixes, and flags are exactly what such a fix must repair."""
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[{"record_id": 84, "type_id": 587, "quantity": 1, "is_included": True}]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 4}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(930207)])
    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 930207))
    ).scalar_one()
    assert row.is_ship_contract is True, "precondition: the stale flag must be set first"

    # The repaired enrichment: same item, now correctly resolved as a non-ship. The
    # group RESOLVES — this is a corrected answer, not a degraded one.
    monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", contract_enrichment.ENRICHMENT_VERSION + 1)
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Mineral", "category_id": 4}
    )
    await service._process_contracts(db_session, [_ship_contract_dict(930207)])

    await db_session.refresh(row)
    assert row.is_ship_contract is False
    assert row.item_processing_status == "COMPLETED"
    assert row.enrichment_version == contract_enrichment.ENRICHMENT_VERSION


async def test_unresolved_category_leaves_a_contract_retryable(db_session: AsyncSession):
    """An unresolved item category is an incomplete enrichment, not a success.

    The type resolves, so the older rule (every item resolved a type_name) called this
    contract COMPLETED and stamped it — after which the skip withheld it forever,
    silently unenriched and mis-flagged, recoverable only by a version bump. It is the
    same invariant the zero-item guard enforces: COMPLETED must mean enrichment
    actually succeeded. Left incomplete, the contract simply retries next run.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[{"record_id": 86, "type_id": 587, "quantity": 1, "is_included": True}]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 4}
    )
    service.esi_client.get_universe_group = AsyncMock(side_effect=RuntimeError("ESI down"))

    await service._process_contracts(db_session, [_ship_contract_dict(930209)])
    before = service.esi_client.get_contract_items.await_count

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 930209))
    ).scalar_one()
    assert row.item_processing_status == "ENRICHMENT_INCOMPLETE"
    assert row.enrichment_version == 0

    # ESI recovers. No version bump and no sweep: the contract was never marked
    # COMPLETED, so the skip never withheld it.
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )
    await service._process_contracts(db_session, [_ship_contract_dict(930209)])

    assert service.esi_client.get_contract_items.await_count == before + 1
    await db_session.refresh(row)
    assert row.item_processing_status == "COMPLETED"
    assert row.enrichment_version == contract_enrichment.ENRICHMENT_VERSION
    assert row.is_ship_contract is True


async def test_degraded_category_resolution_does_not_clear_a_ship_flag(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Clearing may only act on an authoritative determination.

    A failed /universe/groups/ lookup yields is_ship=False while the item's type_name
    resolves fine, so a clear keyed on "not in the ship set" would strip correct flags
    on a transient ESI blip — worse than the stale flag it repairs, since the
    ships-only default view is the app's landing page. What protects the flag is that
    an unresolved category leaves the contract ENRICHMENT_INCOMPLETE, and the clear
    only ever draws from the completed set."""
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[{"record_id": 85, "type_id": 587, "quantity": 1, "is_included": True}]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 4}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(930208)])
    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 930208))
    ).scalar_one()
    assert row.is_ship_contract is True

    monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", contract_enrichment.ENRICHMENT_VERSION + 1)
    service.esi_client.get_universe_group = AsyncMock(side_effect=RuntimeError("ESI down"))
    await service._process_contracts(db_session, [_ship_contract_dict(930208)])

    await db_session.refresh(row)
    assert row.is_ship_contract is True, "a degraded category read must not clear a flag"


async def test_a_requested_items_failed_category_leaves_the_contract_retryable(
    db_session: AsyncSession,
):
    """Want-to-buy side: an EXCLUDED item with no resolvable group must block
    COMPLETED, or the contract is withheld from every future re-fetch with a
    permanently blank requested side. The requested half is rendered and
    summarized by category, so its taxonomy is load-bearing, not cosmetic."""
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[
            {"record_id": 8411, "type_id": 587, "quantity": 1, "is_included": True},
            {"record_id": 8412, "type_id": 99999, "quantity": 1, "is_included": False},
        ]
    )
    service.esi_client.get_universe_type = AsyncMock(
        side_effect=lambda tid: {
            587: {"name": "Tristan", "group_id": 25},
            99999: {"name": "Mystery Meat"},  # no group_id: the chain stops here
        }[tid]
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(841)])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 841))
    ).scalar_one()
    assert row.item_processing_status == "ENRICHMENT_INCOMPLETE"
    assert row.enrichment_version == 0


async def test_a_category_less_group_payload_leaves_the_contract_retryable(
    db_session: AsyncSession,
):
    """A non-empty group payload that omits category_id is a resolution failure too.

    Testing the group dict for emptiness passes on this shape, category_id lands NULL,
    and the contract is stamped COMPLETED forever — the silent unenrichment the
    predicate exists to prevent. The test that decides is the resolved category itself.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[
            {"record_id": 8421, "type_id": 587, "quantity": 1, "is_included": True},
            {"record_id": 8422, "type_id": 99999, "quantity": 1, "is_included": False},
        ]
    )
    service.esi_client.get_universe_type = AsyncMock(
        side_effect=lambda tid: {
            587: {"name": "Tristan", "group_id": 25},
            99999: {"name": "Mystery Meat", "group_id": 26},
        }[tid]
    )
    service.esi_client.get_universe_group = AsyncMock(
        side_effect=lambda gid: {
            25: {"name": "Frigate", "category_id": 6},
            26: {"name": "Salvaged Materials"},  # no category_id
        }[gid]
    )

    await service._process_contracts(db_session, [_ship_contract_dict(842)])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 842))
    ).scalar_one()
    assert row.item_processing_status == "ENRICHMENT_INCOMPLETE"
    assert row.enrichment_version == 0


async def test_skip_select_reads_across_the_chunk_boundary(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The already-enriched SELECT chunks its id list for the same reason the UPDATEs
    do (asyncpg's 32767 bind-param cap; a corpus-scale IN() rolls the run back), and
    a read that stops after the first chunk silently re-fetches the rest — cheaper to
    miss than a crash, so it needs its own boundary crossing. With the chunk size
    forced to 2 and THREE enriched contracts, all three must be skipped."""
    monkeypatch.setattr(db_upsert, "UPDATE_ID_CHUNK_SIZE", 2)

    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        side_effect=lambda cid: [
            {"record_id": cid + 500_000, "type_id": 587, "quantity": 1, "is_included": True}
        ]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 4}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    cids = [930204, 930205, 930206]
    batch = [_ship_contract_dict(c) for c in cids]
    await service._process_contracts(db_session, batch)
    after_first_run = service.esi_client.get_contract_items.await_count
    assert after_first_run == 3

    with caplog.at_level("INFO"):
        await service._process_contracts(db_session, [_ship_contract_dict(c) for c in cids])

    assert service.esi_client.get_contract_items.await_count == after_first_run
    # The count is the boundary evidence: a read that stopped after the first chunk
    # reports 2 skipped, not 3, while still looking like the skip works.
    assert any(
        "Fetched items for 0 contracts (3 skipped as already enriched)."
        in rec.getMessage()
        for rec in caplog.records
    ), f"expected all three skipped; got {[r.getMessage() for r in caplog.records]}"


async def test_structure_ids_are_excluded_from_name_resolution(db_session: AsyncSession, caplog):
    """The resolvable-ID cut is `id < 100_000_000_000` (10^11): player-structure
    IDs at or above 10^11 are unresolvable via /universe/names/ and are filtered
    out of the resolve batch (name column stays NULL). Pin BOTH sides of the
    boundary so an off-by-one in the extracted helper cannot slip through."""
    caplog.set_level("INFO")  # the filter log is INFO; default capture level misses it
    service = _make_service()

    # Name whatever IDs actually reach the resolver. A static map would make the
    # NULL assertion below pass for the wrong reason (id simply absent from the
    # map); naming everything passed means a NULL name proves the id was FILTERED.
    async def name_everything_passed(ids):
        return {id_: f"Structure {id_}" for id_ in ids}

    service.esi_client.resolve_ids_to_names = AsyncMock(side_effect=name_everything_passed)

    contract = dict(_ship_contract_dict(910003))
    contract["start_location_id"] = 100_000_000_000      # first excluded id
    contract["end_location_id"] = 99_999_999_999         # last resolvable id
    contract["type"] = "courier"  # skip the item-fetch loop entirely

    await service._process_contracts(db_session, [contract])

    resolved_ids = service.esi_client.resolve_ids_to_names.await_args.args[0]
    assert 99_999_999_999 in resolved_ids
    assert 100_000_000_000 not in resolved_ids
    assert "Filtered out 1 unresolvable structure IDs." in caplog.text
    row = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id == 910003)
        )
    ).scalar_one()
    # Excluded from the resolve batch, so it can never acquire a name. Widening the
    # cut to `<=` would name it "Structure 100000000000" and fail this assertion.
    assert row.start_location_name is None


async def test_resolved_location_names_land_on_persisted_contract_rows(db_session: AsyncSession):
    """Resolved names reach all three denormalized columns on the persisted row.

    `_build_contract_rows` takes `id_to_name_map` as an explicit parameter, so the
    resolve step and the row build are wired together at the call site. Nothing else
    in the suite asserts a POPULATED name, which leaves that wiring free to break
    silently — an empty map would still produce rows, just nameless ones. This pins
    all three lookups (start location, issuer, issuer corporation) through the full
    build-and-upsert path.
    """
    service = _make_service()
    service.esi_client.resolve_ids_to_names = AsyncMock(
        return_value={
            60003760: "Jita IV - Moon 4 - Caldari Navy Assembly Plant",
            1001: "Test Issuer",
            2002: "Test Issuer Corp",
        }
    )
    contract = dict(_ship_contract_dict(910004))
    contract["start_location_id"] = 60003760
    contract["issuer_id"] = 1001
    contract["issuer_corporation_id"] = 2002
    contract["type"] = "courier"  # skip the item-fetch loop entirely

    await service._process_contracts(db_session, [contract])

    row = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id == 910004)
        )
    ).scalar_one()
    assert row.start_location_name == "Jita IV - Moon 4 - Caldari Navy Assembly Plant"
    assert row.issuer_name == "Test Issuer"
    assert row.issuer_corporation_name == "Test Issuer Corp"


async def test_type_specific_contract_fields_land_on_persisted_rows(db_session: AsyncSession):
    """buyout / days_to_complete / end_location_name persist from the ESI payload.

    _build_contract_rows is only exercised end-to-end (nothing unit-tests its dict
    literal), so each new key needs a persisted-row assertion or its wiring can
    silently drop (same rationale as the location-names test above).
    """
    service = _make_service()
    contract = _ship_contract_dict(801)
    contract["type"] = "auction"
    contract["buyout"] = 950_000_000.0
    contract["days_to_complete"] = 3          # ESI sends it on couriers; mapping is type-agnostic
    contract["end_location_id"] = 60008494
    service.esi_client.resolve_ids_to_names = AsyncMock(
        return_value={
            60003760: "Jita IV - Moon 4 - Caldari Navy Assembly Plant",
            60008494: "Amarr VIII (Oris) - Emperor Family Academy",
        }
    )
    # A real item keeps the auction off the zero-items warning path, so the run's
    # captured logs stay pristine (an item_exchange/auction cannot be empty).
    service.esi_client.get_contract_items = AsyncMock(return_value=[
        {"record_id": 8011, "type_id": 587, "quantity": 1, "is_included": True},
    ])
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Tristan", "group_id": 25, "market_group_id": 5}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )
    await service._process_contracts(db_session, [contract])

    row = (await db_session.execute(
        select(Contract).where(Contract.contract_id == 801)
    )).scalar_one()
    assert row.buyout == 950_000_000
    assert row.days_to_complete == 3
    assert row.end_location_name == "Amarr VIII (Oris) - Emperor Family Academy"

    # Absence stays NULL (ESI-3): a payload without the fields must not write zeros.
    # Fresh record_id so the upsert cannot move contract 801's item row here.
    service.esi_client.get_contract_items = AsyncMock(return_value=[
        {"record_id": 8021, "type_id": 587, "quantity": 1, "is_included": True},
    ])
    bare = _ship_contract_dict(802)
    await service._process_contracts(db_session, [bare])
    bare_row = (await db_session.execute(
        select(Contract).where(Contract.contract_id == 802)
    )).scalar_one()
    assert bare_row.buyout is None
    assert bare_row.days_to_complete is None
    assert bare_row.end_location_name is None


async def test_item_level_columns_persist_from_payload_and_enrichment(db_session: AsyncSession):
    """runs/ME/TE/item_id come off the item payload; category_id/group_id off the
    type→group chain the ship flag already walks. A blueprint ORIGINAL omits runs
    entirely (ESI-3) and must persist NULL, not zero."""
    service = _make_service()
    contract = _ship_contract_dict(821)
    service.esi_client.get_contract_items = AsyncMock(return_value=[
        {"record_id": 8211, "type_id": 621, "quantity": 1, "is_included": True,
         "is_blueprint_copy": True, "runs": 10, "material_efficiency": 8,
         "time_efficiency": 14, "item_id": 1_000_000_001},
        {"record_id": 8212, "type_id": 621, "quantity": 1, "is_included": True},  # original: runs absent
        # A type whose payload carries no group_id: taxonomy ids must persist as
        # NULL, never a fabricated default (ESI-3 — absence is not zero).
        {"record_id": 8213, "type_id": 999, "quantity": 1, "is_included": True},
    ])
    service.esi_client.get_universe_type = AsyncMock(
        side_effect=lambda type_id: {
            621: {"name": "Caracal Blueprint", "group_id": 105, "market_group_id": 4},
            999: {"name": "Mystery Meat"},
        }[type_id]
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Cruiser Blueprint", "category_id": 9}
    )
    await service._process_contracts(db_session, [contract])

    rows = {r.record_id: r for r in (await db_session.execute(
        select(ContractItem).where(ContractItem.contract_id == 821)
    )).scalars()}
    copy, original = rows[8211], rows[8212]
    assert (copy.runs, copy.material_efficiency, copy.time_efficiency) == (10, 8, 14)
    assert copy.item_id == 1_000_000_001
    assert copy.category_id == 9 and copy.group_id == 105
    assert original.runs is None
    assert original.material_efficiency is None
    assert original.time_efficiency is None
    assert original.item_id is None
    assert original.category_id == 9          # taxonomy resolves regardless of blueprint fields
    groupless = rows[8213]
    assert groupless.group_id is None
    assert groupless.category_id is None


async def test_enrichment_fills_the_taxonomy_name_cache(db_session: AsyncSession):
    """Group names ride the payloads enrichment already fetches; category names come
    from the one new ESI call (spec §5.2), cache-first so the tiny immutable set is
    fetched once, ever."""
    service = _make_service()
    contract = _ship_contract_dict(831)
    service.esi_client.get_contract_items = AsyncMock(return_value=[
        {"record_id": 8311, "type_id": 587, "quantity": 1, "is_included": True},
    ])
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Tristan", "group_id": 25, "market_group_id": 5}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )
    service.esi_client.get_universe_category = AsyncMock(return_value={"name": "Ship"})
    await service._process_contracts(db_session, [contract])

    rows = {(r.kind, r.esi_id): r for r in (await db_session.execute(
        select(EsiTaxonomyCache)
    )).scalars()}
    assert rows[("group", 25)].name == "Frigate"
    assert rows[("group", 25)].parent_category_id == 6
    assert rows[("category", 6)].name == "Ship"

    # Second run: category already cached — the ESI call must not repeat.
    service.esi_client.get_universe_category.reset_mock()
    again = _ship_contract_dict(832)
    service.esi_client.get_contract_items = AsyncMock(return_value=[
        {"record_id": 8321, "type_id": 587, "quantity": 1, "is_included": True},
    ])
    await service._process_contracts(db_session, [again])
    service.esi_client.get_universe_category.assert_not_awaited()


async def test_a_failed_category_name_fetch_is_repaired_from_observed_items(
    db_session: AsyncSession,
):
    """A category whose name fetch failed must be retried without re-enrichment.

    The contract that carried it is stamped COMPLETED (a missing NAME is not a
    missing category), so the item-fetch skip withholds it from every later run
    and its group payload never reaches the cache writer again. The categories to
    fetch therefore include the ones observed on stored items but absent from the
    cache — which is what makes the repair happen on a run whose own batch carries
    no items at all.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(return_value=[
        {"record_id": 8411, "type_id": 587, "quantity": 1, "is_included": True},
    ])
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Tristan", "group_id": 25, "market_group_id": 5}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )
    service.esi_client.get_universe_category = AsyncMock(
        side_effect=RuntimeError("ESI down")
    )

    await service._process_contracts(db_session, [_ship_contract_dict(841)])

    assert (await db_session.execute(
        select(EsiTaxonomyCache).where(EsiTaxonomyCache.kind == "category")
    )).scalars().all() == []
    contract = (await db_session.execute(
        select(Contract).where(Contract.contract_id == 841)
    )).scalar_one()
    assert contract.item_processing_status == "COMPLETED"

    # Next run: ESI recovers, the batch is courier-only — no items are fetched, so
    # nothing in this run's enrichment mentions category 6. The stored item does.
    # A FRESH service proves the retry is DB-observed, not in-memory state that a
    # process restart would lose.
    service = _make_service()
    courier = _ship_contract_dict(842)
    courier["type"] = "courier"
    await service._process_contracts(db_session, [courier])

    row = (await db_session.execute(
        select(EsiTaxonomyCache).where(
            EsiTaxonomyCache.kind == "category", EsiTaxonomyCache.esi_id == 6
        )
    )).scalar_one()
    assert row.name == "Ship"


async def test_a_nameless_group_payload_is_repaired_from_observed_items(
    db_session: AsyncSession,
):
    """A group payload carrying category_id but no name must not be lost forever.

    The item resolves (category_id present), the contract is stamped COMPLETED, and
    the enrichment skip withholds it from every later run — so without a DB-observed
    retry the group would stay absent from the taxonomy option list permanently.
    Same self-healing shape as categories, one level down.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(return_value=[
        {"record_id": 8511, "type_id": 587, "quantity": 1, "is_included": True},
    ])
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Tristan", "group_id": 25, "market_group_id": 5}
    )
    # The codex-flagged shape: category resolves, the group name is absent.
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"category_id": 6}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(851)])

    assert (await db_session.execute(
        select(EsiTaxonomyCache).where(EsiTaxonomyCache.kind == "group")
    )).scalars().all() == []
    contract = (await db_session.execute(
        select(Contract).where(Contract.contract_id == 851)
    )).scalar_one()
    assert contract.item_processing_status == "COMPLETED"

    # Next run, fresh service, healed ESI, courier-only batch: the stored item's
    # group_id is the only mention of group 25, and it must be enough.
    service = _make_service()
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )
    courier = _ship_contract_dict(852)
    courier["type"] = "courier"
    await service._process_contracts(db_session, [courier])

    row = (await db_session.execute(
        select(EsiTaxonomyCache).where(
            EsiTaxonomyCache.kind == "group", EsiTaxonomyCache.esi_id == 25
        )
    )).scalar_one()
    assert row.name == "Frigate"
    assert row.parent_category_id == 6

async def test_a_non_dict_esi_payload_degrades_one_id_and_the_run_continues(
    db_session: AsyncSession, caplog
):
    """A surprise payload SHAPE degrades that one id; it must never kill the run.

    The guard exists because of a live incident: the list-shaped ETag helper flattened
    object payloads into keys, so a lookup handed back a list and the `.get()` calls
    downstream took the whole run down. Every other resolution-failure test raises FROM
    the fetch, which exercises the try/except one branch above and leaves this guard
    unproven — remove the isinstance check and those tests all still pass.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(return_value=[
        {"record_id": 8611, "type_id": 587, "quantity": 1, "is_included": True},
        {"record_id": 8612, "type_id": 34, "quantity": 5000, "is_included": True},
    ])
    service.esi_client.get_universe_type = AsyncMock(
        side_effect=lambda type_id: {
            587: {"name": "Tristan", "group_id": 25, "market_group_id": 1367},
            # The incident shape: a list where an object belongs.
            34: [{"name": "Tritanium", "group_id": 18}],
        }[type_id]
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    with caplog.at_level("WARNING"):
        await service._process_contracts(db_session, [_ship_contract_dict(861)])

    assert "Unexpected type payload shape for 34: list" in caplog.text

    items = {
        item.record_id: item
        for item in (await db_session.execute(
            select(ContractItem).where(ContractItem.contract_id == 861)
        )).scalars()
    }
    # The healthy id resolves as normal — the degradation is scoped to one lookup...
    assert items[8611].type_name == "Tristan"
    assert items[8611].category_id == 6
    # ...and the malformed one lands as absent enrichment rather than an exception.
    assert items[8612].type_name is None
    assert items[8612].category_id is None

    contract = (await db_session.execute(
        select(Contract).where(Contract.contract_id == 861)
    )).scalar_one()
    assert contract.is_ship_contract is True
    # Unresolved category => not COMPLETED, so the contract stays in the re-fetch set
    # and recovers once ESI returns object-shaped payloads again.
    assert contract.item_processing_status == "ENRICHMENT_INCOMPLETE"


async def test_two_distinct_missing_categories_are_both_repaired(
    db_session: AsyncSession,
):
    """The observed-category walk must yield EVERY distinct category, not just the first.

    _OBSERVED_CATEGORY_IDS_SQL is a hand-written loose index scan: the base case reads
    `min(category_id)` and the recursive step walks to the next-greater one. With items
    of a single category the base case alone is a correct answer, so a regression that
    dropped the whole `UNION ALL` step would pass every other repair test while the
    self-healing cache silently repaired only the lowest-numbered category forever.
    Two categories is the smallest fixture that can tell the two apart.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(return_value=[
        {"record_id": 8711, "type_id": 587, "quantity": 1, "is_included": True},
        {"record_id": 8712, "type_id": 34, "quantity": 5000, "is_included": True},
    ])
    service.esi_client.get_universe_type = AsyncMock(
        side_effect=lambda type_id: {
            587: {"name": "Tristan", "group_id": 25, "market_group_id": 1367},
            34: {"name": "Tritanium", "group_id": 18, "market_group_id": 1857},
        }[type_id]
    )
    service.esi_client.get_universe_group = AsyncMock(
        side_effect=lambda group_id: {
            25: {"name": "Frigate", "category_id": 6},
            18: {"name": "Mineral", "category_id": 4},
        }[group_id]
    )
    service.esi_client.get_universe_category = AsyncMock(
        side_effect=RuntimeError("ESI down")
    )

    await service._process_contracts(db_session, [_ship_contract_dict(871)])

    assert (await db_session.execute(
        select(EsiTaxonomyCache).where(EsiTaxonomyCache.kind == "category")
    )).scalars().all() == []
    # Both categories reached the items table — that is the only record of them.
    assert {
        row.category_id for row in (await db_session.execute(
            select(ContractItem).where(ContractItem.contract_id == 871)
        )).scalars()
    } == {4, 6}

    # Next run: fresh service (the retry must be DB-observed, not in-memory), ESI
    # healed, courier-only batch so nothing in this run's enrichment mentions either
    # category. Both must still be repaired.
    service = _make_service()
    service.esi_client.get_universe_category = AsyncMock(
        side_effect=lambda category_id: {6: {"name": "Ship"}, 4: {"name": "Material"}}[
            category_id
        ]
    )
    courier = _ship_contract_dict(872)
    courier["type"] = "courier"
    await service._process_contracts(db_session, [courier])

    rows = (await db_session.execute(
        select(EsiTaxonomyCache).where(EsiTaxonomyCache.kind == "category")
    )).scalars().all()
    assert {row.esi_id: row.name for row in rows} == {4: "Material", 6: "Ship"}


async def test_two_distinct_missing_groups_are_both_repaired(db_session: AsyncSession):
    """The observed-group walk must yield EVERY distinct group (categories' sibling).

    _OBSERVED_GROUP_IDS_SQL is the same loose index scan one taxonomy level down and
    carries the same single-value blind spot: with one group in the corpus the base
    case is indistinguishable from the full recursion.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(return_value=[
        {"record_id": 8811, "type_id": 587, "quantity": 1, "is_included": True},
        {"record_id": 8812, "type_id": 34, "quantity": 5000, "is_included": True},
    ])
    service.esi_client.get_universe_type = AsyncMock(
        side_effect=lambda type_id: {
            587: {"name": "Tristan", "group_id": 25, "market_group_id": 1367},
            34: {"name": "Tritanium", "group_id": 18, "market_group_id": 1857},
        }[type_id]
    )
    # Both payloads carry a category but no name, so neither writes a cache row.
    service.esi_client.get_universe_group = AsyncMock(
        side_effect=lambda group_id: {25: {"category_id": 6}, 18: {"category_id": 4}}[
            group_id
        ]
    )

    await service._process_contracts(db_session, [_ship_contract_dict(881)])

    assert (await db_session.execute(
        select(EsiTaxonomyCache).where(EsiTaxonomyCache.kind == "group")
    )).scalars().all() == []
    assert {
        row.group_id for row in (await db_session.execute(
            select(ContractItem).where(ContractItem.contract_id == 881)
        )).scalars()
    } == {18, 25}

    service = _make_service()
    service.esi_client.get_universe_group = AsyncMock(
        side_effect=lambda group_id: {
            25: {"name": "Frigate", "category_id": 6},
            18: {"name": "Mineral", "category_id": 4},
        }[group_id]
    )
    courier = _ship_contract_dict(882)
    courier["type"] = "courier"
    await service._process_contracts(db_session, [courier])

    rows = (await db_session.execute(
        select(EsiTaxonomyCache).where(EsiTaxonomyCache.kind == "group")
    )).scalars().all()
    assert {row.esi_id: row.name for row in rows} == {18: "Mineral", 25: "Frigate"}
    assert {row.esi_id: row.parent_category_id for row in rows} == {18: 4, 25: 6}

async def test_one_run_stamps_every_contract_with_one_shared_fresh_last_seen_at(
    db_session: AsyncSession,
):
    """One run writes ONE last_seen_at value, and it is the current time.

    A contract is judged still-listed by matching the newest stamp in its region, so
    per-row stamp drift within a batch would make the late half of a run read as
    delisted against its own early half. The matcher and read-path suites hand-write
    last_seen_at on fixtures — legitimate for the reader side, but it means the WRITER
    is the untested half of the seam (TEST-18).
    """
    service = _make_service()
    cids = [890001, 890002, 890003]

    before = datetime.now(timezone.utc)
    await service._process_contracts(db_session, [_ship_contract_dict(c) for c in cids])
    after = datetime.now(timezone.utc)

    rows = (await db_session.execute(
        select(Contract).where(Contract.contract_id.in_(cids))
    )).scalars().all()
    assert len(rows) == 3

    stamps = {row.last_seen_at for row in rows}
    assert len(stamps) == 1, "one run must write one last_seen_at across the whole batch"
    stamp = stamps.pop()
    # Bounded on both sides, so a column default or a frozen constant cannot pass.
    assert before <= stamp <= after


async def test_re_sighting_a_contract_advances_its_last_seen_at(
    db_session: AsyncSession,
):
    """The upsert must RESTAMP an already-stored contract on conflict.

    If last_seen_at stopped being written — dropped from the row dict, or added to
    the preserve-on-null set — every re-sighted contract would fall behind its
    region's watermark one run later and read as delisted site-wide, and no existing
    test would go red.
    """
    service = _make_service()
    await service._process_contracts(db_session, [_ship_contract_dict(890101)])

    row = (await db_session.execute(
        select(Contract).where(Contract.contract_id == 890101)
    )).scalar_one()

    # Back-date to a value no run could produce, so "advanced" is decided by the
    # writer rather than by clock resolution between two near-instant runs.
    stale = datetime(2020, 1, 1, tzinfo=timezone.utc)
    await db_session.execute(
        update(Contract).where(Contract.contract_id == 890101).values(last_seen_at=stale)
    )
    await db_session.refresh(row)
    assert row.last_seen_at == stale  # the back-date really took

    before = datetime.now(timezone.utc)
    await service._process_contracts(db_session, [_ship_contract_dict(890101)])
    await db_session.refresh(row)

    assert row.last_seen_at >= before


async def test_rediscovery_does_not_reset_retry_state(db_session: AsyncSession):
    """When a contract's items are next due is not something its region's list can say.

    The columns are maintained by enrichment, so the discovery upsert must leave them out
    of its row (SQLA-5). Writing them would make every failing contract due again on every
    sweep, which is what the waiting time exists to stop.
    """
    service = _make_service()
    await service._process_contracts(db_session, [_ship_contract_dict(890102)])
    state = select(
        Contract.item_fetch_attempts, Contract.next_item_fetch_at, Contract.price
    ).where(Contract.contract_id == 890102)
    assert tuple((await db_session.execute(state)).one()) == (0, None, 1_000_000)

    due = datetime(2030, 1, 1, tzinfo=timezone.utc)
    await db_session.execute(
        update(Contract)
        .where(Contract.contract_id == 890102)
        .values(item_fetch_attempts=5, next_item_fetch_at=due)
    )
    # The price changes, so that the row is known to have gone through the upsert.
    await service._process_contracts(db_session, [{**_ship_contract_dict(890102), "price": 7}])

    assert tuple((await db_session.execute(state)).one()) == (5, due, 7)


async def test_an_issuer_id_above_int32_survives_the_writer(db_session: AsyncSession):
    """A CCP id beyond 2^31 must ingest, end to end.

    Migration a7c44d19e582 widened issuer_id/issuer_corporation_id to BIGINT precisely
    so an out-of-range id could not poison ingestion the way a price-less contract did
    before f2a91c3b7e04 — but only the price half got the write-path test its own
    docstring invokes (TEST-22). The issuer half had schema tests alone: model/migration
    equivalence pins the column TYPE, and nothing ever pushed a spec-extreme VALUE
    through _process_contracts, which is where the poisoning actually happened.
    """
    service = _make_service()
    contract = _ship_contract_dict(890201)
    contract["issuer_id"] = 3_000_000_000
    contract["issuer_corporation_id"] = 3_000_000_001

    await service._process_contracts(db_session, [contract])

    row = (await db_session.execute(
        select(Contract).where(Contract.contract_id == 890201)
    )).scalar_one()
    assert row.issuer_id == 3_000_000_000
    assert row.issuer_corporation_id == 3_000_000_001

@pytest.mark.parametrize("contract_type", sorted(t.value for t in ContractType))
async def test_items_are_fetched_for_exactly_the_item_bearing_contract_types(
    db_session: AsyncSession, contract_type: str
):
    """The writer's item-fetch partition must be the enum-derived one, for every type.

    _fetch_item_rows decides which contracts to ask ESI for items. The read path
    already derives that partition from the enum "so a contract type can only ever be
    classified in one place", but the writer restated it as a literal, so the two could
    drift: add a type to ContractType and the reader classifies it item-bearing while
    the writer silently never fetches its items — contracts that permanently look empty.

    Parametrized over the whole enum rather than a hand-listed pair, so a new member is
    covered the moment it is added instead of the next time somebody remembers to.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(return_value=[])
    contract = _ship_contract_dict(890301)
    contract["type"] = contract_type

    await service._process_contracts(db_session, [contract])

    if contract_type in ITEM_BEARING_CONTRACT_TYPES:
        service.esi_client.get_contract_items.assert_awaited_once_with(890301)
    else:
        # No ESI round-trip at all for a type that cannot carry items.
        service.esi_client.get_contract_items.assert_not_awaited()


async def test_failed_item_fetch_recovers_on_the_next_run(db_session: AsyncSession):
    """A contract whose item fetch failed is retried by the NEXT run, with no sweep.

    The item-fetch skip is narrow by design: only COMPLETED-at-the-current-version
    contracts are withheld. A contract left at PENDING_ITEMS by a transient ESI
    failure is still fetched every run and therefore recovers without any retry
    machinery. Widening the gate to "any contract we already have a status for"
    would strand those contracts permanently — this test is what catches that.
    """
    service = _make_service()
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 64}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )
    contract = dict(_ship_contract_dict(910005))

    # Run 1: the item fetch fails, so the contract is left at the model default.
    service.esi_client.get_contract_items = AsyncMock(
        side_effect=RuntimeError("simulated ESI items failure")
    )
    await service._process_contracts(db_session, [contract])

    row = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id == 910005)
        )
    ).scalar_one()
    assert row.item_processing_status == "PENDING_ITEMS"

    # Run 2: ESI recovers. The same contract is re-fetched with no intervention.
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[{"record_id": 31, "type_id": 587, "quantity": 1, "is_included": True}]
    )
    await service._process_contracts(db_session, [contract])

    await db_session.refresh(row)
    assert row.item_processing_status == "COMPLETED"
    item_rows = (
        await db_session.execute(
            select(ContractItem).where(ContractItem.contract_id == 910005)
        )
    ).scalars().all()
    assert len(item_rows) == 1
async def test_run_aggregation_reuses_app_session_factory_and_never_logs_database_url(
    caplog, monkeypatch: pytest.MonkeyPatch
):
    """Secret-hygiene + single-engine contract (M4 spec §2/§6): run_aggregation must
    source its session from fastapi_app.db.AsyncSessionLocal (no per-run engine) and
    no log line may carry any fragment of DATABASE_URL (a real managed-PG URL prefix
    can include username and password)."""
    import fastapi_app.db as app_db

    service = _make_service()
    service.settings.AGGREGATION_REGION_IDS = [10000002]
    service.settings.AGGREGATION_DEV_CONTRACT_LIMIT = 0
    service.settings.DATABASE_URL = (
        "postgresql+asyncpg://secret_user:secret_pw@db.internal:5432/hb"
    )
    service.esi_client.get_public_contracts = AsyncMock(return_value=[])

    entered = {"count": 0}
    real_factory = app_db.AsyncSessionLocal

    def recording_factory():
        entered["count"] += 1
        return real_factory()

    monkeypatch.setattr(bg_agg, "AsyncSessionLocal", recording_factory, raising=False)

    store: dict = {}
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        with caplog.at_level("INFO"):
            await service.run_aggregation()

    assert entered["count"] == 1, (
        "run_aggregation must obtain its session from fastapi_app.db.AsyncSessionLocal"
    )
    for rec in caplog.records:
        msg = rec.getMessage()
        assert "Creating database engine" not in msg
        # The SENSITIVE parts, each on its own: the old [:16] slice only covered
        # "postgresql+async" — the dialect prefix every URL shares — so a line
        # leaking just the credentials or host sailed past the guard. The
        # fixture plants distinctive values precisely so these can be asserted.
        assert "secret_user" not in msg
        assert "secret_pw" not in msg
        assert "db.internal" not in msg


# --- ingestion-freshness recording (M4 Task 3.3) ---
# Key contract, pinned: JSON {"finished_at": iso, "outcome": "success|partial|failure",
# "regions_ok": int, "regions_failed": int, "last_success_at": iso-or-null} at key
# "hangar-bay:ingest:last_run", no TTL. regions_ok counts regions whose whole list was
# read, an empty one included; success/partial may be recorded only after the shared
# transaction commits, or completes as a valid no-op when no region had any contract; any
# processing/commit/top-level failure forces outcome="failure".

INGEST_KEY = "hangar-bay:ingest:last_run"


def _freshness_service(regions):
    service = _make_service()
    service.settings.AGGREGATION_REGION_IDS = list(regions)
    service.settings.AGGREGATION_DEV_CONTRACT_LIMIT = 0
    service.settings.DATABASE_URL = "postgresql+asyncpg://u:p@localhost:5432/unused"
    return service


def _gauge_value():
    from fastapi_app.core.metrics import last_ingest_success_timestamp
    return last_ingest_success_timestamp._value.get()


async def test_freshness_success_when_all_regions_fetch_ok(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """All regions fetch ok and the transaction commits → outcome success, gauge advances."""
    import json as _json
    from datetime import datetime as _dt

    from fastapi_app.tests.conftest import TEST_DATABASE_URL
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(TEST_DATABASE_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(bg_agg, "AsyncSessionLocal", maker, raising=False)

    service = _freshness_service([10000002])
    service.esi_client.get_public_contracts = AsyncMock(
        return_value=[_ship_contract_dict(910001)]
    )

    store: dict = {}
    before = _gauge_value()
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        await service.run_aggregation()
    await engine.dispose()

    record = _json.loads(store[INGEST_KEY])
    assert record["outcome"] == "success"
    assert record["regions_ok"] == 1
    assert record["regions_failed"] == 0
    _dt.fromisoformat(record["finished_at"])  # raises if not ISO-8601
    assert record["last_success_at"] == record["finished_at"]
    assert _gauge_value() > before


def _courier_contract_dict(cid: int) -> dict:
    """A contract that persists without an item fetch, stamped with no real region.

    The -1 stamp makes a source-region assertion reachable only if the fetch loop
    writes the stamp itself.
    """
    return {**_ship_contract_dict(cid), "type": "courier", "_hb_region_id": -1}


async def test_freshness_success_when_every_region_commits_its_contracts(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Every region read through the real client is a success, and each one's contracts
    are stamped with their own region, written and committed."""
    import json as _json

    from fastapi_app.tests.conftest import TEST_DATABASE_URL
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(TEST_DATABASE_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(bg_agg, "AsyncSessionLocal", maker, raising=False)

    regions = [10000002, 10000043]
    server = _EsiServer(
        regions={
            10000002: [_courier_contract_dict(910011)],
            10000043: [_courier_contract_dict(910012)],
        }
    )

    store: dict = {}
    before = _gauge_value()
    try:
        async with _service_over(server, settings=_freshness_service(regions).settings) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
                await service.run_aggregation()
    finally:
        await engine.dispose()

    assert server.regions_requested() == regions
    stored = await db_session.execute(
        select(Contract.contract_id, Contract.start_location_region_id)
        .order_by(Contract.contract_id)
    )
    assert [tuple(row) for row in stored] == [(910011, 10000002), (910012, 10000043)]
    record = _json.loads(store[INGEST_KEY])
    assert record["outcome"] == "success"
    assert record["regions_ok"] == 2
    assert record["regions_failed"] == 0
    assert record["last_success_at"] == record["finished_at"]
    assert _gauge_value() > before
    assert _loud_records(caplog) == []


async def test_a_healthy_sweep_does_not_freshen_a_run_whose_commit_fails(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """A healthy sweep says ESI answered, not that anything of ours was written.

    The contracts still have to commit. When that fails the outcome is a failure,
    last_success_at keeps the PRIOR success and the gauge does not move."""
    import json as _json

    from fastapi_app.tests.conftest import TEST_DATABASE_URL
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(TEST_DATABASE_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    def boom_factory():
        session = maker()

        async def boom():
            raise RuntimeError("simulated commit failure")

        session.commit = boom
        return session

    monkeypatch.setattr(bg_agg, "AsyncSessionLocal", boom_factory, raising=False)

    server = _EsiServer(regions={10000002: [_courier_contract_dict(910013)]})
    prior = "2026-07-18T00:00:00+00:00"
    store: dict = {
        INGEST_KEY: _json.dumps(
            {
                "finished_at": prior,
                "outcome": "success",
                "regions_ok": 1,
                "regions_failed": 0,
                "last_success_at": prior,
            }
        )
    }
    before = _gauge_value()
    try:
        async with _service_over(
            server, settings=_freshness_service([10000002]).settings
        ) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
                await service.run_aggregation()
    finally:
        await engine.dispose()

    assert server.regions_requested() == [10000002]
    record = _json.loads(store[INGEST_KEY])
    assert record["outcome"] == "failure"
    assert record["regions_ok"] == 1
    assert record["regions_failed"] == 0
    assert record["last_success_at"] == prior
    assert record["finished_at"] != prior  # the record was rewritten, not left alone
    assert _gauge_value() == before
    assert (await db_session.execute(select(Contract.contract_id))).all() == []
    assert _loud_records(caplog) == [
        (
            "fastapi_app.services.background_aggregation", "ERROR",
            "An unexpected error occurred during the aggregation process: "
            "simulated commit failure",
        )
    ]


async def test_freshness_partial_when_one_region_fails(monkeypatch: pytest.MonkeyPatch):
    """One region checked ok, one fetch error → partial; timestamp still advances."""
    import json as _json

    service = _freshness_service([10000002, 10000043])
    service.esi_client.get_public_contracts = AsyncMock(
        side_effect=[[], RuntimeError("ESI 500")]
    )

    store: dict = {}
    before = _gauge_value()
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        await service.run_aggregation()

    record = _json.loads(store[INGEST_KEY])
    assert record["outcome"] == "partial"
    assert record["regions_ok"] == 1
    assert record["regions_failed"] == 1
    assert record["last_success_at"] == record["finished_at"]
    assert _gauge_value() > before


async def test_freshness_failure_when_commit_raises(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """A commit failure forces outcome=failure regardless of fetch counters;
    last_success_at preserves the PRIOR success and the gauge does not move."""
    import json as _json

    from fastapi_app.tests.conftest import TEST_DATABASE_URL
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(TEST_DATABASE_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    def boom_factory():
        session = maker()

        async def boom():
            raise RuntimeError("simulated commit failure")

        session.commit = boom
        return session

    monkeypatch.setattr(bg_agg, "AsyncSessionLocal", boom_factory, raising=False)

    service = _freshness_service([10000002])
    service.esi_client.get_public_contracts = AsyncMock(
        return_value=[_ship_contract_dict(910002)]
    )

    prior = "2026-07-18T00:00:00+00:00"
    store: dict = {
        INGEST_KEY: _json.dumps(
            {
                "finished_at": prior,
                "outcome": "success",
                "regions_ok": 1,
                "regions_failed": 0,
                "last_success_at": prior,
            }
        )
    }
    before = _gauge_value()
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        await service.run_aggregation()
    await engine.dispose()

    record = _json.loads(store[INGEST_KEY])
    assert record["outcome"] == "failure"
    assert record["regions_ok"] == 1
    assert record["regions_failed"] == 0
    assert record["last_success_at"] == prior
    assert _gauge_value() == before


async def test_freshness_recorder_overwrites_a_non_object_prior_record(caplog):
    """A corrupt (valid JSON, non-object) prior record must be treated as no-prior and
    OVERWRITTEN — an uncaught AttributeError would skip the SET forever, leaving every
    future run unable to repair the key."""
    import json as _json

    server = _EsiServer(regions={10000002: []})

    store: dict = {INGEST_KEY: "[]"}
    async with _service_over(
        server, settings=_freshness_service([10000002]).settings
    ) as service:
        with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
            await service.run_aggregation()

    assert server.regions_requested() == [10000002]
    record = _json.loads(store[INGEST_KEY])
    assert isinstance(record, dict)
    assert record["outcome"] == "success"
    assert record["last_success_at"] == record["finished_at"]
    assert _loud_records(caplog) == []

async def test_run_aggregation_skips_cleanly_when_the_lock_is_already_held(
    caplog, monkeypatch: pytest.MonkeyPatch
):
    """A run that cannot take the lock must do nothing at all and return quietly.

    This is the scenario the whole lock exists for, and the aggregation side had no
    test for it: the suite pins release, TTL derivation and token mismatch, but never
    a PRE-HELD lock. A regression that let the run proceed anyway (concurrent
    ingestion) or let ConcurrencyLockError escape to the scheduler (a crash-looping
    job) was invisible here — the matcher suite pins both arms, aggregation neither.
    """
    entered = {"count": 0}
    monkeypatch.setattr(
        bg_agg, "AsyncSessionLocal", lambda: entered.__setitem__("count", entered["count"] + 1),
        raising=False,
    )

    service = _freshness_service([10000002])
    service.esi_client.get_public_contracts = AsyncMock(return_value=[])

    held_by_someone_else = "another-runners-token"
    store: dict = {bg_agg.AGGREGATION_LOCK_KEY: held_by_someone_else}
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        with caplog.at_level("INFO"):
            await service.run_aggregation()  # must not raise

    service.esi_client.get_public_contracts.assert_not_awaited()  # no ESI traffic
    assert entered["count"] == 0  # no session opened
    assert INGEST_KEY not in store  # no freshness record from a run that never ran
    # The other runner's lock is neither stolen nor released by the skipping run.
    assert store[bg_agg.AGGREGATION_LOCK_KEY] == held_by_someone_else
    assert "existing concurrency lock" in caplog.text


async def test_freshness_failure_when_every_region_fetch_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    """Total ESI outage: no exception propagates, so the outcome must derive from the
    counters (ok == 0) rather than from the forced-failure path.

    Success, partial and forced (commit raise) are pinned; this natural
    all-failed path is the readiness signal for an ESI outage and had no test that
    last_success_at survives it and the gauge stays put.
    """
    import json as _json

    service = _freshness_service([10000002, 10000043])
    service.esi_client.get_public_contracts = AsyncMock(side_effect=RuntimeError("ESI 500"))

    prior = "2026-07-18T00:00:00+00:00"
    store: dict = {
        INGEST_KEY: _json.dumps(
            {
                "finished_at": prior,
                "outcome": "success",
                "regions_ok": 2,
                "regions_failed": 0,
                "last_success_at": prior,
            }
        )
    }
    before = _gauge_value()
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        await service.run_aggregation()

    record = _json.loads(store[INGEST_KEY])
    assert record["outcome"] == "failure"
    assert record["regions_ok"] == 0
    assert record["regions_failed"] == 2
    # Staleness is always measured against the last REAL refresh.
    assert record["last_success_at"] == prior
    assert record["finished_at"] != prior  # the record was rewritten, not left alone
    assert _gauge_value() == before


@pytest.mark.parametrize("failing_op", ["get", "set"])
async def test_a_freshness_cache_failure_never_fails_the_run(caplog, failing_op: str):
    """A cache blip while RECORDING the outcome must not turn a healthy ingest into a
    failed job — the recorder's own try/except is what guarantees that.

    Narrow or delete that except and a Valkey hiccup after a clean commit propagates
    out of _record_run_outcome into run_aggregation's forced-failure handler, which
    records failure and re-raises: a successful run reported as broken.

    Both cache calls the recorder makes are covered: the prior-record GET and the
    record SET. They sit inside the same try today, but parametrizing means a refactor
    that lifts either one out of the guard fails here instead of in production.
    """

    class _RecorderCacheFails(_FakeLockRedis):
        """Lock traffic works; only the freshness call under test blows up."""

        async def get(self, key):
            if failing_op == "get" and key == INGEST_KEY:
                raise RuntimeError("valkey blip")
            return await super().get(key)

        async def set(self, key, value, nx=False, ex=None):
            if failing_op == "set" and key == INGEST_KEY:
                raise RuntimeError("valkey blip")
            return await super().set(key, value, nx=nx, ex=ex)

    server = _EsiServer(regions={10000002: []})

    store: dict = {}
    async with _service_over(
        server, settings=_freshness_service([10000002]).settings
    ) as service:
        with patch.object(job_lock.aioredis, "from_url", return_value=_RecorderCacheFails(store)):
            with caplog.at_level("WARNING"):
                await service.run_aggregation()  # must not raise

    assert server.regions_requested() == [10000002]  # the run really ran
    assert _loud_records(caplog) == [
        (
            "fastapi_app.services.background_aggregation", "WARNING",
            "failed to record ingest outcome",
        )
    ]
    assert INGEST_KEY not in store
    # And the swallow does not strand the lock: release still happened in the finally.
    assert bg_agg.AGGREGATION_LOCK_KEY not in store


async def test_run_aggregation_rejects_non_list_region_config(caplog):
    """A region config that is not a list of int aborts the run before the
    concurrency lock is ever created, so a misconfigured deployment cannot
    occupy the lock slot or open a database engine it will never use."""
    caplog.set_level("ERROR")  # the type guard logs at ERROR
    service = _make_service()
    service.settings.AGGREGATION_REGION_IDS = "10000002"  # str, not list[int]

    with patch.object(service, "_concurrency_lock") as lock:
        await service.run_aggregation()

    lock.assert_not_called()  # bailed before ever touching the lock
    assert "CRITICAL_ERROR_AGG_SERVICE" in caplog.text


async def test_run_aggregation_rejects_region_list_containing_a_non_int(caplog):
    """The type guard has two clauses — `not isinstance(..., list)` AND
    `not all(isinstance(x, int) ...)`. A LIST carrying a non-int element clears
    the first clause and must be caught by the second: env parsing can yield
    `["10000002"]` from a JSON string list, which would otherwise reach ESI as a
    string region id. Asserts the exact level and full message, so dropping the
    element check cannot be masked by some other ERROR record."""
    caplog.set_level("ERROR")
    service = _make_service()
    service.settings.AGGREGATION_REGION_IDS = [10000002, "not-an-int"]

    with patch.object(service, "_concurrency_lock") as lock:
        await service.run_aggregation()

    lock.assert_not_called()  # bailed before ever touching the lock
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        (
            "ERROR",
            "CRITICAL_ERROR_AGG_SERVICE: AGGREGATION_REGION_IDS is not a list of int: "
            "[10000002, 'not-an-int'] (type: <class 'list'>) Aborting aggregation.",
        )
    ]


async def test_run_aggregation_skips_on_empty_region_list(caplog):
    """An empty list clears the type guard (all() is vacuously true) and trips
    the separate emptiness guard, which is a WARNING skip rather than an ERROR
    abort — and still returns ahead of the lock."""
    caplog.set_level("WARNING")  # the emptiness guard logs at WARNING
    service = _make_service()
    service.settings.AGGREGATION_REGION_IDS = []

    with patch.object(service, "_concurrency_lock") as lock:
        await service.run_aggregation()

    lock.assert_not_called()
    assert "AGGREGATION_REGION_IDS is empty" in caplog.text


# --- Per-region fetch loop -------------------------------------------------
# regions_ok/regions_failed are load-bearing: they are the sole input to the
# freshness record's outcome, so a miscount silently changes what readiness
# reports. These exercise the loop directly; the end-to-end consequences of the
# same counters are covered by the freshness tests above.


async def test_fetch_regions_isolates_one_regions_failure(caplog):
    """A fetch error in one region must not lose the other region's contracts,
    and must land in regions_failed rather than regions_ok."""
    caplog.set_level("ERROR")  # the per-region failure logs at ERROR
    service = _make_service()
    service.esi_client.get_public_contracts = AsyncMock(
        side_effect=[RuntimeError("ESI 500"), [_ship_contract_dict(920001)]]
    )

    contracts, regions_ok, regions_failed = await service._fetch_regions(
        [10000002, 10000043]
    )

    assert [c["contract_id"] for c in contracts] == [920001]
    assert regions_ok == 1
    assert regions_failed == 1
    assert "Failed to fetch contracts for region 10000002" in caplog.text


async def test_fetch_regions_joins_every_healthy_region_into_one_batch(caplog):
    """Each region the real client reads whole counts as ok, an empty one included, and
    its contracts join the batch under their own region's stamp."""
    server = _EsiServer(
        regions={
            10000002: [_courier_contract_dict(920001)],
            10000019: [],
            10000043: [_courier_contract_dict(920002)],
        }
    )

    async with _service_over(server) as service:
        contracts, regions_ok, regions_failed = await service._fetch_regions(
            [10000002, 10000019, 10000043]
        )

    assert [(c["contract_id"], c["_hb_region_id"]) for c in contracts] == [
        (920001, 10000002),
        (920002, 10000043),
    ]
    assert (regions_ok, regions_failed) == (3, 0)
    assert _loud_records(caplog) == []


async def test_fetch_regions_stamps_each_contract_with_its_own_region():
    """Two successful regions: each contract must carry the region it was
    fetched FROM. A global stamp would give both contracts the same id."""
    service = _make_service()
    first = _ship_contract_dict(920003)
    second = _ship_contract_dict(920004)
    # The shared fixture pre-stamps every contract with region 10000002, which is
    # also the FIRST region fetched here — so a run that never stamped anything
    # would still satisfy the first contract's assertion by accident. Overwrite
    # both stamps with a value no region uses, making the assertion reachable
    # only if the fetch loop actually writes the stamp.
    first["_hb_region_id"] = -1
    second["_hb_region_id"] = -1
    service.esi_client.get_public_contracts = AsyncMock(side_effect=[[first], [second]])

    contracts, regions_ok, regions_failed = await service._fetch_regions(
        [10000002, 10000043]
    )

    stamped = {c["contract_id"]: c["_hb_region_id"] for c in contracts}
    assert stamped == {920003: 10000002, 920004: 10000043}
    assert regions_ok == 2
    assert regions_failed == 0


async def test_apply_dev_limit_truncates_and_warns(caplog):
    """With a limit configured, an over-limit batch is truncated to the limit."""
    caplog.set_level("WARNING")  # the DEV_MODE truncation logs at WARNING
    service = _make_service()
    service.settings.AGGREGATION_DEV_CONTRACT_LIMIT = 2
    batch = [_ship_contract_dict(cid) for cid in (920005, 920006, 920007)]

    limited = service._apply_dev_limit(batch)

    assert [c["contract_id"] for c in limited] == [920005, 920006]
    assert "DEV_MODE: Limiting contracts to process from 3 to 2." in caplog.text


async def test_apply_dev_limit_passes_through_when_unset(caplog):
    """Limit 0 (the production setting) must not truncate or warn."""
    caplog.set_level("WARNING")
    service = _make_service()
    service.settings.AGGREGATION_DEV_CONTRACT_LIMIT = 0
    batch = [_ship_contract_dict(cid) for cid in (920008, 920009, 920010)]

    limited = service._apply_dev_limit(batch)

    assert [c["contract_id"] for c in limited] == [920008, 920009, 920010]
    assert "DEV_MODE" not in caplog.text


async def test_apply_dev_limit_passes_through_when_none(caplog):
    """AGGREGATION_DEV_CONTRACT_LIMIT is typed `int | None`, so None is a reachable
    value distinct from 0. The guard is truthiness-first, so None short-circuits
    before the `> 0` comparison that would raise on a None operand — the batch
    passes through untruncated and unwarned, exactly as it does for 0."""
    caplog.set_level("WARNING")
    service = _make_service()
    service.settings.AGGREGATION_DEV_CONTRACT_LIMIT = None
    batch = [_ship_contract_dict(cid) for cid in (920011, 920012, 920013)]

    limited = service._apply_dev_limit(batch)

    assert [c["contract_id"] for c in limited] == [920011, 920012, 920013]
    assert "DEV_MODE" not in caplog.text


# --- Start-location system resolution ---------------------------------------
#
# ESI's public contract payload carries a location id and no system id, so
# Contract.start_location_system_id stayed NULL for every ingested row and the
# system_ids filter matched nothing. Ingestion resolves NPC stations through
# GET /v2/universe/stations/, which is public and returns `system_id`.
#
# Coverage is partial by construction. A systematic 5.9% sample of production
# (2,000 contracts, 2026-08-01) found 99.80% in NPC stations and 0.20% in
# player-owned Upwell structures, whose /universe/structures/ route needs a token
# carrying esi-universe.read_structures.v1 and 403s for structures the character
# cannot reach. Ingestion holds no user tokens, so structures stay NULL. That
# ratio is a property of The Forge; structure-heavy regions would shift it hard.


async def test_npc_station_contract_gets_its_solar_system(db_session: AsyncSession):
    """A contract in an NPC station stores the system id ESI reports for that station."""
    service = _make_service()
    service.esi_client.get_universe_station = AsyncMock(
        return_value={"station_id": 60003760, "system_id": 30000142, "name": "Jita IV - Moon 4"}
    )
    contract = dict(_ship_contract_dict(910101))
    contract["start_location_id"] = 60003760
    contract["type"] = "courier"  # skip the item-fetch loop entirely

    await service._process_contracts(db_session, [contract])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 910101))
    ).scalar_one()
    assert row.start_location_system_id == 30000142
    service.esi_client.get_universe_station.assert_awaited_once_with(60003760)


async def test_player_structure_contract_keeps_a_null_system_and_is_never_requested(
    db_session: AsyncSession,
):
    """An Upwell structure resolves to nothing AND costs no ESI request.

    /universe/structures/ requires an ACL-scoped token, so a tokenless lookup can only
    fail. Issuing it anyway would spend ESI error budget (100 errors/60s buys a 420)
    on a location that still could not be resolved — so the range gate must keep the
    request from being made at all, not merely swallow its failure.
    """
    service = _make_service()
    service.esi_client.get_universe_station = AsyncMock(
        return_value={"station_id": 0, "system_id": 30000142}
    )
    contract = dict(_ship_contract_dict(910102))
    contract["start_location_id"] = 1_035_466_617_946  # Upwell structure id
    contract["type"] = "courier"

    await service._process_contracts(db_session, [contract])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 910102))
    ).scalar_one()
    assert row.start_location_system_id is None
    service.esi_client.get_universe_station.assert_not_awaited()


async def test_a_known_station_survives_an_esi_outage_and_is_not_refetched(
    db_session: AsyncSession,
):
    """Station→system is static, so an already-resolved pair is read back from the
    contracts table instead of ESI.

    Two properties in one, because they are the same mechanism: the lookup is skipped
    (steady state costs zero requests) and the stored system survives a total ESI
    failure. Without the read-back, the upsert — which copies every supplied column on
    conflict — would write NULL over every resolved system the moment
    /universe/stations/ went down, blanking the filter site-wide for a full cycle.
    """
    service = _make_service()
    service.esi_client.get_universe_station = AsyncMock(
        side_effect=RuntimeError("ESI is down")
    )
    # A prior run already resolved this station.
    seed = dict(_ship_contract_dict(910103))
    seed["start_location_id"] = 60008494
    seed["type"] = "courier"
    db_session.add(
        Contract(
            contract_id=910103,
            title="Seed",
            price=1,
            collateral=0,
            status="outstanding",
            type="courier",
            issuer_id=1,
            issuer_corporation_id=1,
            start_location_id=60008494,
            start_location_system_id=30002187,
            start_location_region_id=10000020,
            for_corporation=False,
            date_issued=datetime.now(timezone.utc) - timedelta(days=1),
            date_expired=datetime.now(timezone.utc) + timedelta(days=7),
        )
    )
    await db_session.flush()

    # A NEW contract in the SAME station, re-ingested alongside the existing one.
    fresh = dict(_ship_contract_dict(910104))
    fresh["start_location_id"] = 60008494
    fresh["type"] = "courier"

    await service._process_contracts(db_session, [seed, fresh])

    rows = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id.in_([910103, 910104]))
        )
    ).scalars().all()
    assert {r.contract_id: r.start_location_system_id for r in rows} == {
        910103: 30002187,
        910104: 30002187,
    }
    service.esi_client.get_universe_station.assert_not_awaited()


async def test_station_resolution_failure_leaves_the_system_null_without_aborting(
    db_session: AsyncSession,
):
    """A failed station lookup degrades that one location to NULL; the run continues
    and the contract's other columns still persist. The row stays retryable because
    the next run finds no stored pair for that station and asks again."""
    service = _make_service()
    service.esi_client.get_universe_station = AsyncMock(
        side_effect=RuntimeError("ESI 500")
    )
    contract = dict(_ship_contract_dict(910105))
    contract["start_location_id"] = 60003760
    contract["type"] = "courier"

    await service._process_contracts(db_session, [contract])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 910105))
    ).scalar_one()
    assert row.start_location_system_id is None
    assert row.start_location_region_id == 10000002  # the rest of the row survived
    service.esi_client.get_universe_station.assert_awaited_once_with(60003760)


async def test_a_station_payload_without_a_system_id_resolves_to_null(
    db_session: AsyncSession,
):
    """ESI omits fields rather than sending falsy ones (ESI-3), so a payload missing
    `system_id` must read as unresolved rather than as system 0. Note the STRUCTURE
    route names the same concept `solar_system_id` — a future structure path copying
    this code path unchanged would silently read None for every structure."""
    service = _make_service()
    service.esi_client.get_universe_station = AsyncMock(
        return_value={"station_id": 60003760, "name": "Jita IV - Moon 4"}
    )
    contract = dict(_ship_contract_dict(910106))
    contract["start_location_id"] = 60003760
    contract["type"] = "courier"

    await service._process_contracts(db_session, [contract])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 910106))
    ).scalar_one()
    assert row.start_location_system_id is None


async def test_station_id_range_boundaries_decide_what_is_requested(
    db_session: AsyncSession,
):
    """Pin BOTH edges of the NPC-station id range so an off-by-one cannot slip through.

    60,000,000 is the first station id and 63,999,999 the last; 59,999,999 and
    64,000,000 are outside and must never be requested.
    """
    service = _make_service()

    async def system_for(station_id: int) -> dict:
        return {"station_id": station_id, "system_id": 30000142}

    service.esi_client.get_universe_station = AsyncMock(side_effect=system_for)

    contracts = []
    for index, location_id in enumerate(
        (59_999_999, 60_000_000, 63_999_999, 64_000_000)
    ):
        contract = dict(_ship_contract_dict(910110 + index))
        contract["start_location_id"] = location_id
        contract["type"] = "courier"
        contracts.append(contract)

    await service._process_contracts(db_session, contracts)

    requested = {
        call.args[0] for call in service.esi_client.get_universe_station.await_args_list
    }
    assert requested == {60_000_000, 63_999_999}


# --- End-location system resolution -----------------------------------------
#
# A courier contract's destination is a location id exactly like its origin, and
# /universe/stations/ answers for it on the same terms. Both halves of the
# station path — the fetch set and the contracts-table read-back — carry the end
# role alongside the start role, because the upsert copies every supplied column
# on conflict: a read-back that covered only starts would let one ESI outage
# write NULL over every known destination corpus-wide.


async def test_courier_end_station_resolves_to_its_solar_system(db_session: AsyncSession):
    """end_location_system_id persists via the same station path as starts."""
    service = _make_service()
    contract = _ship_contract_dict(811)
    contract["type"] = "courier"  # skips item fetching entirely
    contract["end_location_id"] = 60008494
    service.esi_client.get_universe_station = AsyncMock(
        side_effect=lambda sid: {
            60003760: {"system_id": 30000142},
            60008494: {"system_id": 30002187},
        }[sid]
    )

    await service._process_contracts(db_session, [contract])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 811))
    ).scalar_one()
    assert row.start_location_system_id == 30000142
    assert row.end_location_system_id == 30002187


async def test_structure_end_location_keeps_null_system_and_is_never_requested(
    db_session: AsyncSession,
):
    """Player-structure destinations stay NULL and never spend ESI error budget."""
    service = _make_service()
    contract = _ship_contract_dict(812)
    contract["type"] = "courier"
    contract["end_location_id"] = 1_040_000_000_000  # Upwell structure id range
    calls = []
    service.esi_client.get_universe_station = AsyncMock(
        side_effect=lambda sid: calls.append(sid) or {"system_id": 30000142}
    )

    await service._process_contracts(db_session, [contract])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 812))
    ).scalar_one()
    assert row.end_location_system_id is None
    assert 1_040_000_000_000 not in calls


async def test_a_known_end_station_survives_an_esi_outage(db_session: AsyncSession):
    """The DB read-back covers END pairs too — without it, an outage run would
    re-resolve from scratch, get nothing, and bulk_upsert would write NULL over
    every known destination (the start-side hazard, end-column edition)."""
    service = _make_service()
    first = _ship_contract_dict(813)
    first["type"] = "courier"
    first["end_location_id"] = 60008494
    service.esi_client.get_universe_station = AsyncMock(
        side_effect=lambda sid: {
            60003760: {"system_id": 30000142},
            60008494: {"system_id": 30002187},
        }[sid]
    )
    await service._process_contracts(db_session, [first])

    # Second sighting: ESI down for stations. The pair must come from the table.
    service.esi_client.get_universe_station = AsyncMock(side_effect=Exception("ESI down"))
    again = _ship_contract_dict(813)
    again["type"] = "courier"
    again["end_location_id"] = 60008494
    await service._process_contracts(db_session, [again])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 813))
    ).scalar_one()
    assert row.end_location_system_id == 30002187


async def test_resolved_names_survive_a_degraded_name_resolution_run(
    db_session: AsyncSession,
):
    """A transient /universe/names failure makes resolve_ids_to_names return a
    partial map (per-chunk errors are swallowed in the ESI client). Re-sighted
    contracts must keep their previously-resolved display names rather than
    having them blanked until the next successful run (F008 decision log D10)."""
    service = _make_service()
    first = _ship_contract_dict(814)
    first["type"] = "courier"  # skips item fetching; carries both location columns
    first["end_location_id"] = 60008494
    first["issuer_id"] = 91000001
    first["issuer_corporation_id"] = 98000001
    service.esi_client.resolve_ids_to_names = AsyncMock(
        return_value={
            60003760: "Jita IV - Moon 4 - Caldari Navy Assembly Plant",
            60008494: "Amarr VIII (Oris) - Emperor Family Academy",
            91000001: "Resolved Pilot",
            98000001: "Resolved Corp",
        }
    )
    service.esi_client.get_universe_station = AsyncMock(
        side_effect=lambda sid: {
            60003760: {"system_id": 30000142},
            60008494: {"system_id": 30002187},
        }[sid]
    )
    await service._process_contracts(db_session, [first])

    # Second sighting: the names outage yields an empty map for every ID.
    service.esi_client.resolve_ids_to_names = AsyncMock(return_value={})
    again = dict(first)
    await service._process_contracts(db_session, [again])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 814))
    ).scalar_one()
    assert row.start_location_name == "Jita IV - Moon 4 - Caldari Navy Assembly Plant"
    assert row.end_location_name == "Amarr VIII (Oris) - Emperor Family Academy"
    assert row.issuer_name == "Resolved Pilot"
    assert row.issuer_corporation_name == "Resolved Corp"


async def test_a_renamed_entity_updates_on_the_next_successful_run(
    db_session: AsyncSession,
):
    """Preserving names on NULL must not freeze them: a successful resolution
    carrying a genuinely changed name still overwrites the stored one."""
    service = _make_service()
    contract = _ship_contract_dict(815)
    contract["issuer_corporation_id"] = 98000001
    service.esi_client.resolve_ids_to_names = AsyncMock(
        return_value={
            60003760: "Jita IV - Moon 4 - Caldari Navy Assembly Plant",
            1: "Resolved Pilot",
            98000001: "Old Corp Name",
        }
    )
    await service._process_contracts(db_session, [contract])

    service.esi_client.resolve_ids_to_names = AsyncMock(
        return_value={
            60003760: "Jita IV - Moon 4 - Caldari Navy Assembly Plant",
            1: "Resolved Pilot",
            98000001: "New Corp Name",
        }
    )
    await service._process_contracts(db_session, [dict(contract)])

    row = (
        await db_session.execute(select(Contract).where(Contract.contract_id == 815))
    ).scalar_one()
    assert row.issuer_corporation_name == "New Corp Name"


async def test_a_spec_minimal_contract_persists_with_absent_optionals_null_or_defended(
    db_session: AsyncSession,
):
    """TEST-22: a payload carrying ONLY the fields the committed ESI snapshot marks
    required — contract_id, date_issued, date_expired, issuer_corporation_id,
    issuer_id, type — must persist. The snapshot's optional fields (buyout,
    collateral, days_to_complete, end_location_id, for_corporation, price, reward,
    start_location_id, title, volume) are each either defended with a default the
    corpus really has (collateral 0.0, for_corporation False) or land as NULL —
    price included, which aborted the whole batch while its column was NOT NULL."""
    from datetime import datetime, timedelta, timezone

    service = _make_service()
    # Armed with a WORKING return precisely so the not-awaited assertion below is
    # meaningful: an unarmed MagicMock could never be awaited, which would satisfy
    # the assertion for a reason that has nothing to do with the guard (TEST-15).
    service.esi_client.get_universe_station = AsyncMock(
        return_value={"station_id": 60003760, "system_id": 30000142}
    )
    live_expiry = datetime.now(timezone.utc) + timedelta(days=7)
    spec_minimal = {
        "contract_id": 910099,
        "issuer_id": 1,
        "issuer_corporation_id": 1,
        "type": "courier",  # item-less by construction; no item fetch to stub
        "date_issued": "2026-07-01T00:00:00Z",
        "date_expired": live_expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
        # The fetch layer annotates every contract with its working region;
        # not an ESI field.
        "_hb_region_id": 10000002,
    }

    await service._process_contracts(db_session, [spec_minimal])

    row = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id == 910099)
        )
    ).scalar_one()
    assert row.price is None
    assert row.collateral == 0.0
    assert row.for_corporation is False
    assert row.title is None
    assert row.reward is None
    assert row.volume is None
    assert row.buyout is None
    assert row.days_to_complete is None
    assert row.start_location_id is None
    assert row.end_location_id is None
    # And the absence COSTS nothing upstream: `_npc_station_ids` guards on
    # `is not None`, so a contract naming no location must produce no station
    # lookup at all. Without the guard every location-less contract in a page
    # would send ESI a request for station `None` — a per-row round trip whose
    # only possible answer is an error, on the most common shape in the corpus.
    service.esi_client.get_universe_station.assert_not_awaited()


# --- Field mapping, optional-date parsing, and the two guards nothing reads ---


async def test_every_mapped_contract_field_lands_on_its_own_column(
    db_session: AsyncSession,
):
    """One payload, DISTINCT values in every mapped field, asserted per column.

    The mapping is a flat dict literal, which is exactly the shape where a
    copy-paste swaps two keys and nothing notices: `reward` and `volume` are both
    plain floats read straight off the payload, so exchanging them produces a row
    that is internally consistent, passes every schema check, and quietly reverses
    the reward-per-m3 sort the whole courier surface is built on.

    Every value here is distinct from every other, including across TYPES, because a
    swap is only observable when the two fields disagree. The `status` default and a
    supplied `status` are separate tests below for the same reason — one payload
    cannot exercise both arms of the same `.get`.
    """
    service = _make_service()
    payload = _ship_contract_dict(920101)
    payload.update({
        # The identifiers, each a different number, so a key swapped for its
        # neighbour is visible. `type` belongs here as much as any of them: it is
        # read straight off the payload beside `status`, and the two are adjacent
        # string keys — the plainest copy/paste there is.
        "type": "auction",
        "issuer_id": 771,
        "issuer_corporation_id": 772,
        "start_location_id": 60003760,
        "end_location_id": 60003761,
        "status": "outstanding",
        "title": "Distinctly Titled Lot",
        "for_corporation": True,
        "collateral": 4_400_000.0,
        "reward": 1_100_000.0,
        "volume": 2_200.0,
        "buyout": 3_300_000.0,
        "days_to_complete": 6,
        "price": 5_500_000.0,
        # Pinned rather than clock-relative, because this assertion is about the
        # MAPPING and needs an exact expected value. The row is never read back
        # through the list endpoint here, so the TEST-17 liveness concern that makes
        # other fixtures relative does not apply.
        "date_expired": "2027-02-03T04:05:06Z",
    })

    await service._process_contracts(db_session, [payload])

    row = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id == 920101)
        )
    ).scalar_one()
    # `type` first, because it is the field with the widest blast radius: it drives
    # the segment counts, the ingestion item-fetch partition and watchlist
    # eligibility, and a wrong value is invisible to all of them at write time
    # because each of those reads the SOURCE payload rather than the stored row.
    assert row.type == "auction"
    assert row.issuer_id == 771
    assert row.issuer_corporation_id == 772
    assert row.start_location_id == 60003760
    assert row.end_location_id == 60003761
    assert row.start_location_region_id == 10000002  # stamped by the fetch loop
    assert row.status == "outstanding"
    assert row.title == "Distinctly Titled Lot"
    assert row.for_corporation is True
    assert float(row.collateral) == 4_400_000.0
    assert float(row.reward) == 1_100_000.0
    assert float(row.volume) == 2_200.0
    assert float(row.buyout) == 3_300_000.0
    assert row.days_to_complete == 6
    assert float(row.price) == 5_500_000.0
    # Both dates asserted as EXACT values, not as a relation between them. "expiry is
    # after issue" is a digest: it holds for any constant far enough in the future, so
    # a mapping that replaced every expiry with a fixed date would satisfy it while
    # storing the same instant for the whole corpus (TEST-25).
    assert row.date_issued == datetime(2026, 7, 1, tzinfo=timezone.utc)
    assert row.date_expired == datetime(2027, 2, 3, 4, 5, 6, tzinfo=timezone.utc)


async def test_an_absent_status_persists_as_unknown(db_session: AsyncSession):
    """ESI marks `status` optional on the public route and the column is NOT NULL.

    The default is what stands between a status-less contract and an IntegrityError
    that aborts the whole batch — the TEST-22 shape, which `price` already paid for.
    """
    service = _make_service()
    payload = _ship_contract_dict(920102)
    payload.pop("status", None)

    await service._process_contracts(db_session, [payload])

    row = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id == 920102)
        )
    ).scalar_one()
    assert row.status == "unknown"


async def test_a_populated_date_completed_is_parsed_and_an_absent_one_is_null(
    db_session: AsyncSession,
):
    """`_parse_esi_datetime`'s None arm runs on every public contract and is unasserted.

    `date_completed` is the only optional DATE in the mapping, so it is the only field
    that exercises the None arm at all — every other date is required. The populated
    arm never runs against public data (ESI does not send it there) but does for the
    character/corp contracts the column is kept for, so both are pinned here rather
    than one being left to a future reader to guess at.

    Both arms in one test because they are two arms of ONE `.get`, and asserting them
    separately would let a mapping that always returns None pass the absent case while
    the populated case was written for a different contract id.
    """
    service = _make_service()
    absent = _ship_contract_dict(920103)
    populated = _ship_contract_dict(920104)
    populated["date_completed"] = "2026-07-05T12:30:00Z"

    await service._process_contracts(db_session, [absent, populated])

    rows = {
        row.contract_id: row
        for row in (
            await db_session.execute(
                select(Contract).where(Contract.contract_id.in_([920103, 920104]))
            )
        ).scalars()
    }
    assert rows[920103].date_completed is None
    assert rows[920104].date_completed == datetime(
        2026, 7, 5, 12, 30, tzinfo=timezone.utc
    )



async def test_absent_item_flags_persist_as_null_and_false(db_session: AsyncSession):
    """ESI sends `is_blueprint_copy` true-or-ABSENT, never false (TEST-18).

    So the absent arm is the ordinary case for every non-blueprint item in the corpus,
    and it must persist as NULL rather than False: `is_bpc=false` compiles to "contains
    no offered blueprint copy", and a mapping that defaulted the flag to False would
    make that filter agree with itself while saying nothing about the data.
    `is_singleton` is the opposite convention — a real `.get(..., False)` default — so
    the two are asserted together to keep the distinction visible.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[
            # Neither flag supplied: the shape ESI sends for an ordinary packaged item.
            {"record_id": 9201071, "type_id": 587, "quantity": 1, "is_included": True},
            # The two flags DISAGREE in both directions, across two rows. Supplying
            # them together and both true makes them indistinguishable: reading
            # is_singleton out of `is_blueprint_copy` — an ordinary copy/paste between
            # adjacent boolean keys — then satisfies every assertion. Each row pins one
            # flag as set while the other is absent.
            {
                "record_id": 9201072, "type_id": 588, "quantity": 1,
                "is_included": True, "is_singleton": True,
            },
            {
                "record_id": 9201073, "type_id": 589, "quantity": 1,
                "is_included": True, "is_blueprint_copy": True,
            },
        ]
    )

    await service._process_contracts(db_session, [_ship_contract_dict(920107)])

    items = {
        item.record_id: item
        for item in (
            await db_session.execute(
                select(ContractItem).where(
                    ContractItem.record_id.in_([9201071, 9201072, 9201073])
                )
            )
        ).scalars()
    }
    # Neither supplied.
    assert items[9201071].is_blueprint_copy is None, "absent must not become False"
    assert items[9201071].is_singleton is False, "the documented default did not apply"
    # Only is_singleton supplied — so a mapping reading it from the blueprint key fails.
    assert items[9201072].is_singleton is True, "a supplied singleton flag was overridden"
    assert items[9201072].is_blueprint_copy is None, "the blueprint flag leaked from singleton"
    # Only is_blueprint_copy supplied — the mirror.
    assert items[9201073].is_blueprint_copy is True, "a supplied blueprint flag was dropped"
    assert items[9201073].is_singleton is False, "the singleton flag leaked from blueprint"


@pytest.mark.parametrize("limit", [5, 3], ids=["limit_above_batch", "limit_equals_batch"])
async def test_apply_dev_limit_passes_through_a_batch_at_or_under_the_limit(
    caplog, limit: int
):
    """A configured limit the batch does not EXCEED truncates nothing and warns nothing.

    The three tested paths are limit<len, 0 and None; this is the fourth corner, and
    the only one where the limit is ACTIVE but does not fire. It is also the one a
    developer actually runs into — a limit set generously enough to keep working — so
    a spurious DEV_MODE warning here would be permanent noise in every dev log.

    Both sides of the comparison are parametrized because the guard is `>` and the row
    it closes says `<=`: with only the strictly-under case, flipping `>` to `>=` warns
    and truncates at exactly the limit while every test still passes. An off-by-one on
    a real boundary is the plainest kind of surviving edit there is.
    """
    caplog.set_level("WARNING")
    service = _make_service()
    service.settings.AGGREGATION_DEV_CONTRACT_LIMIT = limit
    batch = [_ship_contract_dict(cid) for cid in (920108, 920109, 920110)]

    limited = service._apply_dev_limit(batch)

    assert [c["contract_id"] for c in limited] == [920108, 920109, 920110]
    # No WARNING at all, rather than "no line containing DEV_MODE". The claim is that a
    # limit which does not fire is silent; excluding one marker string leaves every
    # other warning text free to appear in dev logs on every run forever.
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == []


async def test_freshness_recorder_treats_an_unparseable_prior_as_no_prior(
    monkeypatch: pytest.MonkeyPatch,
):
    """A prior record that is not JSON at all is a distinct branch from one that is
    valid JSON but not an object, and only the latter has a test.

    `json.loads` raises for the unparseable case and returns cleanly for `"[]"`, so the
    two arrive at `prior_success = None` by different routes — one through the
    `except (ValueError, TypeError)`, one through the `isinstance` check. Narrowing that
    except clause (dropping `ValueError` is the natural half, since `TypeError` is what
    a non-str would raise) lets the exception escape to the OUTER swallow, which logs
    "failed to record ingest outcome" and skips the SET entirely — so the corrupt key is
    never repaired and every future run re-reads the same garbage.

    Observed on a FAILING run on purpose: `last_success_at` only reports the prior value
    when the current outcome is not itself a success, so a passing run would overwrite
    it with `now` and hide which branch produced it (TEST-25).
    """
    service = _freshness_service([10000002])
    service.esi_client.get_public_contracts = AsyncMock(
        side_effect=RuntimeError("region fetch down")
    )

    store: dict = {INGEST_KEY: "not json at all"}
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        await service.run_aggregation()

    # The key was REPAIRED, not left holding the garbage it started with.
    record = json.loads(store[INGEST_KEY])
    assert record["outcome"] == "failure"
    # No prior success could be recovered from an unparseable record, and inventing
    # one would report the site as fresher than it is.
    assert record["last_success_at"] is None


# --- Malformed ESI dates: per-field policy (Sam's decision, 2026-08-09) ---
#
# One unparseable date used to abort the WHOLE aggregation run. `_fetch_regions`
# concatenates every page of every configured region before a single
# `_process_contracts` call, so the same bad contract was re-processed and re-failed
# every hour for as long as it stayed listed, which for a public contract is up to two
# weeks. Nothing surfaced it: /ready reports the failure but never fails
# readiness, and the frontend has no staleness signal at all.
#
# The policy now follows the COLUMN, because the three dates are not interchangeable:
#   - date_issued / date_expired are required by ESI and NOT NULL here, and
#     date_expired is the liveness filter and the default sort — there is no honest
#     value to substitute, so the contract is skipped and counted.
#   - date_completed is optional, nullable, and never sent on the public route, so a
#     malformed value degrades to NULL and costs the contract nothing.


def _skip_samples() -> list:
    """Every sample of the skip counter, across ALL reason labels.

    Reading one label series cannot see a second one appearing beside it: an increment
    under a NEW reason — say a separate label for the optional-date degrade — raises the
    "contracts dropped" total that alerts and dashboards read, while a delta measured on
    `malformed_date` alone stays flat and every assertion passes.
    """
    from fastapi_app.core.metrics import contracts_skipped_total

    return [
        sample
        for metric in contracts_skipped_total.collect()
        for sample in metric.samples
        if sample.name.endswith("_total")
    ]


def _skipped_total() -> float:
    """The counter's grand total, summed over every reason label."""
    return sum(sample.value for sample in _skip_samples())


def _skip_reasons() -> set:
    """Which reason labels the counter has actually been incremented under."""
    return {sample.labels["reason"] for sample in _skip_samples()}


@pytest.mark.parametrize("date_field", ["date_issued", "date_expired"])
async def test_a_malformed_required_date_skips_only_its_own_contract(
    db_session: AsyncSession, date_field: str
):
    """The blast radius is now one row, not the run.

    Both healthy siblings must land — one BEFORE the malformed contract in the batch
    and one AFTER it, because a loop that aborted on the first bad row would still
    persist everything ahead of it and pass a test that only looked backwards.
    """
    service = _make_service()
    first, bad, last = (
        _ship_contract_dict(920201),
        _ship_contract_dict(920202),
        _ship_contract_dict(920203),
    )
    bad[date_field] = "not-a-date"

    await service._process_contracts(db_session, [first, bad, last])

    landed = set(
        (
            await db_session.execute(
                select(Contract.contract_id).where(
                    Contract.contract_id.in_([920201, 920202, 920203])
                )
            )
        ).scalars()
    )
    assert landed == {920201, 920203}


@pytest.mark.parametrize(
    "bad_value, label",
    [
        ("not-a-date", "unreadable_string"),
        (12345, "wrong_type_int"),
        (["2026-07-05T12:30:00Z"], "wrong_type_list"),
    ],
)
async def test_a_malformed_optional_date_costs_the_contract_nothing(
    db_session: AsyncSession, bad_value, label: str
):
    """date_completed is optional, nullable, and absent from every public payload.

    A contract is not worth withholding from the site over a field the public route
    never sends and no read path consults — so the malformed value becomes the NULL it
    would have been had ESI simply omitted it, and the contract lands.

    Parametrized over JSON SHAPES, not just unreadable strings, and deliberately over
    the same shapes as the required-date test: the two parsers are separate functions,
    so narrowing this one to `except ValueError` — the conventional exception for
    `fromisoformat`, reachable without ever seeing a test — passes every string case
    while an integer or a list raises AttributeError and aborts the run. That is the
    outage this policy exists to prevent, surviving in the half of it that is supposed
    to be the forgiving one.

    The counter is asserted unchanged in the same test rather than in a sibling: the
    claim is that a degraded optional date costs the contract NOTHING, and a metric
    reading "contracts dropped" while the contract persists is part of that cost. An
    alert hung on a number that rises during healthy operation is an alert nobody keeps.
    """
    service = _make_service()
    before = _skipped_total()
    payload = _ship_contract_dict(920204)
    payload["date_completed"] = bad_value

    await service._process_contracts(db_session, [payload])

    row = (
        await db_session.execute(
            select(Contract).where(Contract.contract_id == 920204)
        )
    ).scalar_one()
    assert row.date_completed is None, label
    assert _skipped_total() == before, f"{label}: a persisted contract was counted as dropped"
    assert _skip_reasons() <= {"malformed_date"}, (
        f"{label}: a degraded optional date invented a new skip reason"
    )


async def test_a_skipped_contract_names_itself_and_the_field_in_the_log(
    db_session: AsyncSession, caplog
):
    """The old failure was not self-diagnosing, and that was half its cost.

    A bare ValueError renders the offending STRING but never the contract or the
    region, so the only operational workaround — dropping the region from
    AGGREGATION_REGION_IDS — could not be aimed. The warning now carries the contract
    id and the field name, which is what makes a skip actionable rather than merely
    counted.
    """
    caplog.set_level("WARNING")
    service = _make_service()
    bad = _ship_contract_dict(920205)
    bad["date_expired"] = "not-a-date"

    await service._process_contracts(db_session, [bad])

    warnings = [
        r.getMessage() for r in caplog.records if r.levelname == "WARNING"
    ]
    assert any("920205" in line and "date_expired" in line for line in warnings), warnings


async def test_a_skipped_contract_increments_the_skip_counter(
    db_session: AsyncSession,
):
    """A skip that only logs is a silent data loss with extra steps.

    The counter is what makes "we are quietly dropping listings" answerable without
    reading logs, and it is the signal an alert can be hung on — the gap this whole
    decision surfaced. Measured as a DELTA because Prometheus instruments are
    process-global and other tests in the same run also skip contracts.
    """
    service = _make_service()
    before = _skipped_total()
    bad = _ship_contract_dict(920206)
    bad["date_issued"] = "not-a-date"

    await service._process_contracts(db_session, [bad])

    assert _skipped_total() - before == 1


async def test_a_healthy_batch_never_touches_the_skip_counter(
    db_session: AsyncSession,
):
    """The counter must mean what an alert would read it to mean.

    Without this, a counter incremented unconditionally — or once per contract rather
    than once per skip — reads as a permanent trickle of data loss and trains whoever
    is watching to ignore it.
    """
    service = _make_service()
    before = _skipped_total()

    await service._process_contracts(
        db_session, [_ship_contract_dict(920207), _ship_contract_dict(920208)]
    )

    assert _skipped_total() == before


async def test_a_skipped_contract_is_dropped_from_ITEM_enrichment_too(
    db_session: AsyncSession,
):
    """A skip has to remove the contract from the WHOLE run, not just the parent upsert.

    `contract_items.contract_id` is a foreign key onto `contracts`. Skipping only the
    parent row while the original payload list travels on to item enrichment inserts
    children for a parent that was never written — PostgreSQL aborts the transaction and
    every healthy sibling rolls back with it. That is the original whole-run blast radius
    restored through a different layer, and with a worse error: an IntegrityError naming
    a constraint instead of a ValueError naming a date.

    The other skip tests cannot see this, because the shared service fixture leaves
    `get_contract_items` returning an empty list — so no child row is ever built and the
    foreign key is never exercised. This test arms it deliberately.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[
            {"record_id": 9202101, "type_id": 587, "quantity": 1, "is_included": True},
        ]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Tristan", "group_id": 25, "market_group_id": 1367}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    healthy, malformed = _ship_contract_dict(920210), _ship_contract_dict(920211)
    malformed["date_expired"] = "not-a-date"

    await service._process_contracts(db_session, [healthy, malformed])

    landed = set(
        (
            await db_session.execute(
                select(Contract.contract_id).where(
                    Contract.contract_id.in_([920210, 920211])
                )
            )
        ).scalars()
    )
    assert landed == {920210}, "the healthy sibling was rolled back with the skip"
    # Excluded from the RUN, not filtered out just before persistence: a late
    # filter would still spend an ESI item fetch, plus type and group resolution,
    # on a contract already known to be unstorable.
    service.esi_client.get_contract_items.assert_awaited_once_with(920210)
    # And no orphan child was attempted for the contract that was never written.
    orphans = (
        await db_session.execute(
            select(ContractItem.record_id).where(ContractItem.contract_id == 920211)
        )
    ).scalars().all()
    assert orphans == []


@pytest.mark.parametrize(
    "bad_value, label",
    [
        (None, "explicit_null"),
        (12345, "wrong_type_int"),
        (["2026-07-01T00:00:00Z"], "wrong_type_list"),
    ],
)
async def test_a_required_date_of_the_wrong_SHAPE_is_skipped_like_a_bad_string(
    db_session: AsyncSession, bad_value, label: str
):
    """"Malformed" is a claim about JSON shapes, not only about unparseable strings.

    Each of these reaches a different failure: an explicit null parses to None and then
    violates NOT NULL at insert time, while a number or a list raises AttributeError
    inside the parser. All three abort the batch if only ValueError is isolated, which
    is the same outage under a different traceback — and all three are ordinary upstream
    drift rather than exotic corruption.
    """
    service = _make_service()
    healthy, malformed = _ship_contract_dict(920220), _ship_contract_dict(920221)
    malformed["date_issued"] = bad_value

    await service._process_contracts(db_session, [healthy, malformed])

    landed = set(
        (
            await db_session.execute(
                select(Contract.contract_id).where(
                    Contract.contract_id.in_([920220, 920221])
                )
            )
        ).scalars()
    )
    assert landed == {920220}, label


async def test_a_required_date_that_is_absent_entirely_is_skipped(
    db_session: AsyncSession,
):
    """ESI marks these required, so absence is a spec violation — and TEST-22 is the
    record of what a spec violation costs when the writer assumes presence: a
    price-less contract aborted every ingestion run for as long as it stayed listed.
    Indexing the payload directly would raise KeyError past the ValueError guard."""
    service = _make_service()
    healthy, malformed = _ship_contract_dict(920230), _ship_contract_dict(920231)
    del malformed["date_expired"]

    await service._process_contracts(db_session, [healthy, malformed])

    landed = set(
        (
            await db_session.execute(
                select(Contract.contract_id).where(
                    Contract.contract_id.in_([920230, 920231])
                )
            )
        ).scalars()
    )
    assert landed == {920230}


async def test_the_skip_counter_counts_contracts_rather_than_batches_or_listings(
    db_session: AsyncSession,
):
    """The counter's unit is one dropped contract, and two natural instrumentation
    choices would quietly break that.

    Incrementing once per batch that contained ANY malformed date undercounts a batch
    holding several; deduplicating by contract id — a reasonable-looking way to stop a
    single bad listing spamming an alert — undercounts the same listing on every later
    run, which is precisely the case that matters, since a malformed contract stays
    listed for up to two weeks and is re-processed every hour.

    Both are checked here: two skips in one batch count two, and re-processing the same
    contract counts again.
    """
    service = _make_service()
    before = _skipped_total()
    first, second = _ship_contract_dict(920240), _ship_contract_dict(920241)
    first["date_issued"] = "not-a-date"
    second["date_expired"] = "also-not-a-date"

    await service._process_contracts(db_session, [first, second])
    assert _skipped_total() - before == 2, "a batch of two skips counted as one"

    await service._process_contracts(db_session, [first])
    assert _skipped_total() - before == 3, "the same listing stopped counting on re-sight"


async def test_a_run_that_persists_nothing_records_failure_though_the_fetch_worked(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
):
    """Skipping EVERY contract is an outage, and must not be recorded as a success.

    This is the case the whole per-field policy is most likely to meet. The realistic
    triggers for an unreadable date — an ESI serialization change, a compatibility-date
    bump — are GLOBAL, so they do not corrupt one contract, they corrupt all of them.
    Under the old whole-batch abort that produced a loud failure: outcome `failure`,
    last_success_at frozen, `data_stale` true within two hours.

    Skipping per contract removes the abort, and with it the signal — the fetch
    succeeded, no exception escaped, and the run would report success while having
    written nothing at all. That trades a loud total outage for a silent one, in
    exactly the scenario most likely to occur, which is the opposite of what bounding
    the blast radius was for.

    A run that fetched contracts and persisted none has not ingested anything,
    whatever the reason.
    """
    from fastapi_app.tests.conftest import TEST_DATABASE_URL
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    # run_aggregation builds its OWN session from AsyncSessionLocal, which points at the
    # real DATABASE_URL. Without this bind the run dies on "relation contracts does not
    # exist" and records a failure — so the outcome assertion below would pass for a
    # reason that has nothing to do with what was persisted (TEST-12).
    monkeypatch.setattr(
        bg_agg,
        "AsyncSessionLocal",
        async_sessionmaker(create_async_engine(TEST_DATABASE_URL), expire_on_commit=False),
        raising=False,
    )

    service = _freshness_service([10000002])
    prior = "2026-07-18T00:00:00+00:00"

    malformed = _ship_contract_dict(920250)
    malformed["date_issued"] = "not-a-date"
    service.esi_client.get_public_contracts = AsyncMock(return_value=[malformed])

    store: dict = {
        INGEST_KEY: json.dumps(
            {
                "finished_at": prior,
                "outcome": "success",
                "regions_ok": 1,
                "regions_failed": 0,
                "last_success_at": prior,
            }
        )
    }
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        await service.run_aggregation()

    record = json.loads(store[INGEST_KEY])
    assert record["outcome"] == "failure", "an ingest that wrote nothing reported success"
    # And the staleness clock keeps measuring against the last REAL refresh, so
    # /ready reports data_stale rather than resetting on an empty run.
    assert record["last_success_at"] == prior


async def test_a_run_that_persists_something_still_records_success(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
):
    """The guard must fire on "nothing landed", not on "anything was skipped".

    Without this, the natural over-correction — failing any run that skipped a contract
    — turns one bad listing into a permanently red freshness signal, which is the same
    alarm fatigue by another route.
    """
    from fastapi_app.tests.conftest import TEST_DATABASE_URL
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    # run_aggregation builds its OWN session from AsyncSessionLocal, which points at the
    # real DATABASE_URL. Without this bind the run dies on "relation contracts does not
    # exist" and records a failure — so the outcome assertion below would pass for a
    # reason that has nothing to do with what was persisted (TEST-12).
    monkeypatch.setattr(
        bg_agg,
        "AsyncSessionLocal",
        async_sessionmaker(create_async_engine(TEST_DATABASE_URL), expire_on_commit=False),
        raising=False,
    )

    service = _freshness_service([10000002])
    healthy = _ship_contract_dict(920251)
    malformed = _ship_contract_dict(920252)
    malformed["date_expired"] = "not-a-date"
    service.esi_client.get_public_contracts = AsyncMock(
        return_value=[healthy, malformed]
    )

    store: dict = {}
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        await service.run_aggregation()

    record = json.loads(store[INGEST_KEY])
    assert record["outcome"] == "success"
    assert record["last_success_at"] == record["finished_at"]


async def test_every_skipped_contract_is_counted_and_named_including_the_null_branch(
    db_session: AsyncSession, caplog
):
    """One record per skipped contract, however that contract reached the skip.

    Two skips in one batch, reaching MalformedContractDate by DIFFERENT routes: an
    unreadable string raises out of the parse, while an explicit null parses cleanly
    and is rejected afterwards by the `parsed is None` guard. Instrumentation hung on
    the parser's `except` arm alone — the obvious place to put it — counts and logs the
    first and silently drops the second.

    The batch also makes rate-limiting visible: a warning budget of one per batch, a
    reasonable-looking response to systemic corruption, would leave the second contract
    unnamed while the counter still read two. Both signals are asserted per contract,
    since each is the sole evidence for a listing the site will not show.
    """
    caplog.set_level("WARNING")
    service = _make_service()
    before = _skipped_total()

    unreadable, explicit_null = _ship_contract_dict(920260), _ship_contract_dict(920261)
    unreadable["date_issued"] = "not-a-date"
    explicit_null["date_expired"] = None

    await service._process_contracts(db_session, [unreadable, explicit_null])

    assert _skipped_total() - before == 2, "a skip via the null branch went uncounted"

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(
        "920260" in line and "date_issued" in line for line in warnings
    ), warnings
    assert any(
        "920261" in line and "date_expired" in line for line in warnings
    ), warnings


async def test_zero_persistence_records_failure_even_when_a_region_also_failed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """"Fetched contracts and stored none" is a failure regardless of the fetch counters.

    A partial fetch is normally the better outcome than a failed one — some regions
    answered, so `partial` keeps last_success_at moving. That makes `and regions_failed
    == 0` a natural-looking guard to add here, preserving `partial` whenever any region
    was already down. It is wrong: the counters describe what was FETCHED, and this run
    wrote nothing at all, so treating it as a partial success freshens the staleness
    clock over an empty write — the silent outage the guard exists to prevent, reached
    through the one path that looks like a courtesy.

    The all-regions-succeed case cannot see this, and neither can the existing partial
    test, whose surviving region returns no contracts at all.
    """
    from fastapi_app.tests.conftest import TEST_DATABASE_URL
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    monkeypatch.setattr(
        bg_agg,
        "AsyncSessionLocal",
        async_sessionmaker(create_async_engine(TEST_DATABASE_URL), expire_on_commit=False),
        raising=False,
    )

    prior = "2026-07-18T00:00:00+00:00"
    malformed = _ship_contract_dict(920270)
    malformed["date_issued"] = "not-a-date"

    async def _fetch(region_id, *args, **kwargs):
        if region_id == 10000002:
            return [malformed]          # answered, but nothing in it is storable
        raise RuntimeError("region down")

    service = _freshness_service([10000002, 10000043])
    service.esi_client.get_public_contracts = AsyncMock(side_effect=_fetch)

    store: dict = {
        INGEST_KEY: json.dumps(
            {
                "finished_at": prior,
                "outcome": "success",
                "regions_ok": 2,
                "regions_failed": 0,
                "last_success_at": prior,
            }
        )
    }
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        await service.run_aggregation()

    record = json.loads(store[INGEST_KEY])
    # Guard against a vacuous pass: the run really did see a failed region, so the
    # counters would have produced `partial` on their own (TEST-12).
    assert record["regions_failed"] == 1 and record["regions_ok"] == 1
    assert record["outcome"] == "failure"
    assert record["last_success_at"] == prior


_ABSENT = object()

@pytest.mark.parametrize("field", ["date_issued", "date_expired"])
@pytest.mark.parametrize(
    "bad_value, shape",
    [
        ("not-a-date", "unreadable_string"),
        (None, "explicit_null"),
        (12345, "wrong_type_int"),
        (_ABSENT, "absent_key"),
    ],
)
async def test_every_shape_of_bad_required_date_is_counted_and_named(
    db_session: AsyncSession, caplog, field: str, bad_value, shape: str
):
    """Counted and named for EVERY shape and BOTH required fields, not just one of each.

    The persistence tests already cover these shapes, but persistence alone cannot see
    where the skip happened. A prefilter that dropped unstorable contracts before
    `_build_contract_rows` — a natural place to put a guard, and cheaper than building a
    row to throw it away — still skips the contract while bypassing the shared counter
    and warning entirely. The site loses a listing and nothing says so.

    The four shapes reach the skip through three different mechanisms: a raise out of
    the parse, a KeyError on the lookup, and the post-parse `parsed is None` guard. Any
    instrumentation attached to fewer than all three leaks one of them silently.
    """
    caplog.set_level("WARNING")
    service = _make_service()
    before = _skipped_total()

    payload = _ship_contract_dict(920280)
    if bad_value is _ABSENT:
        del payload[field]
    else:
        payload[field] = bad_value

    await service._process_contracts(db_session, [payload])

    assert _skipped_total() - before == 1, f"{field}/{shape} was skipped uncounted"
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(
        "920280" in line and field in line for line in warnings
    ), f"{field}/{shape} was skipped unnamed: {warnings}"


async def test_a_contract_with_both_dates_malformed_counts_once(
    db_session: AsyncSession, caplog
):
    """The counter's unit is one dropped CONTRACT, not one validation error.

    Every other fixture corrupts a single field, so a refactor that validated both
    required dates — collecting errors rather than raising at the first, which is the
    ordinary way to give better diagnostics — could increment once per error and pass
    all of them. One contract would then read as two dropped listings, and a metric
    that overstates data loss is as unusable as one that understates it: the number is
    only worth alerting on if it means what its name says.
    """
    caplog.set_level("WARNING")
    service = _make_service()
    before = _skipped_total()
    payload = _ship_contract_dict(920290)
    payload["date_issued"] = "not-a-date"
    payload["date_expired"] = None

    await service._process_contracts(db_session, [payload])

    assert _skipped_total() - before == 1, "one contract counted as more than one drop"
    assert (
        await db_session.execute(
            select(Contract.contract_id).where(Contract.contract_id == 920290)
        )
    ).scalar_one_or_none() is None

    # Collapsing to one count must not also collapse to an unnamed warning: an
    # aggregate "unreadable required dates" line satisfies the count while naming
    # neither field, which is the diagnosis gap this policy was partly written to close.
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(
        "920290" in line and ("date_issued" in line or "date_expired" in line)
        for line in warnings
    ), warnings


@pytest.mark.parametrize(
    "bad_value, label",
    [
        ("not-a-date", "unreadable_string"),
        (12345, "wrong_type_int"),
    ],
)
async def test_a_malformed_optional_date_clears_a_previously_stored_one(
    db_session: AsyncSession, bad_value, label: str
):
    """The degrade has to hold on RE-SIGHTING, which is the only path production uses.

    Every contract is re-fetched each run, so the upsert's ON CONFLICT arm is where a
    stored date_completed actually meets a malformed one — and that arm is different SQL
    from the fresh insert the other optional-date tests exercise. Adding date_completed
    to preserve_on_null would keep the old value there, which is a defensible-sounding
    change (the column is exactly the shape preserve_on_null exists for: nullable, and
    NULL can mean "unknown this run"). It is wrong here: the policy says an unreadable
    optional date is stored as the NULL ESI would have sent, not that the last readable
    value is retained forever.

    Seeded through the same writer rather than by hand, so the "before" state is one
    ingestion can really produce (TEST-18).
    """
    service = _make_service()
    first = _ship_contract_dict(920300)
    first["date_completed"] = "2026-07-05T12:30:00Z"
    await service._process_contracts(db_session, [first])

    stored = (
        await db_session.execute(
            select(Contract.date_completed).where(Contract.contract_id == 920300)
        )
    ).scalar_one()
    assert stored is not None, "the fixture never stored a value to be cleared"

    resighted = _ship_contract_dict(920300)
    resighted["date_completed"] = bad_value
    await service._process_contracts(db_session, [resighted])

    assert (
        await db_session.execute(
            select(Contract.date_completed).where(Contract.contract_id == 920300)
        )
    ).scalar_one() is None, f"{label}: a stale completion date survived the degrade"


# --- Upsert batch boundaries (register N-8) ----------------------------------
#
# Both upsert loops in _process_contracts slice their row list at a module-level
# size so no single statement approaches asyncpg's 32767 bind-parameter ceiling.
# The sizes were function-local literals until this row: unmonkeypatchable, so
# crossing either boundary meant a 500-row fixture and neither loop had a test.
# TEST-11 is the rule they are here for — a chunked writer whose fixture fits in
# one chunk passes identically with the loop replaced by a single first-slice
# write.


async def test_the_contract_upsert_crosses_its_batch_boundary(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """With the contract batch size forced to 2 and THREE contracts, the loop must
    issue TWO bounded writes of 2 and 1 — and every contract must persist.

    The sizes are asserted, not just the rows, because "every row landed" is equally
    true of a loop that was never chunked at all: one `bulk_upsert(..., contract_values)`
    passes a row assertion while removing the bound this constant exists to enforce, and
    only shows up at corpus scale as an asyncpg bind-parameter overflow that rolls back
    the run (TEST-11). Dropping the last slice and never slicing at all are opposite
    regressions, and the recorded sizes are what separates them.
    """
    monkeypatch.setattr(bg_agg, "CONTRACT_UPSERT_BATCH_SIZE", 2)

    batches: list[int] = []
    real_bulk_upsert = bg_agg.bulk_upsert

    async def recording_bulk_upsert(session, model, rows, **kwargs):
        if model is Contract:
            batches.append(len(rows))
        return await real_bulk_upsert(session, model, rows, **kwargs)

    monkeypatch.setattr(bg_agg, "bulk_upsert", recording_bulk_upsert)

    service = _make_service()
    cids = [920400, 920401, 920402]
    await service._process_contracts(db_session, [_ship_contract_dict(c) for c in cids])

    assert batches == [2, 1]
    stored = set(
        (
            await db_session.execute(
                select(Contract.contract_id).where(Contract.contract_id.in_(cids))
            )
        ).scalars()
    )
    assert stored == set(cids)


async def test_the_item_upsert_crosses_its_batch_boundary(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Same boundary one level down: with the item batch size forced to 2 and THREE
    items on one contract, the loop must issue TWO bounded writes of 2 and 1, and
    every item row must land.

    Sized independently of the contract loop — item rows carry fewer columns, so the
    two loops have different headroom under the same bind cap and one must be
    testable without moving the other. The sizes are asserted for the same reason as
    the contract loop's: a single unbounded `bulk_upsert(..., all_items)` satisfies
    every row assertion here while removing the bound entirely.
    """
    monkeypatch.setattr(bg_agg, "ITEM_UPSERT_BATCH_SIZE", 2)

    batches: list[int] = []
    real_bulk_upsert = bg_agg.bulk_upsert

    async def recording_bulk_upsert(session, model, rows, **kwargs):
        if model is ContractItem:
            batches.append(len(rows))
        return await real_bulk_upsert(session, model, rows, **kwargs)

    monkeypatch.setattr(bg_agg, "bulk_upsert", recording_bulk_upsert)

    service = _make_service()
    record_ids = [9204100, 9204101, 9204102]
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[
            {"record_id": rid, "type_id": 587, "quantity": 1, "is_included": True}
            for rid in record_ids
        ]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 1367}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(920410)])

    assert batches == [2, 1]
    stored = set(
        (
            await db_session.execute(
                select(ContractItem.record_id).where(
                    ContractItem.contract_id == 920410
                )
            )
        ).scalars()
    )
    assert stored == set(record_ids)


# --- Station read-back chunking and mixed batches (register N-7) -------------


async def test_the_known_station_read_back_crosses_the_chunk_boundary(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The contracts-table read-back chunks its id list too, and its loop had no
    boundary test — the two existing ones cover the status UPDATEs and the skip SELECT.

    Three DISTINCT stations, not one: a read-back that stops after its first chunk
    still answers correctly for a single station, so a one-station fixture cannot tell
    the loop from its first step (TEST-24). The stations are seeded through the writer
    so the already-known state is one ingestion really produces (TEST-26), and the
    second run's lookup is armed to RAISE — an unresolved station then writes NULL,
    which is what makes a dropped chunk visible in the stored rows rather than only in
    the call count.
    """
    service = _make_service()
    stations = {60003760: 30000142, 60008494: 30002187, 60011866: 30002510}

    async def system_for(station_id: int) -> dict:
        return {"station_id": station_id, "system_id": stations[station_id]}

    service.esi_client.get_universe_station = AsyncMock(side_effect=system_for)

    def _at(cid: int, station_id: int) -> dict:
        contract = dict(_ship_contract_dict(cid))
        contract["start_location_id"] = station_id
        contract["type"] = "courier"
        return contract

    seeded = [_at(920500 + i, s) for i, s in enumerate(stations)]
    await service._process_contracts(db_session, seeded)

    # Every station is now stored. Force one chunk per station and re-ingest with the
    # lookup broken: anything the read-back misses cannot be recovered from ESI.
    monkeypatch.setattr(db_upsert, "UPDATE_ID_CHUNK_SIZE", 1)
    service.esi_client.get_universe_station = AsyncMock(
        side_effect=RuntimeError("ESI is down")
    )
    statements, original_execute = _recording_statements(db_session)
    try:
        await service._process_contracts(db_session, seeded)
    finally:
        db_session.execute = original_execute

    # One SELECT per chunk in the start role. Three chunks of one station each, so a
    # loop that ran to completion issued three; a de-chunked read-back issues ONE and
    # still returns every pair, which is why the rows below cannot see it.
    assert len(_selects_reading(statements, "start_location_system_id")) == 3
    rows = (
        await db_session.execute(
            select(Contract.start_location_id, Contract.start_location_system_id)
            .where(Contract.contract_id.in_([c["contract_id"] for c in seeded]))
        )
    ).all()
    assert dict(rows) == stations
    service.esi_client.get_universe_station.assert_not_awaited()


async def test_a_batch_mixing_a_known_station_with_an_unknown_one_fetches_only_the_unknown(
    db_session: AsyncSession,
):
    """The read-back returns a PARTIAL answer, and the code has to fall through to ESI
    for the remainder rather than treating any hit as a complete one.

    The all-known test pins the skip and the all-unknown tests pin the fetch; neither
    can see an early return taken whenever the read-back found *something*, which would
    leave every station first seen in a batch alongside a known one permanently NULL.
    """
    service = _make_service()

    known = dict(_ship_contract_dict(920510))
    known["start_location_id"] = 60003760
    known["type"] = "courier"
    service.esi_client.get_universe_station = AsyncMock(
        return_value={"station_id": 60003760, "system_id": 30000142}
    )
    await service._process_contracts(db_session, [known])

    fresh = dict(_ship_contract_dict(920511))
    fresh["start_location_id"] = 60008494
    fresh["type"] = "courier"
    service.esi_client.get_universe_station = AsyncMock(
        return_value={"station_id": 60008494, "system_id": 30002187}
    )
    await service._process_contracts(db_session, [known, fresh])

    rows = (
        await db_session.execute(
            select(Contract.contract_id, Contract.start_location_system_id)
            .where(Contract.contract_id.in_([920510, 920511]))
        )
    ).all()
    assert dict(rows) == {920510: 30000142, 920511: 30002187}
    # Only the station the read-back could not answer for costs a request.
    service.esi_client.get_universe_station.assert_awaited_once_with(60008494)


# --- The two unchunk-tested status UPDATE loops (register N-9) ---------------
#
# test_id_list_updates_batch_across_the_chunk_boundary crosses the boundary for the
# COMPLETED-set and ship-flag loops. The ENRICHMENT_INCOMPLETE loop and the
# non-ship clear are separate loops over separate id sets, each able to stop after
# its first chunk independently of the two that are pinned.


async def test_the_incomplete_status_update_crosses_the_chunk_boundary(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Every contract whose enrichment degraded must be marked retryable, not just the
    first chunk's worth — a contract left at its previous status is silently withheld
    from the recovery the status exists to trigger."""
    monkeypatch.setattr(db_upsert, "UPDATE_ID_CHUNK_SIZE", 1)

    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        side_effect=lambda cid: [
            {"record_id": cid, "type_id": 587, "quantity": 1, "is_included": True}
        ]
    )
    # Type resolution fails, so every item lands with no type_name and no category:
    # all three contracts belong to the incomplete set and none to the completed one.
    service.esi_client.get_universe_type = AsyncMock(side_effect=RuntimeError("ESI 500"))

    cids = [920520, 920521, 920522]
    statements, original_execute = _recording_statements(db_session)
    try:
        await service._process_contracts(db_session, [_ship_contract_dict(c) for c in cids])
    finally:
        db_session.execute = original_execute

    # Three chunks of one id each. A single UPDATE over the whole set marks all three
    # contracts correctly too, so the statuses below cannot tell chunked from
    # unchunked — only the count can, and unchunked is the regression that breaks at
    # corpus scale rather than in this fixture.
    assert len(_updates_setting(statements, "item_processing_status")) == 3

    statuses = (
        await db_session.execute(
            select(Contract.item_processing_status)
            .where(Contract.contract_id.in_(cids))
            .order_by(Contract.contract_id)
        )
    ).scalars().all()
    assert statuses == ["ENRICHMENT_INCOMPLETE"] * 3


async def test_the_non_ship_clear_crosses_the_chunk_boundary(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The clear arm of the ship flag chunks its own id list, and a first-chunk-only
    clear leaves stale positives in the ships-only default view — which is precisely
    what an ENRICHMENT_VERSION bump exists to repair.

    Both states come from the writer: run one flags all three as ships, the bump
    re-enriches them as non-ships (a corrected answer, not a degraded one), and the
    clear must reach every one of them across three chunks.
    """
    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        side_effect=lambda cid: [
            {"record_id": cid, "type_id": 587, "quantity": 1, "is_included": True}
        ]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 4}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    cids = [920530, 920531, 920532]
    await service._process_contracts(db_session, [_ship_contract_dict(c) for c in cids])
    flags = (
        await db_session.execute(
            select(Contract.is_ship_contract)
            .where(Contract.contract_id.in_(cids))
            .order_by(Contract.contract_id)
        )
    ).scalars().all()
    assert flags == [True] * 3, "precondition: all three stale flags must be set first"

    monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", contract_enrichment.ENRICHMENT_VERSION + 1)
    monkeypatch.setattr(db_upsert, "UPDATE_ID_CHUNK_SIZE", 1)
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Mining Barge", "category_id": 25}
    )
    db_session.expire_all()
    statements, original_execute = _recording_statements(db_session)
    try:
        await service._process_contracts(db_session, [_ship_contract_dict(c) for c in cids])
    finally:
        db_session.execute = original_execute

    # Only the CLEAR arm assigns is_ship_contract here: the set arm runs over an empty
    # id set because the corrected enrichment resolves these as a non-ship category, so
    # this count belongs to the clear loop alone and does not move when a neighbouring
    # loop changes. Three chunks of one id; one unbounded UPDATE clears all three flags
    # just as correctly and is invisible to the rows below.
    assert len(_updates_setting(statements, "is_ship_contract")) == 3

    db_session.expire_all()
    rows = (
        await db_session.execute(
            select(Contract.contract_id, Contract.is_ship_contract)
            .where(Contract.contract_id.in_(cids))
        )
    ).all()
    assert dict(rows) == {cid: False for cid in cids}


# --- Failure BEFORE the region fetch (register N-18) -------------------------


@pytest.mark.parametrize("failing_site", ["esi_client_enter", "session_factory"])
async def test_a_failure_before_the_region_fetch_records_failure_with_zero_counters(
    monkeypatch: pytest.MonkeyPatch, failing_site: str
):
    """A run that dies before it ever asks ESI for a region still has to leave a
    freshness record, and the counters it carries are their initial 0/0.

    Every other forced-failure test fails at or after the fetch, so the counters it
    asserts were populated by _fetch_regions; none of them can see the pre-fetch
    window, where regions_ok and regions_failed are still the initial values declared
    beside the lock. That window is the one an operator most needs recorded — a
    ContractAggregationService that cannot open its ESI client or its session is
    broken in a way no region-level counter will ever describe — and a
    "record only when we have counters worth recording" edit is invisible without it.

    Two failing sites, not one: the same outcome is reached through the ESI client's
    __aenter__ and through the session factory, on different sides of the `async with`
    nesting (TEST-28 — one behavior, two routes, and instrumentation naturally attaches
    to whichever route the author was looking at).
    """
    import json as _json

    service = _freshness_service([10000002, 10000043])
    service.esi_client.get_public_contracts = AsyncMock(return_value=[])

    if failing_site == "esi_client_enter":
        service.esi_client.__aenter__.side_effect = RuntimeError("ESI client unusable")
    else:
        def boom_factory():
            raise RuntimeError("session factory unusable")

        monkeypatch.setattr(bg_agg, "AsyncSessionLocal", boom_factory, raising=False)

    prior = "2026-07-18T00:00:00+00:00"
    store: dict = {
        INGEST_KEY: _json.dumps(
            {
                "finished_at": prior,
                "outcome": "success",
                "regions_ok": 2,
                "regions_failed": 0,
                "last_success_at": prior,
            }
        )
    }
    before = _gauge_value()
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        await service.run_aggregation()  # must not raise: the scheduler owns this job

    record = _json.loads(store[INGEST_KEY])
    assert record["outcome"] == "failure"
    assert record["regions_ok"] == 0
    assert record["regions_failed"] == 0
    # The record was rewritten rather than left alone — a run that stops this early
    # must still move finished_at, or staleness cannot tell "no run" from "run failed".
    assert record["finished_at"] != prior
    assert record["last_success_at"] == prior
    assert _gauge_value() == before
    # The claim is that this happened BEFORE the fetch. Without this the test passes
    # identically for a failure anywhere in the run, since 0/0 is also what a
    # zero-region config would record.
    service.esi_client.get_public_contracts.assert_not_awaited()


async def test_the_upsert_batch_sizes_stay_under_asyncpgs_bind_parameter_ceiling(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The two boundary tests constrain each loop against ITS configured size. This
    constrains the size itself, which they cannot.

    Both of them replace the constants with 2, so a throughput tune raising either one
    past the ceiling is invisible to them — and the overflow never appears in a fixture.
    It appears at corpus scale, as asyncpg refusing a statement and the whole run
    rolling back, which is the outage the chunking exists to prevent.

    The row WIDTH is read from the rows the writer actually hands to bulk_upsert, not
    from the model (TEST-18: the model declares what may exist, the writer decides what
    does) and not from a hand-copied count that would drift. Adding a mapped column
    therefore moves this guard on its own, which is the other way the product can cross
    the ceiling without either constant changing.
    """
    ASYNCPG_MAX_BIND_PARAMS = 32_767

    widths: dict = {}
    real_bulk_upsert = bg_agg.bulk_upsert

    async def recording_bulk_upsert(session, model, rows, **kwargs):
        if rows:
            widths[model] = max(widths.get(model, 0), max(len(row) for row in rows))
        return await real_bulk_upsert(session, model, rows, **kwargs)

    monkeypatch.setattr(bg_agg, "bulk_upsert", recording_bulk_upsert)

    service = _make_service()
    service.esi_client.get_contract_items = AsyncMock(
        return_value=[
            {"record_id": 9206000, "type_id": 587, "quantity": 1, "is_included": True}
        ]
    )
    service.esi_client.get_universe_type = AsyncMock(
        return_value={"name": "Rifter", "group_id": 25, "market_group_id": 1367}
    )
    service.esi_client.get_universe_group = AsyncMock(
        return_value={"name": "Frigate", "category_id": 6}
    )

    await service._process_contracts(db_session, [_ship_contract_dict(920600)])

    # Neither product is a measurement until the instrument has seen both row shapes
    # (TEST-15): an absent model would otherwise make its half of this test vacuous.
    assert Contract in widths and ContractItem in widths

    assert bg_agg.CONTRACT_UPSERT_BATCH_SIZE * widths[Contract] <= ASYNCPG_MAX_BIND_PARAMS
    assert bg_agg.ITEM_UPSERT_BATCH_SIZE * widths[ContractItem] <= ASYNCPG_MAX_BIND_PARAMS


# --- ingestion metrics and the log lines that carry the same numbers ---
# Production has no metrics scraper, so the log is where an operator reads these. Each
# test below therefore checks the counter AND the line, never one standing in for both.

RUN_DURATION_COUNT = "hangar_bay_ingest_run_duration_seconds_count"
STAGE_DURATION_COUNT = "hangar_bay_ingest_stage_duration_seconds_count"
ITEM_FETCHES = "hangar_bay_ingest_contract_item_fetches_total"
ITEM_ROWS_FETCHED = "hangar_bay_ingest_items_fetched_total"
STAGES = ["sweep", "persist_contracts", "fetch_items", "enrich", "persist_items"]


def _runs_observed() -> dict[str, float]:
    """How many run durations have been observed under each outcome label."""
    return {
        outcome: metric_value(RUN_DURATION_COUNT, job="aggregation", outcome=outcome)
        for outcome in {"success", "partial", "failure"} | label_values(RUN_DURATION_COUNT, "outcome")
    }


def _stages_observed() -> dict[str, float]:
    return {
        stage: metric_value(STAGE_DURATION_COUNT, stage=stage)
        for stage in {*STAGES} | label_values(STAGE_DURATION_COUNT, "stage")
    }


def _item_fetches_counted() -> dict[str, float]:
    return {
        result: metric_value(ITEM_FETCHES, result=result)
        for result in {"complete", "empty", "gone", "failed"} | label_values(ITEM_FETCHES, "result")
    }


def _increases(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    """The entries that moved, and by how much."""
    return {
        key: value - before.get(key, 0.0)
        for key, value in after.items()
        if value != before.get(key, 0.0)
    }


def _info_lines(caplog, prefix: str) -> list[str]:
    """The aggregation service's INFO lines starting with `prefix`, durations masked."""
    return [
        re.sub(r"duration=\d+\.\ds", "duration=<n>s", record.getMessage())
        for record in caplog.records
        if record.name == "fastapi_app.services.background_aggregation"
        and record.levelno == logging.INFO
        and record.getMessage().startswith(prefix)
    ]


def _run_line(outcome: str, *, complete=0, empty=0, gone=0, failed=0) -> str:
    return (
        f"Aggregation run finished: outcome={outcome} duration=<n>s "
        f"item_fetches_complete={complete} item_fetches_empty={empty} "
        f"item_fetches_gone={gone} item_fetches_failed={failed}"
    )


@asynccontextmanager
async def _test_database_sessions(monkeypatch: pytest.MonkeyPatch):
    """Point run_aggregation's own sessions at the test database for one block."""
    from fastapi_app.tests.conftest import TEST_DATABASE_URL
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(TEST_DATABASE_URL)
    monkeypatch.setattr(
        bg_agg, "AsyncSessionLocal", async_sessionmaker(engine, expire_on_commit=False)
    )
    try:
        yield
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "region_results, outcome",
    [
        ([[], []], "success"),
        ([[], RuntimeError("ESI 500")], "partial"),
        ([RuntimeError("ESI 500"), RuntimeError("ESI 500")], "failure"),
    ],
)
async def test_run_duration_is_observed_once_per_outcome(caplog, region_results, outcome):
    service = _freshness_service([10000002, 10000043])
    service.esi_client.get_public_contracts = AsyncMock(side_effect=region_results)

    store: dict = {}
    before = _runs_observed()
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        with caplog.at_level("INFO"):
            await service.run_aggregation()

    assert _increases(before, _runs_observed()) == {outcome: 1}
    assert _info_lines(caplog, "Aggregation run finished") == [_run_line(outcome)]
    assert json.loads(store[INGEST_KEY])["outcome"] == outcome


async def test_an_aborted_run_observes_its_duration_as_a_failure(caplog):
    """An abort reports through a second call site from the one a finished run uses."""
    service = _freshness_service([10000002])
    service.esi_client.get_public_contracts = AsyncMock(return_value=[_ship_contract_dict(940001)])
    service._process_contracts = AsyncMock(side_effect=RuntimeError("simulated abort"))

    before = _runs_observed()
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis({})):
        with caplog.at_level("INFO"):
            await service.run_aggregation()

    assert _increases(before, _runs_observed()) == {"failure": 1}
    assert _info_lines(caplog, "Aggregation run finished") == [_run_line("failure")]


async def test_run_duration_measures_from_lock_acquisition_to_the_outcome(
    monkeypatch: pytest.MonkeyPatch, caplog
):
    """A count alone cannot tell a duration from a constant, so the clock is driven here
    and the observed seconds are read back."""
    now = [1000.0]
    monkeypatch.setattr(bg_agg.time, "perf_counter", lambda: now[0])

    async def sweep_for_90_seconds(region_id):
        now[0] += 90.0
        return []

    service = _freshness_service([10000002])
    service.esi_client.get_public_contracts = sweep_for_90_seconds
    run_seconds = "hangar_bay_ingest_run_duration_seconds_sum"
    stage_seconds = "hangar_bay_ingest_stage_duration_seconds_sum"
    run_before = metric_value(run_seconds, job="aggregation", outcome="success")
    sweep_before = metric_value(stage_seconds, stage="sweep")

    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis({})):
        with caplog.at_level("INFO"):
            await service.run_aggregation()

    assert metric_value(
        run_seconds, job="aggregation", outcome="success"
    ) - run_before == pytest.approx(90.0)
    assert metric_value(stage_seconds, stage="sweep") - sweep_before == pytest.approx(90.0)
    assert "outcome=success duration=90.0s" in caplog.text
    assert "stage=sweep duration=90.0s" in caplog.text


async def test_a_lock_skipped_run_observes_no_duration(caplog):
    """A run that never got the lock did no work; a near-zero sample for it would drag
    every percentile of the runs that did."""
    service = _freshness_service([10000002])
    service.esi_client.get_public_contracts = AsyncMock(return_value=[])

    before = _runs_observed(), _stages_observed()
    store: dict = {bg_agg.AGGREGATION_LOCK_KEY: "another-runners-token"}
    with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
        with caplog.at_level("INFO"):
            await service.run_aggregation()

    assert "existing concurrency lock" in caplog.text  # the skip path is the one that ran
    assert (_runs_observed(), _stages_observed()) == before
    assert _info_lines(caplog, "Aggregation run finished") == []


async def test_run_duration_survives_a_freshness_write_failure(caplog):
    """The observation must not depend on Valkey: when the freshness record cannot be
    written, the metric and the log line are all that is left of the run."""

    class _FreshnessWriteFails(_FakeLockRedis):
        async def set(self, key, value, nx=False, ex=None):
            if key == INGEST_KEY:
                raise RuntimeError("valkey blip")
            return await super().set(key, value, nx=nx, ex=ex)

    service = _freshness_service([10000002])
    service.esi_client.get_public_contracts = AsyncMock(return_value=[])

    store: dict = {}
    before = _runs_observed()
    with patch.object(job_lock.aioredis, "from_url", return_value=_FreshnessWriteFails(store)):
        with caplog.at_level("INFO"):
            await service.run_aggregation()

    assert INGEST_KEY not in store
    assert _increases(before, _runs_observed()) == {"success": 1}
    assert _info_lines(caplog, "Aggregation run finished") == [_run_line("success")]
    assert _loud_records(caplog) == [
        (
            "fastapi_app.services.background_aggregation", "WARNING",
            "failed to record ingest outcome",
        )
    ]


async def test_each_stage_logs_its_duration(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """One line and one observation per stage, in the order the stages run."""
    server = _EsiServer(
        item_pages={940010: [[_item_row(9400101, 587)]]},
        regions={10000002: [_ship_contract_dict(940010)]},
    )

    before = _stages_observed()
    async with _test_database_sessions(monkeypatch):
        async with _service_over(
            server, settings=_freshness_service([10000002]).settings
        ) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis({})):
                with caplog.at_level("INFO"):
                    await service.run_aggregation()

    assert _increases(before, _stages_observed()) == dict.fromkeys(STAGES, 1)
    assert _info_lines(caplog, "Ingest stage finished") == [
        f"Ingest stage finished: stage={stage} duration=<n>s" for stage in STAGES
    ]
    assert _loud_records(caplog) == []
    assert await _enrichment_state(db_session, 940010) == (
        True, "COMPLETED", contract_enrichment.ENRICHMENT_VERSION,
    )


async def test_a_stage_that_raises_still_logs_its_duration_and_propagates(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The stage a run died in is the one whose timing matters most."""

    async def refuse(*args, **kwargs):
        raise RuntimeError("simulated upsert failure")

    monkeypatch.setattr(bg_agg, "bulk_upsert", refuse)
    before = _stages_observed()

    with caplog.at_level("INFO"):
        with pytest.raises(RuntimeError, match="simulated upsert failure"):
            await _make_service()._process_contracts(db_session, [_ship_contract_dict(940011)])

    assert _increases(before, _stages_observed()) == {"persist_contracts": 1}
    assert _info_lines(caplog, "Ingest stage finished") == [
        "Ingest stage finished: stage=persist_contracts duration=<n>s"
    ]


def _failed_item_fetches(caplog) -> tuple[list[int], list[str]]:
    """(contracts whose item fetch was logged as failed, every other loud message)."""
    failed: list[int] = []
    others: list[str] = []
    for _, _, message in _loud_records(caplog):
        if match := re.match(r"Failed to fetch items for contract (\d+): ", message):
            failed.append(int(match[1]))
        else:
            others.append(message)
    return failed, others


def _item_response(status: int):
    """An item page answering with a bare `status`."""
    return lambda request: httpx.Response(status)


async def test_item_fetch_results_are_counted_by_contract(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Every contract asked for its items lands in exactly one result, and only a
    complete fetch adds item rows.

    The complete contract holds four rows over two pages, so rows, pages, requests and
    contracts all count differently. The unmappable one answers 200 with a row the mapping cannot
    read: it must read as failed, not as both complete and failed. The 500 is retried
    twice, which must not make it three failures.
    """
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", AsyncMock())
    pages = {
        940020: [[_item_row(1, 587), _item_row(2, 34), _item_row(3, 34)], [_item_row(5, 34)]],  # complete
        940021: [[]],  # empty: 200 with no rows
        940022: [_item_response(204)],  # empty: no content
        940023: [_item_response(403)],  # gone
        940024: [_item_response(404)],  # gone
        940025: [_item_response(500)],  # failed: ESI's fault
        940026: [[{"record_id": 4}]],  # failed: a row with no type_id
        940027: [_item_response(400)],  # failed: a 4xx that says nothing about the contract
    }
    server = _EsiServer(
        item_pages=pages, regions={10000002: [_ship_contract_dict(cid) for cid in pages]}
    )

    before = _item_fetches_counted()
    rows_before = metric_value(ITEM_ROWS_FETCHED)
    async with _test_database_sessions(monkeypatch):
        async with _service_over(
            server, settings=_freshness_service([10000002]).settings
        ) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis({})):
                with caplog.at_level("INFO"):
                    await service.run_aggregation()

    counted = {"complete": 1, "empty": 2, "gone": 2, "failed": 3}
    assert _increases(before, _item_fetches_counted()) == counted
    assert metric_value(ITEM_ROWS_FETCHED) - rows_before == 4
    assert _failed_item_fetches(caplog) == (
        [940023, 940024, 940025, 940026, 940027],
        [
            *(
                "ESI request to /v1/contracts/public/items/940025/?page=1 failed with "
                f"status 500. Attempt {n}/3."
                for n in (1, 2, 3)
            ),
            # The unmappable contract was reached before its row failed to map.
            "3 contracts returned zero items and were not marked COMPLETED (an "
            "item_exchange/auction contract cannot be empty); they stay in the item "
            "re-fetch set.",
        ],
    )
    assert _info_lines(caplog, "Aggregation run finished") == [_run_line("success", **counted)]


async def test_losing_the_page_total_header_shows_up_as_failed_item_fetches(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """If ESI stopped sending X-Pages, no item list could be proven complete and every
    fetch would fail, while the sweep and the commit still succeed and the run records a
    success. The failed count is what makes that visible, in the counter and in the
    run's own line; the outcome deliberately stays what it was.

    A second run follows because the count in the line belongs to its own run: a tally
    carried over would report four.
    """
    contract_ids = [940030, 940031]
    server = _EsiServer(
        item_pages={
            cid: [lambda request: httpx.Response(200, json=[_item_row(1, 587)])]
            for cid in contract_ids
        },
        regions={10000002: [_ship_contract_dict(cid) for cid in contract_ids]},
    )

    store: dict = {}
    before = _item_fetches_counted()
    async with _test_database_sessions(monkeypatch):
        async with _service_over(
            server, settings=_freshness_service([10000002]).settings
        ) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
                with caplog.at_level("INFO"):
                    await service.run_aggregation()
                    await service.run_aggregation()

    assert _increases(before, _item_fetches_counted()) == {"failed": 4}
    assert _failed_item_fetches(caplog) == (contract_ids * 2, [])
    assert _info_lines(caplog, "Aggregation run finished") == [_run_line("success", failed=2)] * 2
    assert json.loads(store[INGEST_KEY])["outcome"] == "success"
    for cid in contract_ids:
        assert await _enrichment_state(db_session, cid) == (False, "PENDING_ITEMS", 0)


async def test_an_aborted_run_still_reports_the_item_fetches_it_made(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The fetches happened whether or not the run went on to commit them."""
    server = _EsiServer(
        item_pages={940040: [[_item_row(1, 587)]], 940041: [_item_response(404)]},
        regions={10000002: [_ship_contract_dict(940040), _ship_contract_dict(940041)]},
    )
    real_upsert = bg_agg.bulk_upsert

    async def refuse_items(db, model, rows, **kwargs):
        if model is ContractItem:
            raise RuntimeError("simulated item write failure")
        return await real_upsert(db, model, rows, **kwargs)

    monkeypatch.setattr(bg_agg, "bulk_upsert", refuse_items)
    async with _test_database_sessions(monkeypatch):
        async with _service_over(
            server, settings=_freshness_service([10000002]).settings
        ) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis({})):
                with caplog.at_level("INFO"):
                    await service.run_aggregation()

    assert _info_lines(caplog, "Aggregation run finished") == [
        _run_line("failure", complete=1, gone=1)
    ]
    assert _failed_item_fetches(caplog) == (
        [940041],
        [
            "An unexpected error occurred during the aggregation process: "
            "simulated item write failure"
        ],
    )


# --- a region that cannot be read whole must not hide what is stored for it ---


async def _visible_contracts(db_session: AsyncSession) -> set[int]:
    """The contracts the site still offers, by the predicate its queries use."""
    rows = await db_session.execute(
        select(Contract.contract_id).where(still_listed_by_esi())
    )
    return set(rows.scalars())


async def test_an_inconsistent_sweep_does_not_hide_live_contracts(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Every sweep of one region straddles a refresh, for the whole of a run.

    Its pages held one of the region's two contracts, so accepting them would restamp
    that one and turn the other into a delisting. Nothing may move instead. The healthy
    region beside it loses a contract for real, which must still disappear: otherwise
    this would pass with the delisting predicate broken.
    """
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", AsyncMock())
    regions = [10000002, 10000043]
    server = _EsiServer(
        regions={
            10000002: [_courier_contract_dict(950001), _courier_contract_dict(950002)],
            10000043: [_courier_contract_dict(950003), _courier_contract_dict(950004)],
        }
    )

    def torn(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        rows = [_courier_contract_dict(950001 if page == 1 else 950005)]
        headers = {"X-Pages": "2", "Last-Modified": f"Tue, 22 Dec 2026 14:0{page}:00 GMT"}
        return httpx.Response(200, json=rows, headers=headers)

    store: dict = {}
    async with _test_database_sessions(monkeypatch):
        async with _service_over(
            server, settings=_freshness_service(regions).settings
        ) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
                await service.run_aggregation()
                assert await _visible_contracts(db_session) == {950001, 950002, 950003, 950004}
                assert _loud_records(caplog) == []

                server.regions = {10000002: torn, 10000043: [_courier_contract_dict(950003)]}
                server.requests.clear()
                await service.run_aggregation()

    assert await _visible_contracts(db_session) == {950001, 950002, 950003}
    assert server.regions_requested() == [10000002] * 6 + [10000043]
    record = json.loads(store[INGEST_KEY])
    assert (record["outcome"], record["regions_ok"], record["regions_failed"]) == ("partial", 1, 1)
    path = "/v1/contracts/public/10000002/"
    reason = f"Page 2 of {path} is from another generation than the pages before it"
    assert [message for _, _, message in _loud_records(caplog)] == [
        f"Sweep 1/3 of {path} was inconsistent: {reason}",
        f"Sweep 2/3 of {path} was inconsistent: {reason}",
        "Failed to fetch contracts for region 10000002: "
        f"ESI request failed with status 200: {reason}",
    ]


async def test_a_run_whose_only_region_is_never_read_whole_is_a_failure(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The one-region production shape: the contracts stay, and the run says so by
    failing. last_success_at keeps the prior success, so /ready reports stale data."""
    prior = "2026-07-18T00:00:00+00:00"
    store: dict = {
        INGEST_KEY: json.dumps({"finished_at": prior, "outcome": "success", "last_success_at": prior})
    }
    server = _EsiServer(
        regions={
            10000002: lambda request: httpx.Response(
                200, json=[], headers={"X-Pages": "2", "Last-Modified": _EsiServer.LAST_MODIFIED}
            )
        }
    )
    async with _test_database_sessions(monkeypatch):
        async with _service_over(
            server, settings=_freshness_service([10000002]).settings
        ) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
                await service.run_aggregation()

    record = json.loads(store[INGEST_KEY])
    assert (record["outcome"], record["last_success_at"]) == ("failure", prior)


async def test_a_page_served_twice_does_not_hide_the_contracts_it_displaced(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Page 2 answers with page 1's rows, under the same generation and page total. Every
    header agrees, so the repeated ids are the only sign that two contracts are missing."""
    ids = [950001, 950002, 950003, 950004]
    server = _EsiServer()

    def two_pages(rows_of_page_2: list[int]):
        def respond(request: httpx.Request) -> httpx.Response:
            page_ids = ids[:2] if request.url.params["page"] == "1" else rows_of_page_2
            return httpx.Response(
                200,
                json=[_courier_contract_dict(cid) for cid in page_ids],
                headers={"X-Pages": "2", "Last-Modified": _EsiServer.LAST_MODIFIED},
            )
        return respond

    store: dict = {}
    async with _test_database_sessions(monkeypatch):
        async with _service_over(
            server, settings=_freshness_service([10000002]).settings
        ) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
                server.regions = {10000002: two_pages(ids[2:])}
                await service.run_aggregation()
                assert await _visible_contracts(db_session) == set(ids)
                assert json.loads(store[INGEST_KEY])["outcome"] == "success"

                server.regions = {10000002: two_pages(ids[:2])}
                await service.run_aggregation()

    assert await _visible_contracts(db_session) == set(ids)
    assert json.loads(store[INGEST_KEY])["outcome"] == "failure"
    path = "/v1/contracts/public/10000002/"
    assert [message for _, _, message in _loud_records(caplog)] == [
        f"Sweep 1/3 of {path} was inconsistent: Repeated contracts in {path}",
        f"Sweep 2/3 of {path} was inconsistent: Repeated contracts in {path}",
        "Failed to fetch contracts for region 10000002: ESI request failed with status 200: "
        f"Repeated contracts in {path}",
    ]


async def test_a_contract_listed_in_two_regions_is_stored_under_the_first(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """One upsert statement cannot write a row twice, so passing both copies on would
    abort the run for every region. Both regions were read whole and both count as ok."""
    regions = [10000043, 10000002]
    server = _EsiServer(
        regions={
            10000043: [_courier_contract_dict(950001), _courier_contract_dict(950002)],
            10000002: [_courier_contract_dict(950002), _courier_contract_dict(950003)],
        }
    )
    store: dict = {}
    async with _test_database_sessions(monkeypatch):
        async with _service_over(
            server, settings=_freshness_service(regions).settings
        ) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
                await service.run_aggregation()

    stored = await db_session.execute(
        select(Contract.contract_id, Contract.start_location_region_id)
    )
    assert dict(stored.tuples().all()) == {
        950001: 10000043, 950002: 10000043, 950003: 10000002,
    }
    assert await _visible_contracts(db_session) == {950001, 950002, 950003}
    record = json.loads(store[INGEST_KEY])
    assert (record["outcome"], record["regions_ok"], record["regions_failed"]) == ("success", 2, 0)
    assert [message for _, _, message in _loud_records(caplog)] == [
        "Region 10000002 lists 1 contracts already read from another region; each is kept "
        "under the region read first."
    ]


async def test_a_region_configured_twice_is_read_once(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    server = _EsiServer(
        regions={
            10000002: [_courier_contract_dict(950001)],
            10000043: [_courier_contract_dict(950002)],
        }
    )
    store: dict = {}
    async with _test_database_sessions(monkeypatch):
        async with _service_over(
            server, settings=_freshness_service([10000002, 10000043, 10000002]).settings
        ) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
                await service.run_aggregation()

    assert server.regions_requested() == [10000002, 10000043]
    assert await _visible_contracts(db_session) == {950001, 950002}
    record = json.loads(store[INGEST_KEY])
    assert (record["outcome"], record["regions_ok"]) == ("success", 2)
    assert _loud_records(caplog) == []


# --- run deadline ------------------------------------------------------------
# One run gets one ESI allowance, kept below the schedule's interval so that its lock
# outlives it. Item fetching stops before the allowance is gone, because every item it
# fetched is wasted if no time is left to look the item's type up. Whatever the run could
# not reach must look exactly as if the run had never asked for it.

HOUR = 3600


@asynccontextmanager
async def _ingestion_over(server, monkeypatch, *, interval=HOUR, budget=2700, regions=None):
    """(service, lock and freshness store) for whole runs against `server`."""
    settings = _freshness_service(regions or [10000002]).settings
    settings.AGGREGATION_SCHEDULER_INTERVAL_SECONDS = interval
    settings.AGGREGATION_RUN_BUDGET_SECONDS = budget
    store: dict = {}
    async with _test_database_sessions(monkeypatch):
        async with _service_over(server, settings=settings) as service:
            with patch.object(job_lock.aioredis, "from_url", return_value=_FakeLockRedis(store)):
                yield service, store


def _slow_items(clock: Clock, seconds: float, rows: list[dict]):
    """An item page that takes `seconds` to arrive."""

    def respond(request: httpx.Request) -> httpx.Response:
        clock.advance(seconds)
        return httpx.Response(200, json=rows, headers={"X-Pages": "1"})

    return respond


async def _contract_and_item_rows(db_session: AsyncSession) -> tuple[list, list]:
    """Every stored contract and item row, whole, read from the database itself."""
    contracts = await db_session.execute(
        select(Contract.__table__).order_by(Contract.contract_id)
    )
    items = await db_session.execute(
        select(ContractItem.__table__).order_by(ContractItem.record_id)
    )
    return list(contracts.all()), list(items.all())


@pytest.mark.parametrize(
    "interval, budget, run_seconds, item_seconds",
    [
        pytest.param(3600, 2700, 2700, 2400, id="production"),
        pytest.param(7200, 2700, 2700, 2400, id="a-longer-interval-adds-nothing"),
        pytest.param(3600, 3600, 2700, 2400, id="budget-too-long-for-the-interval"),
        pytest.param(3600, 0, 2700, 2400, id="zero-leaves-only-the-interval-cap"),
        pytest.param(3600, -5, 2700, 2400, id="negative-leaves-only-the-interval-cap"),
        pytest.param(600, 2700, 450, 300, id="short-interval"),
        pytest.param(300, 2700, 225, 150, id="interval-shorter-than-the-full-reserve"),
    ],
)
async def test_run_budget_is_clamped_below_the_interval(
    db_session: AsyncSession, monkeypatch, interval, budget, run_seconds, item_seconds
):
    """Clamped rather than refused at startup, where an error would keep the site down.

    Item fetching sees an earlier deadline than the run, and type lookups see the run's.
    """
    Clock(monkeypatch)
    seconds_left = {}
    server = _EsiServer(
        item_pages={960001: [[_item_row(1, 587)]]},
        regions={10000002: [_ship_contract_dict(960001)]},
    )

    def noting_time_left(request: httpx.Request) -> httpx.Response:
        route = esi_route_label(request.url.path)
        seconds_left.setdefault(route, set()).add(service.esi_client.deadline.remaining())
        return server(request)

    async with _ingestion_over(
        noting_time_left, monkeypatch, interval=interval, budget=budget
    ) as (service, store):
        await service.run_aggregation()

    assert json.loads(store[INGEST_KEY])["outcome"] == "success"
    assert seconds_left == {
        "region_contracts": {run_seconds},
        "universe_resolve": {run_seconds},
        "contract_items": {item_seconds},
        "universe_static": {run_seconds},
    }


async def test_items_not_reached_in_one_run_are_fetched_by_the_next(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Two of four contracts fit. They are stored complete, and the other two are listed
    and waiting: not failed, not attempted, and mentioned once rather than once each. The
    second run starts with a full allowance and asks for those two only."""
    clock = Clock(monkeypatch)
    ids = [960001, 960002, 960003, 960004]
    server = _EsiServer(
        item_pages={cid: [_slow_items(clock, 1200, [_item_row(cid, 587)])] for cid in ids},
        regions={10000002: [_ship_contract_dict(cid) for cid in ids]},
    )
    before = _item_fetches_counted()
    async with _ingestion_over(server, monkeypatch) as (service, store):
        with caplog.at_level("INFO"):
            await service.run_aggregation()

        assert [await _enrichment_state(db_session, cid) for cid in ids] == [
            (True, "COMPLETED", contract_enrichment.ENRICHMENT_VERSION),
            (True, "COMPLETED", contract_enrichment.ENRICHMENT_VERSION),
            (False, "PENDING_ITEMS", 0),
            (False, "PENDING_ITEMS", 0),
        ]
        assert await _visible_contracts(db_session) == set(ids)
        assert _increases(before, _item_fetches_counted()) == {"complete": 2}
        assert _info_lines(caplog, "Aggregation run finished") == [_run_line("success", complete=2)]
        assert [message for _, _, message in _loud_records(caplog)] == [
            "Item fetching stopped with 2 contracts left for the next run: ESI request "
            "failed with status 0: No time left to request "
            "/v1/contracts/public/items/960003/?page=1"
        ]
        assert bg_agg.AGGREGATION_LOCK_KEY not in store

        server.requests.clear()
        caplog.clear()
        await service.run_aggregation()

    assert [len(server.item_pages_requested(cid)) for cid in ids] == [0, 0, 1, 1]
    for cid in ids:
        assert await _enrichment_state(db_session, cid) == (
            True, "COMPLETED", contract_enrichment.ENRICHMENT_VERSION
        )
    assert _loud_records(caplog) == []


async def test_an_item_fetch_cut_short_leaves_the_reserve_whole(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The second contract is slow, then fails, with a moment of item time left. Retrying
    it would eat into the time kept for type lookups, and the first contract's items need
    those to be worth storing. The cut-short fetch is not a failed one: nothing is known
    to be wrong with the contract."""
    clock = Clock(monkeypatch)
    left_at_type_lookup = []

    def slow_failure(request: httpx.Request) -> httpx.Response:
        clock.advance(2399.9)
        return httpx.Response(503)

    server = _EsiServer(
        item_pages={960001: [[_item_row(1, 587)]], 960002: [slow_failure], 960003: [[]]},
        regions={10000002: [_ship_contract_dict(cid) for cid in (960001, 960002, 960003)]},
    )
    before = _item_fetches_counted()
    async with _ingestion_over(server, monkeypatch) as (service, _):
        lookup = service.esi_client.get_universe_type

        async def noting_lookup(type_id):
            left_at_type_lookup.append(round(service.esi_client.deadline.remaining(), 1))
            return await lookup(type_id)

        service.esi_client.get_universe_type = noting_lookup
        with caplog.at_level("INFO"):
            await service.run_aggregation()

    assert left_at_type_lookup == [300.1]
    assert len(server.item_pages_requested(960002)) == 1
    assert server.item_pages_requested(960003) == []
    assert await _enrichment_state(db_session, 960001) == (
        True, "COMPLETED", contract_enrichment.ENRICHMENT_VERSION
    )
    for cid in (960002, 960003):
        assert await _enrichment_state(db_session, cid) == (False, "PENDING_ITEMS", 0)
    assert _increases(before, _item_fetches_counted()) == {"complete": 1}
    assert _info_lines(caplog, "Aggregation run finished") == [_run_line("success", complete=1)]
    assert _failed_item_fetches(caplog) == (
        [],
        [
            "ESI request to /v1/contracts/public/items/960002/?page=1 failed with status "
            "503. Attempt 1/3.",
            "Item fetching stopped with 2 contracts left for the next run: ESI request "
            "failed with status 0: A wait of 0.5s would outlast the deadline",
        ],
    )


async def test_a_short_interval_still_fetches_items(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """At 300 s the whole allowance is under the full reserve, which would leave item
    fetching no time in any run, for ever."""
    clock = Clock(monkeypatch)
    ids = [960001, 960002, 960003]
    server = _EsiServer(
        item_pages={cid: [_slow_items(clock, 80, [_item_row(cid, 587)])] for cid in ids},
        regions={10000002: [_ship_contract_dict(cid) for cid in ids]},
    )
    async with _ingestion_over(server, monkeypatch, interval=300) as (service, _):
        await service.run_aggregation()

    states = [(await _enrichment_state(db_session, cid))[1] for cid in ids]
    assert states == ["COMPLETED", "COMPLETED", "PENDING_ITEMS"]


async def test_a_sweep_that_runs_out_of_time_hides_nothing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The first region uses up the run, so neither is read. Both keep every contract, the
    run is a failure, and the next run is not held to the spent deadline."""
    clock = Clock(monkeypatch)
    regions = {
        10000002: [_courier_contract_dict(960001)],
        10000043: [_courier_contract_dict(960002)],
    }
    server = _EsiServer(regions=dict(regions))

    def slow_failure(request: httpx.Request) -> httpx.Response:
        clock.advance(2700)
        return httpx.Response(503)

    async with _ingestion_over(server, monkeypatch, regions=list(regions)) as (service, store):
        await service.run_aggregation()
        first = json.loads(store[INGEST_KEY])
        rows = await _contract_and_item_rows(db_session)
        assert await _visible_contracts(db_session) == {960001, 960002}
        assert _loud_records(caplog) == []

        server.regions[10000002] = slow_failure
        server.requests.clear()
        clock.advance(HOUR)
        await service.run_aggregation()

        assert server.regions_requested() == [10000002]
        assert await _contract_and_item_rows(db_session) == rows
        assert await _visible_contracts(db_session) == {960001, 960002}
        record = json.loads(store[INGEST_KEY])
        assert (record["outcome"], record["regions_ok"], record["regions_failed"]) == (
            "failure", 0, 2,
        )
        assert record["last_success_at"] == first["last_success_at"]
        assert bg_agg.AGGREGATION_LOCK_KEY not in store

        server.regions = dict(regions)
        await service.run_aggregation()
        assert json.loads(store[INGEST_KEY])["outcome"] == "success"


async def test_a_deadline_that_passes_during_a_write_does_not_undo_it(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Deadlines stop requests, never database work: the swept contracts are stored and
    stamped, and only what still needed ESI is left for the next run."""
    clock = Clock(monkeypatch)
    write = bg_agg.bulk_upsert

    async def slow_write(session, model, rows, **kwargs):
        await write(session, model, rows, **kwargs)
        clock.advance(2700)

    monkeypatch.setattr(bg_agg, "bulk_upsert", slow_write)
    server = _EsiServer(
        item_pages={960001: [[_item_row(1, 587)]]},
        regions={10000002: [_ship_contract_dict(960001)]},
    )
    async with _ingestion_over(server, monkeypatch) as (service, store):
        await service.run_aggregation()

    assert await _visible_contracts(db_session) == {960001}
    assert await _enrichment_state(db_session, 960001) == (False, "PENDING_ITEMS", 0)
    assert server.item_pages_requested(960001) == []
    assert json.loads(store[INGEST_KEY])["outcome"] == "success"
    assert [message for _, _, message in _loud_records(caplog)] == [
        "Item fetching stopped with 1 contracts left for the next run: ESI request failed "
        "with status 0: No time left to request /v1/contracts/public/items/960001/?page=1"
    ]


class _LookupRunsOut(_EsiServer):
    """ESI that answers one static lookup too late, and only to say it failed."""

    def __init__(self, clock: Clock, path: str, **kwargs):
        super().__init__(**kwargs)
        self.clock = clock
        self.path = path
        self.late = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.late and request.url.path == self.path:
            self.requests.append(request)
            self.clock.advance(2700)
            return httpx.Response(503)
        return super().__call__(request)


@pytest.mark.parametrize(
    "path, kind",
    [("/v3/universe/types/587/", "Type"), ("/v1/universe/groups/25/", "Group")],
)
async def test_a_type_lookup_that_runs_out_of_time_leaves_the_contract_as_it_was(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog, path, kind
):
    """Both contracts are fetched again after an enrichment fix, and time runs out while
    one item's type or group is looked up. Writing that item without its type would blank the name
    and category already stored, so its contract keeps its rows and its place in the
    queue. The other contract's types were cached, so it is completed."""
    clock = Clock(monkeypatch)
    mineral, ship = 960001, 960002
    server = _LookupRunsOut(
        clock,
        path,
        item_pages={mineral: [[_item_row(1, 34)]], ship: [[_item_row(2, 587), _item_row(3, 34)]]},
        regions={10000002: [_ship_contract_dict(cid) for cid in (mineral, ship)]},
    )
    async with _ingestion_over(server, monkeypatch) as (service, store):
        await service.run_aggregation()
        ship_items = await _stored_items(db_session, ship)
        assert [item["type_name"] for item in ship_items] == ["Rifter", "Tritanium"]

        current_version = contract_enrichment.ENRICHMENT_VERSION
        monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", current_version + 1)
        for cached in ("/v3/universe/types/587/", "/v1/universe/groups/25/"):
            del service.esi_client.redis_client.store[f"esi-object:{cached}"]
        server.late = True
        caplog.clear()
        await service.run_aggregation()

        assert await _stored_items(db_session, ship) == ship_items
        assert await _enrichment_state(db_session, ship) == (True, "COMPLETED", current_version)
        assert await _enrichment_state(db_session, mineral) == (
            False, "COMPLETED", current_version + 1
        )
        assert json.loads(store[INGEST_KEY])["outcome"] == "success"
        assert [message for _, _, message in _loud_records(caplog)] == [
            f"ESI request to {path} failed with status 503. Attempt 1/3.",
            f"{kind} resolution stopped with 1 of 2 ids left.",
            "The items of 1 contracts were not stored, because looking up their types was "
            "stopped; they are tried again next run.",
        ]

        server.late = False
        await service.run_aggregation()
        assert await _enrichment_state(db_session, ship) == (
            True, "COMPLETED", current_version + 1
        )


async def test_a_half_looked_up_contract_is_not_flagged_from_the_half_that_resolved(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """A flag without any stored items would put a contract on the ships page with nothing
    to show for it."""
    server = _LookupRunsOut(
        Clock(monkeypatch),
        "/v3/universe/types/34/",
        item_pages={960001: [[_item_row(1, 587), _item_row(2, 34)]]},
        regions={10000002: [_ship_contract_dict(960001)]},
    )
    server.late = True
    async with _ingestion_over(server, monkeypatch) as (service, _):
        await service.esi_client.get_universe_type(587)
        await service.esi_client.get_universe_group(25)
        await service.run_aggregation()

    assert await _enrichment_state(db_session, 960001) == (False, "PENDING_ITEMS", 0)
    assert await _stored_items(db_session, 960001) == []


# --- the shared error budget -------------------------------------------------
# Item fetching and type lookups are the first to stop when ESI's error budget runs low.
# Discovery must go on regardless, and a run held back must still end when its time is up.


class _BudgetRunsLow(_EsiServer):
    """ESI whose responses to `low_on` report `remain` errors left for the next 60 s."""

    low_on: str | None = None
    remain = 20

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = super().__call__(request)
        if self.low_on and self.low_on in request.url.path:
            response.headers["X-Esi-Error-Limit-Remain"] = str(self.remain)
            response.headers["X-Esi-Error-Limit-Reset"] = "60"
        return response


def _govern(
    service: ContractAggregationService, clock: Clock, after_errors_in: Iterable[Lane] = ()
) -> None:
    """A governor for the service, which has seen one error in each of the given lanes."""
    service.esi_client.governor = EsiGovernor(lambda: clock.now)
    for lane in after_errors_in:
        service.esi_client.governor.observe(lane, "other", 404, {})


async def test_item_loop_stops_when_the_enrichment_budget_is_spent(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The budget never recovers here, so the second contract gives up after three waits.
    The rest are not tried, the first keeps what was fetched, and all are listed."""
    listed = [960001, 960002, 960003]
    server = _BudgetRunsLow(
        item_pages={cid: [[_item_row(cid, 587)]] for cid in listed},
        regions={10000002: [_ship_contract_dict(cid) for cid in listed]},
    )
    clock = Clock(monkeypatch)
    sleep = StandingStill()
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", sleep)
    before = _item_fetches_counted()
    async with _ingestion_over(server, monkeypatch) as (service, store):
        for lookup in (
            service.esi_client.get_universe_type(587),
            service.esi_client.get_universe_group(25),
            service.esi_client.get_universe_category(6),
        ):
            await lookup
        _govern(service, clock, after_errors_in=[Lane.ENRICHMENT])
        server.low_on = "/contracts/public/items/"
        await service.run_aggregation()

    assert [server.item_pages_requested(cid) for cid in listed] == [[1], [], []]
    assert sleep.slept == [60] * 3
    assert [message for _, _, message in _loud_records(caplog)] == [
        "Item fetching stopped with 2 contracts left for the next run: ESI request failed "
        "with status 420: ESI's rate limits hold /v1/contracts/public/items/960002/?page=1 "
        "back for another 60s"
    ]
    assert await _visible_contracts(db_session) == set(listed)
    assert [(await _enrichment_state(db_session, cid))[1] for cid in listed] == [
        "COMPLETED", "PENDING_ITEMS", "PENDING_ITEMS",
    ]
    assert _increases(before, _item_fetches_counted()) == {"complete": 1}
    assert json.loads(store[INGEST_KEY])["outcome"] == "success"


async def test_errors_of_others_do_not_slow_a_healthy_run(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Our outbound address is shared, so others can leave none of the budget all hour."""
    listed = list(range(960001, 960061))
    server = _BudgetRunsLow(
        item_pages={cid: [[_item_row(cid, 587)]] for cid in listed},
        regions={10000002: [_ship_contract_dict(cid) for cid in listed]},
    )
    server.low_on, server.remain = "/", 0
    clock = Clock(monkeypatch)
    sleep = AsyncMock()
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", sleep)
    async with _ingestion_over(server, monkeypatch) as (service, _):
        _govern(service, clock)
        await service.run_aggregation()

    sleep.assert_not_awaited()
    states = [(await _enrichment_state(db_session, cid))[1] for cid in listed]
    assert states == ["COMPLETED"] * 60


async def test_lookups_in_flight_cannot_take_what_discovery_needs():
    """The worst case: every lookup that may run at once is sent on the last figure that
    allows it, and all of them fail. Discovery must still be allowed to send afterwards."""
    governor = EsiGovernor(lambda: 1000.0)
    remaining = ERROR_BUDGET_FLOOR[Lane.ENRICHMENT] + 1
    in_flight = 0
    all_in_flight = asyncio.Event()

    def headers() -> dict[str, str]:
        return {"X-Esi-Error-Limit-Remain": str(remaining), "X-Esi-Error-Limit-Reset": "60"}

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal remaining, in_flight
        in_flight += 1
        if in_flight == esi_lookups.ENRICHMENT_CONCURRENCY:
            all_in_flight.set()
        await all_in_flight.wait()
        remaining -= 1
        return httpx.Response(404, headers=headers())

    for lane in (Lane.DISCOVERY, Lane.ENRICHMENT):
        governor.observe(lane, "other", 404, headers())
    async with httpx.AsyncClient(
        base_url="https://esi.evetech.net", transport=httpx.MockTransport(respond)
    ) as http_client:
        client = ESIClient(MagicMock(), http_client, _EsiCache(), governor=governor)
        async with asyncio.timeout(5):
            await esi_lookups.resolve_esi_objects(
                client.get_universe_type, range(esi_lookups.ENRICHMENT_CONCURRENCY), "Type"
            )

    assert governor.wait_needed(Lane.ENRICHMENT, "universe_static") == 60
    assert governor.wait_needed(Lane.DISCOVERY, "region_contracts") == 0


async def test_a_type_lookup_the_budget_does_not_allow_leaves_the_contract_as_it_was(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Our own refusal to ask is no answer about the type, unlike a failed lookup."""
    server = _BudgetRunsLow(
        item_pages={960001: [[_item_row(1, 587)]]},
        regions={10000002: [_ship_contract_dict(960001)]},
    )
    clock = Clock(monkeypatch)
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", StandingStill())
    async with _ingestion_over(server, monkeypatch) as (service, _):
        await service.run_aggregation()
        stored = await _stored_items(db_session, 960001)
        old_version = contract_enrichment.ENRICHMENT_VERSION
        monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", old_version + 1)
        _forget_static_data(service)
        _govern(service, clock, after_errors_in=[Lane.ENRICHMENT])
        server.low_on = "/contracts/public/items/"
        caplog.clear()
        await service.run_aggregation()

    assert await _stored_items(db_session, 960001) == stored
    assert await _enrichment_state(db_session, 960001) == (True, "COMPLETED", old_version)
    assert [message for _, _, message in _loud_records(caplog)] == [
        "Type resolution stopped with 1 of 1 ids left.",
        "The items of 1 contracts were not stored, because looking up their types was "
        "stopped; they are tried again next run.",
    ]


async def test_a_run_held_back_every_minute_still_ends_on_time(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Others keep ESI's budget low all hour and every second contract fails, so each window
    lets one item fetch succeed and one fail. The run stops asking at the time it always does
    and stores what it has."""
    listed = list(range(960001, 960101))
    failing = listed[1::2]
    item_pages: dict[int, list] = {cid: [[_item_row(cid, 587)]] for cid in listed}
    server = _BudgetRunsLow(
        item_pages=item_pages | {cid: [lambda request: httpx.Response(404)] for cid in failing},
        regions={10000002: [_ship_contract_dict(cid) for cid in listed]},
    )
    clock = Clock(monkeypatch)

    async def sleep(seconds: float) -> None:
        clock.advance(seconds)

    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", sleep)
    server.low_on = "/contracts/public/items/"
    async with _ingestion_over(server, monkeypatch) as (service, store):
        _govern(service, clock)
        started = clock.now
        await service.run_aggregation()

        asked = [cid for cid in listed if server.item_pages_requested(cid) == [1]]
        assert asked == listed[:80]
        assert clock.now - started <= 2700
        *failed, stopped = [message for _, _, message in _loud_records(caplog)]
        assert [message.split(":")[0] for message in failed] == [
            f"Failed to fetch items for contract {cid}" for cid in asked if cid in failing
        ]
        assert stopped.startswith("Item fetching stopped with 20 contracts left for the next run")
        assert await _visible_contracts(db_session) == set(listed)
        states = {cid: (await _enrichment_state(db_session, cid))[1] for cid in listed}
        fetched = [cid for cid in asked if cid not in failing]
        assert states == dict.fromkeys(listed, "PENDING_ITEMS") | dict.fromkeys(fetched, "COMPLETED")
        assert json.loads(store[INGEST_KEY])["outcome"] == "success"

        server.low_on = None
        server.item_pages = item_pages
        clock.advance(HOUR)
        await service.run_aggregation()

    states_after = [(await _enrichment_state(db_session, cid))[1] for cid in listed]
    assert states_after == ["COMPLETED"] * 100


# --- failed lookups ----------------------------------------------------------
# ESI can fail to say what a type or a group is while everything else works. What an
# earlier run learned about the item is still the best answer there is, and the contract's
# items, once stored, do not have to be asked for again to try the lookup again.


class _LookupFails(_EsiServer):
    """ESI that answers the static lookups named in `failing` with an error status."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.failing: dict[str, int] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if status := self.failing.get(request.url.path):
            self.requests.append(request)
            return httpx.Response(status)
        return super().__call__(request)

    def times_requested(self, path: str) -> int:
        return sum(request.url.path == path for request in self.requests)


RIFTER_TYPE = "/v3/universe/types/587/"
FRIGATE_GROUP = "/v1/universe/groups/25/"


def _forget_static_data(service: ContractAggregationService) -> None:
    """Empty the client's cache, as its 24-hour lifetime does."""
    service.esi_client.redis_client.store.clear()


@pytest.mark.parametrize(
    "path, status, attempts",
    [(RIFTER_TYPE, 503, 3), (RIFTER_TYPE, 404, 1), (FRIGATE_GROUP, 503, 3), (FRIGATE_GROUP, 404, 1)],
)
async def test_a_failed_lookup_keeps_what_is_already_stored(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, path, status, attempts
):
    """Both contracts are fetched again after an enrichment fix, and ESI fails to say what
    one item is. That item keeps its stored name, group and category, and its contract is
    left incomplete, so the next run looks again without asking for the items again."""
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", AsyncMock())
    mineral, ship = 960001, 960002
    server = _LookupFails(
        item_pages={mineral: [[_item_row(1, 34)]], ship: [[_item_row(2, 587), _item_row(3, 34)]]},
        regions={10000002: [_ship_contract_dict(cid) for cid in (mineral, ship)]},
    )
    async with _ingestion_over(server, monkeypatch) as (service, _):
        await service.run_aggregation()
        ship_items = await _stored_items(db_session, ship)
        assert [
            (i["type_name"], i["group_id"], i["market_group_id"], i["category_id"], i["category"])
            for i in ship_items
        ] == [("Rifter", 25, 64, 6, "ship"), ("Tritanium", 18, 1857, 4, None)]

        old_version = contract_enrichment.ENRICHMENT_VERSION
        monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", old_version + 1)
        _forget_static_data(service)
        server.failing[path] = status
        server.requests.clear()
        await service.run_aggregation()

        assert server.times_requested(path) == attempts
        assert await _stored_items(db_session, ship) == ship_items
        assert await _enrichment_state(db_session, ship) == (
            True, "ENRICHMENT_INCOMPLETE", old_version
        )
        assert await _enrichment_state(db_session, mineral) == (
            False, "COMPLETED", old_version + 1
        )

        server.failing.clear()
        server.requests.clear()
        await service.run_aggregation()

        assert server.item_pages_requested(ship) == []
        assert await _stored_items(db_session, ship) == ship_items
        assert await _enrichment_state(db_session, ship) == (True, "COMPLETED", old_version + 1)


async def test_a_record_of_another_type_keeps_nothing_of_the_stored_one(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """What is stored describes the type it was looked up for, not whatever has its record id."""
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", AsyncMock())
    server = _LookupFails(
        item_pages={960001: [[_item_row(1, 587)]]},
        regions={10000002: [_ship_contract_dict(960001)]},
    )
    async with _ingestion_over(server, monkeypatch) as (service, _):
        await service.run_aggregation()
        assert [i["type_name"] for i in await _stored_items(db_session, 960001)] == ["Rifter"]

        monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", contract_enrichment.ENRICHMENT_VERSION + 1)
        server.item_pages[960001] = [[_item_row(1, 34)]]
        server.failing["/v3/universe/types/34/"] = 404
        await service.run_aggregation()

    [item] = await _stored_items(db_session, 960001)
    assert item["type_id"] == 34
    looked_up = ("type_name", "group_id", "market_group_id", "category_id", "category")
    assert [item[column] for column in looked_up] == [None] * 5
    assert (await _enrichment_state(db_session, 960001))[1] == "ENRICHMENT_INCOMPLETE"


async def test_a_type_that_never_resolves_does_not_refetch_its_contract(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The contract and its items are stored at once, without the name. Each later run costs
    ESI one lookup of the type, however many contracts hold it, and no item fetch."""
    first, second = 960001, 960002
    server = _LookupFails(
        item_pages={first: [[_item_row(1, 587)]], second: [[_item_row(2, 587)]]},
        regions={10000002: [_ship_contract_dict(cid) for cid in (first, second)]},
    )
    server.failing[RIFTER_TYPE] = 404
    async with _ingestion_over(server, monkeypatch) as (service, _):
        for run in range(1, 4):
            await service.run_aggregation()
            assert server.times_requested(RIFTER_TYPE) == run
            for contract in (first, second):
                assert server.item_pages_requested(contract) == [1]
                assert await _enrichment_state(db_session, contract) == (
                    False, "ENRICHMENT_INCOMPLETE", 0
                )
                items = await _stored_items(db_session, contract)
                assert [(i["type_id"], i["type_name"]) for i in items] == [(587, None)]
        assert await _visible_contracts(db_session) == {first, second}

        # A contract fetched for the first time is written together with the stored ones.
        server.failing.clear()
        server.item_pages[960003] = [[_item_row(3, 34)]]
        server.regions[10000002] = [
            _ship_contract_dict(cid) for cid in (first, second, 960003)
        ]
        await service.run_aggregation()
        assert server.times_requested(RIFTER_TYPE) == 4
        assert (await _enrichment_state(db_session, 960003))[1] == "COMPLETED"

        _forget_static_data(service)
        await service.run_aggregation()
        assert server.times_requested(RIFTER_TYPE) == 4

    for contract in (first, second):
        assert server.item_pages_requested(contract) == [1]
        assert await _enrichment_state(db_session, contract) == (
            True, "COMPLETED", contract_enrichment.ENRICHMENT_VERSION
        )
        assert (await _stored_items(db_session, contract))[0]["type_name"] == "Rifter"


async def test_looking_again_keeps_every_other_item_field(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The second attempt starts from the stored rows, so nothing the item route sent may
    be lost on the way through them."""
    row = {
        "record_id": 1, "type_id": 587, "quantity": 7, "is_included": True,
        "is_singleton": True, "is_blueprint_copy": True, "raw_quantity": -2, "runs": 10,
        "material_efficiency": 9, "time_efficiency": 18, "item_id": 1040000000001,
    }
    server = _LookupFails(
        item_pages={960001: [[row]]}, regions={10000002: [_ship_contract_dict(960001)]}
    )
    server.failing[RIFTER_TYPE] = 404
    async with _ingestion_over(server, monkeypatch) as (service, _):
        await service.run_aggregation()
        server.failing.clear()
        await service.run_aggregation()

    stored = (await _stored_items(db_session, 960001))[0]
    assert {name: stored[name] for name in row} == row
    assert stored["type_name"] == "Rifter"


async def test_a_lookup_that_succeeds_still_replaces_what_is_stored(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Only a lookup that failed falls back on the stored values. A type that left the
    market and stopped being a ship must lose both."""
    server = _LookupFails(
        item_pages={960001: [[_item_row(1, 587)]]},
        regions={10000002: [_ship_contract_dict(960001)]},
    )
    async with _ingestion_over(server, monkeypatch) as (service, _):
        await service.run_aggregation()
        monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", contract_enrichment.ENRICHMENT_VERSION + 1)
        _forget_static_data(service)
        server.TYPES = {587: {"name": "Rifter Wreck", "group_id": 18}}
        await service.run_aggregation()

    item = (await _stored_items(db_session, 960001))[0]
    assert (item["type_name"], item["group_id"], item["market_group_id"]) == ("Rifter Wreck", 18, None)
    assert (item["category_id"], item["category"]) == (4, None)
    assert (await _enrichment_state(db_session, 960001))[0] is False


async def test_the_category_of_a_former_group_is_not_kept(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The stored category describes the stored group. Once the type has moved to another
    group, keeping it would file the item under a category it may not belong to."""
    server = _LookupFails(
        item_pages={960001: [[_item_row(1, 587)]]},
        regions={10000002: [_ship_contract_dict(960001)]},
    )
    async with _ingestion_over(server, monkeypatch) as (service, _):
        await service.run_aggregation()
        monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", contract_enrichment.ENRICHMENT_VERSION + 1)
        _forget_static_data(service)
        server.TYPES = {587: {"name": "Rifter", "group_id": 18, "market_group_id": 64}}
        server.failing["/v1/universe/groups/18/"] = 404
        await service.run_aggregation()

    item = (await _stored_items(db_session, 960001))[0]
    assert (item["type_name"], item["group_id"]) == ("Rifter", 18)
    assert (item["category_id"], item["category"]) == (None, None)
    assert (await _enrichment_state(db_session, 960001))[1] == "ENRICHMENT_INCOMPLETE"


async def test_a_type_answered_without_its_name_keeps_the_stored_one(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Half an answer is used for the half it holds. The group it names is current, so the
    category looked up from that group must not be paired with the stored group."""
    server = _LookupFails(
        item_pages={960001: [[_item_row(1, 587)]]},
        regions={10000002: [_ship_contract_dict(960001)]},
    )
    async with _ingestion_over(server, monkeypatch) as (service, _):
        await service.run_aggregation()
        monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", contract_enrichment.ENRICHMENT_VERSION + 1)
        _forget_static_data(service)
        server.TYPES = {587: {"group_id": 18, "market_group_id": 1857}}
        await service.run_aggregation()

    item = (await _stored_items(db_session, 960001))[0]
    assert (item["type_name"], item["group_id"], item["market_group_id"]) == ("Rifter", 18, 1857)
    assert (item["category_id"], item["category"]) == (4, None)
    assert (await _enrichment_state(db_session, 960001))[1] == "ENRICHMENT_INCOMPLETE"


async def test_a_run_that_misses_a_region_still_knows_its_items_are_stored(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """A region that fails to load says nothing about its contracts, so the next run to see
    them must not fetch items it already holds."""
    other = 10000043
    listed = {10000002: [_ship_contract_dict(960001)], other: [_ship_contract_dict(960002)]}
    server = _LookupFails(
        item_pages={960001: [[_item_row(1, 34)]], 960002: [[_item_row(2, 587)]]},
        regions=dict(listed),
    )
    server.failing[RIFTER_TYPE] = 404
    async with _ingestion_over(server, monkeypatch, regions=[10000002, other]) as (service, _):
        await service.run_aggregation()
        server.regions[other] = lambda request: httpx.Response(403)
        await service.run_aggregation()
        server.regions[other] = listed[other]
        await service.run_aggregation()

    assert server.times_requested(RIFTER_TYPE) == 2
    assert server.item_pages_requested(960002) == [1]


async def test_items_a_failed_run_did_not_store_are_fetched_again(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """What a run fetched counts as stored only once its commit has finished. Here the
    stored rows are an earlier enrichment's, which the current one must not build on."""
    server = _LookupFails(
        item_pages={960001: [[_item_row(1, 587)]]},
        regions={10000002: [_ship_contract_dict(960001)]},
    )
    async with _ingestion_over(server, monkeypatch) as (service, _):
        await service.run_aggregation()
        monkeypatch.setattr(contract_enrichment, "ENRICHMENT_VERSION", contract_enrichment.ENRICHMENT_VERSION + 1)
        _forget_static_data(service)
        server.failing[RIFTER_TYPE] = 404
        with patch.object(
            AsyncSession, "commit", AsyncMock(side_effect=RuntimeError("commit refused"))
        ):
            await service.run_aggregation()
        assert server.item_pages_requested(960001) == [1, 1]

        await service.run_aggregation()
        assert server.item_pages_requested(960001) == [1, 1, 1]
        await service.run_aggregation()
        assert server.item_pages_requested(960001) == [1, 1, 1]


# --- cancellation ------------------------------------------------------------
# A deploy stops the scheduler, which cancels the run wherever it happens to be waiting.
# Everything a run writes is one transaction, so either all of it lands or none does, and
# the record must say which. No deadline of ours cancels anything but an HTTP request.


class _Hold:
    """A point in the run that is reached and then never left."""

    def __init__(self):
        self.reached = asyncio.Event()

    async def __call__(self, *args, **kwargs):
        self.reached.set()
        await asyncio.Event().wait()


async def _cancel_once_held(service: ContractAggregationService, hold: _Hold) -> None:
    run = asyncio.create_task(service.run_aggregation())
    async with asyncio.timeout(10):
        await hold.reached.wait()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run


def _hold_request(monkeypatch, server, service, hold, path_pattern: str) -> None:
    """Never answer the first request whose path matches."""
    transport_get = service.esi_client.http_client.get

    async def get(path, **kwargs):
        if re.match(path_pattern, path):
            await hold()
        return await transport_get(path, **kwargs)

    monkeypatch.setattr(service.esi_client.http_client, "get", get)


def _hold_after_write(monkeypatch, hold, model) -> None:
    """Stop straight after the first write to `model`'s table, before the commit."""
    write = bg_agg.bulk_upsert

    async def bulk_upsert(session, written_model, rows, **kwargs):
        await write(session, written_model, rows, **kwargs)
        if written_model is model:
            await hold()

    monkeypatch.setattr(bg_agg, "bulk_upsert", bulk_upsert)


STAGE_HOLDS = {
    "sweep": lambda *args: _hold_request(*args, r"/v1/contracts/public/\d+/"),
    "persist_contracts": lambda mp, server, service, hold: _hold_after_write(mp, hold, Contract),
    "fetch_items": lambda *args: _hold_request(*args, r"/v1/contracts/public/items/960003/"),
    "enrich": lambda *args: _hold_request(*args, r"/v3/universe/types/587/"),
    "persist_items": lambda mp, server, service, hold: _hold_after_write(mp, hold, ContractItem),
}


def _changed_region() -> dict[int, list[dict]]:
    """960001 at another price, 960002 gone, 960003 listed since the seeding run."""
    return {
        10000002: [
            {**_ship_contract_dict(960001), "price": 5.0},
            _ship_contract_dict(960003),
        ]
    }


def _region_server() -> _EsiServer:
    return _EsiServer(
        item_pages={cid: [[_item_row(cid, 34)]] for cid in (960001, 960002)}
        | {960003: [[_item_row(960003, 587)]]},
        regions={10000002: [_ship_contract_dict(cid) for cid in (960001, 960002)]},
    )


@pytest.mark.parametrize("stage", STAGES)
async def test_cancelling_a_run_at_any_stage_leaves_stored_data_as_it_was(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog, stage
):
    server = _region_server()
    async with _ingestion_over(server, monkeypatch) as (service, store):
        await service.run_aggregation()
        seeded = json.loads(store[INGEST_KEY])
        rows = await _contract_and_item_rows(db_session)
        assert (len(rows[0]), len(rows[1])) == (2, 2)

        server.regions = _changed_region()
        before = _runs_observed()
        hold = _Hold()
        with monkeypatch.context() as patched, caplog.at_level("INFO"):
            STAGE_HOLDS[stage](patched, server, service, hold)
            caplog.clear()
            await _cancel_once_held(service, hold)

        assert await _contract_and_item_rows(db_session) == rows
        assert bg_agg.AGGREGATION_LOCK_KEY not in store
        record = json.loads(store[INGEST_KEY])
        assert (record["outcome"], record["last_success_at"]) == (
            "failure", seeded["last_success_at"],
        )
        assert _increases(before, _runs_observed()) == {"failure": 1}
        assert [line.split(" duration")[0] for line in _info_lines(caplog, "Aggregation run f")] == [
            "Aggregation run finished: outcome=failure"
        ]
        assert [message for _, _, message in _loud_records(caplog)] == [
            "Aggregation run cancelled; commit of its database changes: not started."
        ]

        # Nothing the cancelled run held blocks the next one.
        await service.run_aggregation()
        assert await _visible_contracts(db_session) == {960001, 960003}


@asynccontextmanager
async def _slow_commits_on_contracts():
    """Make PostgreSQL itself spend a long time inside COMMIT."""
    statements = [
        """CREATE OR REPLACE FUNCTION hold_commit() RETURNS trigger LANGUAGE plpgsql AS
           $$ BEGIN PERFORM pg_sleep(5); RETURN NULL; END $$""",
        """CREATE CONSTRAINT TRIGGER hold_commit AFTER INSERT OR UPDATE ON contracts
           DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION hold_commit()""",
    ]
    async with bg_agg.AsyncSessionLocal() as session:
        for statement in statements:
            await session.execute(text(statement))
        await session.commit()
    try:
        yield
    finally:
        async with bg_agg.AsyncSessionLocal() as session:
            await session.execute(text("DROP FUNCTION hold_commit() CASCADE"))
            await session.commit()


async def _until_committing() -> None:
    """Wait for another connection to be inside COMMIT."""
    committing = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
        "AND state = 'active' AND query ILIKE 'commit%'"
    )
    async with asyncio.timeout(10), bg_agg.AsyncSessionLocal() as session:
        while not await session.scalar(committing):
            await session.rollback()  # a transaction keeps seeing its first answer
            await asyncio.sleep(0.01)


async def _committed_rows() -> tuple[list, list]:
    """Read in a session of its own, so that no open transaction blocks the trigger."""
    async with bg_agg.AsyncSessionLocal() as session:
        return await _contract_and_item_rows(session)


async def test_cancelling_a_run_inside_its_commit_leaves_stored_data_as_it_was(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The server is already executing COMMIT. The driver cancels that too, and the
    transaction ends whole: this one rolled back."""
    server = _region_server()
    async with _ingestion_over(server, monkeypatch) as (service, store):
        await service.run_aggregation()
        rows = await _committed_rows()

        server.regions = _changed_region()
        async with _slow_commits_on_contracts():
            run = asyncio.create_task(service.run_aggregation())
            await _until_committing()
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                async with asyncio.timeout(10):
                    await run

        assert await _committed_rows() == rows
        assert bg_agg.AGGREGATION_LOCK_KEY not in store
        assert json.loads(store[INGEST_KEY])["outcome"] == "failure"
        assert [message for _, _, message in _loud_records(caplog)] == [
            "Aggregation run cancelled; commit of its database changes: interrupted."
        ]

        await service.run_aggregation()
        assert await _visible_contracts(db_session) == {960001, 960003}


async def test_a_cancelled_run_that_stored_none_of_its_contracts_is_a_failure(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Its commit finished, but every contract had been rejected, so it stored nothing."""
    server = _EsiServer(
        regions={10000002: [{**_ship_contract_dict(960001), "date_expired": "unreadable"}]}
    )
    async with _ingestion_over(server, monkeypatch) as (service, store):
        hold = _Hold()
        with monkeypatch.context() as patched:
            patched.setattr(ESIClient, "__aexit__", lambda self, *exc: hold())
            await _cancel_once_held(service, hold)

    record = json.loads(store[INGEST_KEY])
    assert (record["outcome"], record["last_success_at"]) == ("failure", None)


async def test_a_run_cancelled_after_its_commit_is_recorded_as_the_success_it_was(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The contracts are on the site, freshly stamped. A failure record would have /ready
    report them as stale."""
    server = _region_server()
    async with _ingestion_over(server, monkeypatch) as (service, store):
        hold = _Hold()
        before = _runs_observed()
        with monkeypatch.context() as patched:
            patched.setattr(ESIClient, "__aexit__", lambda self, *exc: hold())
            await _cancel_once_held(service, hold)

        assert await _visible_contracts(db_session) == {960001, 960002}
        assert bg_agg.AGGREGATION_LOCK_KEY not in store
        record = json.loads(store[INGEST_KEY])
        assert (record["outcome"], record["last_success_at"]) == ("success", record["finished_at"])
        assert _increases(before, _runs_observed()) == {"success": 1}
        assert [message for _, _, message in _loud_records(caplog)] == [
            "Aggregation run cancelled; commit of its database changes: done."
        ]


async def test_a_run_cancelled_while_recording_its_outcome_reports_it_once(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The run is over and counted by then. Handling the cancellation must not count it a
    second time, as a failure."""
    server = _region_server()
    async with _ingestion_over(server, monkeypatch) as (service, store):
        hold = _Hold()
        before = _runs_observed()
        with monkeypatch.context() as patched:
            patched.setattr(_FakeLockRedis, "get", hold)
            await _cancel_once_held(service, hold)

    assert _increases(before, _runs_observed()) == {"success": 1}
    assert bg_agg.AGGREGATION_LOCK_KEY not in store
    assert INGEST_KEY not in store


async def test_a_cancelled_run_leaves_a_lock_it_no_longer_holds(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Its lock expired and another runner took it. Cleaning up must not free theirs."""
    server = _region_server()
    async with _ingestion_over(server, monkeypatch) as (service, store):
        hold = _Hold()
        _hold_request(monkeypatch, server, service, hold, r"/v1/contracts/public/\d+/")
        run = asyncio.create_task(service.run_aggregation())
        await hold.reached.wait()
        store[bg_agg.AGGREGATION_LOCK_KEY] = "another-runner"
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

    assert store[bg_agg.AGGREGATION_LOCK_KEY] == "another-runner"


@pytest.mark.parametrize("holder", [None, "another-runner"])
async def test_a_run_cancelled_while_taking_the_lock_does_not_leave_it_taken(holder):
    """Valkey can grant the lock just as the run is cancelled, before the reply is read.
    Left behind, it would stop ingestion until it expired, for over an hour."""
    store = {bg_agg.AGGREGATION_LOCK_KEY: holder} if holder else {}
    hold = _Hold()

    class _ReplyNeverRead(_FakeLockRedis):
        async def set(self, *args, **kwargs):
            await super().set(*args, **kwargs)
            await hold()

    redis = _ReplyNeverRead(store)
    with patch.object(job_lock.aioredis, "from_url", return_value=redis):
        await _cancel_once_held(_freshness_service([10000002]), hold)

    assert store.get(bg_agg.AGGREGATION_LOCK_KEY) == holder
    assert redis.ops[-1] == "aclose"
