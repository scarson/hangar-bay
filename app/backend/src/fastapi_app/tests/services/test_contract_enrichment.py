# ABOUTME: Tests of the item enrichment job: its queue, retry times, batches and failures.
# ABOUTME: Also covers what it and contract discovery owe each other while both run.
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from fastapi_app.models import Notification, User, WatchlistItem
from fastapi_app.models.contracts import Contract, ContractItem
from fastapi_app.services import (
    background_aggregation,
    contract_enrichment,
    watchlist_matcher,
)
from fastapi_app.services.background_aggregation import INGEST_LAST_RUN_KEY
from fastapi_app.core.esi_governor import Lane
from fastapi_app.services.contract_enrichment import ENRICHMENT_BATCH_SIZE
from fastapi_app.services.enrichment_version import ENRICHMENT_VERSION
from fastapi_app.services.watchlist_matcher import WatchlistMatcherService
from fastapi_app.tests.clock_double import Clock
from fastapi_app.tests.ingestion_double import (
    EsiServer,
    Hold,
    LookupFails,
    enrichment_state,
    govern,
    ingestion_over,
    item_row,
    loud_records,
    make_retries_due,
    ship_contract_dict,
    stored_items,
    visible_contracts,
    whole_runs_over,
)

pytestmark = pytest.mark.asyncio

REGION = 10000002
RIFTER, TRITANIUM = 587, 34


def _contract(contract_id: int, **columns) -> Contract:
    """A live contract as discovery leaves it, never enriched unless told otherwise."""
    now = datetime.now(timezone.utc)
    return Contract(
        **{
            "contract_id": contract_id,
            "issuer_id": 1,
            "issuer_corporation_id": 1,
            "start_location_id": 60003760,
            "start_location_region_id": REGION,
            "type": "item_exchange",
            "status": "unknown",
            "for_corporation": False,
            "price": 1_000_000,
            "collateral": 0,
            "date_issued": now - timedelta(days=1),
            "date_expired": now + timedelta(days=7),
        }
        | columns
    )


async def _store(*contracts: Contract) -> None:
    """Commit contracts, all of them listed by the same sweep."""
    seen_at = datetime.now(timezone.utc)
    async with contract_enrichment.AsyncSessionLocal.begin() as session:
        for contract in contracts:
            contract.last_seen_at = seen_at
        session.add_all(contracts)


async def _all_retries_due() -> None:
    async with contract_enrichment.AsyncSessionLocal.begin() as session:
        await make_retries_due(session)


async def _retry_state(db_session: AsyncSession, contract_id: int) -> tuple:
    """(attempts, when the next is due) as stored."""
    row = await db_session.execute(
        select(Contract.item_fetch_attempts, Contract.next_item_fetch_at).where(
            Contract.contract_id == contract_id
        )
    )
    return tuple(row.one())


async def _ids_with_status(db_session: AsyncSession, status: str) -> set[int]:
    rows = await db_session.execute(
        select(Contract.contract_id).where(Contract.item_processing_status == status)
    )
    return set(rows.scalars())


def _status_page(status: int):
    """An item page that ESI answers with an error status."""
    return lambda request: httpx.Response(status, json={"error": "no"})


def _no_answer(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no route to ESI", request=request)


def _dropped(request: httpx.Request) -> httpx.Response:
    raise httpx.RemoteProtocolError("server disconnected", request=request)


def _requests_for_items(server: EsiServer) -> list[int]:
    """The contracts whose items were asked for, in order, repeats included."""
    return [
        int(request.url.path.rstrip("/").rsplit("/", 1)[1])
        for request in server.requests
        if "/contracts/public/items/" in request.url.path
    ]


@pytest.fixture
def no_waiting(monkeypatch: pytest.MonkeyPatch):
    """Let the client's pauses between attempts pass at once."""
    monkeypatch.setattr("fastapi_app.core.esi_client_class.asyncio.sleep", AsyncMock())


# --- discovery does not wait for enrichment ------------------------------------------


async def test_discovery_commits_before_any_item_fetch(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Contracts reach the site while ESI is still sitting on their items."""
    server = EsiServer(regions={REGION: [ship_contract_dict(1), ship_contract_dict(2)]})
    arrived, answer = asyncio.Event(), asyncio.Event()

    async def items_withheld(request: httpx.Request) -> httpx.Response:
        if "/items/" in request.url.path:
            arrived.set()
            await answer.wait()
            return httpx.Response(
                200, json=[item_row(1, RIFTER)], headers={"X-Pages": "1"}
            )
        return server(request)

    async with whole_runs_over(items_withheld, monkeypatch) as (jobs, _):
        assert await jobs.discovery.run_discovery() is True
        enrichment = asyncio.create_task(jobs.enrichment.run_enrichment())
        async with asyncio.timeout(5):
            await arrived.wait()
        assert await visible_contracts(db_session) == {1, 2}

        assert not jobs.write_lock.locked()

        enrichment.cancel()
        with pytest.raises(asyncio.CancelledError):
            await enrichment


async def test_discovery_makes_every_restamp_visible_at_once(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The first row stamped moves its region's watermark, which hides every row that does
    not carry the same stamp. A reader must therefore never see some of them stamped."""
    monkeypatch.setattr(background_aggregation, "CONTRACT_UPSERT_BATCH_SIZE", 2)
    ids = set(range(1, 8))
    server = EsiServer(regions={REGION: [ship_contract_dict(cid) for cid in ids]})
    seen_during_the_write = []
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await jobs.discovery.run_discovery()
        upsert = background_aggregation.bulk_upsert

        async def upsert_then_look(session, model, rows, **kwargs):
            await upsert(session, model, rows, **kwargs)
            seen_during_the_write.append(await visible_contracts(db_session))

        monkeypatch.setattr(background_aggregation, "bulk_upsert", upsert_then_look)
        await jobs.discovery.run_discovery()

    assert seen_during_the_write == [ids] * 4
    assert await visible_contracts(db_session) == ids


async def test_an_older_sweep_that_commits_last_hides_nothing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """While a deploy replaces one process by another, both can sweep. The one that read the
    list first may wait for its turn to write, and then commit after the other."""
    older = EsiServer(regions={REGION: [ship_contract_dict(cid) for cid in (1, 2, 3)]})
    newer = EsiServer(regions={REGION: [ship_contract_dict(cid) for cid in (2, 3, 4)]})
    async with whole_runs_over(older, monkeypatch) as (jobs, store):
        async with ingestion_over(newer) as other_process:
            async with jobs.write_lock:
                look_up = jobs.discovery._look_up_contract_rows
                read = asyncio.Event()

                async def look_up_and_tell(contracts):
                    rows = await look_up(contracts)
                    read.set()
                    return rows

                monkeypatch.setattr(
                    jobs.discovery, "_look_up_contract_rows", look_up_and_tell
                )
                waiting = asyncio.create_task(jobs.discovery.run_discovery())
                async with asyncio.timeout(5):
                    await read.wait()
                store.clear()  # the job lock of a process that was killed has expired
                assert await other_process.discovery.run_discovery() is True
                assert await visible_contracts(db_session) == {2, 3, 4}
            async with asyncio.timeout(5):
                assert await waiting is True
        assert await visible_contracts(db_session) == {2, 3, 4}

        # A contract that a later sweep does not list is still taken off the site.
        older.regions[REGION] = [ship_contract_dict(3)]
        await jobs.discovery.run_discovery()
        assert await visible_contracts(db_session) == {3}


async def test_a_sweep_that_finds_nothing_reports_no_commit(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """There is nothing new to enrich, although the run is a success."""
    async with whole_runs_over(EsiServer(regions={REGION: []}), monkeypatch) as (
        jobs,
        store,
    ):
        assert await jobs.discovery.run_discovery() is False
    assert json.loads(store[INGEST_LAST_RUN_KEY])["outcome"] == "success"


async def test_enrichment_failure_leaves_discovery_fresh(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    server = EsiServer(
        regions={REGION: [ship_contract_dict(1)]}, item_pages={1: [_status_page(404)]}
    )
    async with whole_runs_over(server, monkeypatch) as (jobs, store):
        await jobs.discovery.run_discovery()
        record = store[INGEST_LAST_RUN_KEY]
        await jobs.enrichment.run_enrichment()
        with patch.object(
            jobs.enrichment,
            "_next_batch",
            AsyncMock(side_effect=RuntimeError("no database")),
        ):
            await jobs.enrichment.run_enrichment()  # must not raise

    assert json.loads(record)["outcome"] == "success"
    assert store == {INGEST_LAST_RUN_KEY: record}
    assert "An unexpected error ended contract enrichment: no database" in caplog.text


async def test_contract_writes_never_overlap(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The two jobs update the same rows in different orders, so one waits for the other to
    commit. PostgreSQL would otherwise end one of them as a deadlock."""
    server = EsiServer(
        regions={REGION: [ship_contract_dict(1)]},
        item_pages={1: [[item_row(1, RIFTER)]]},
    )
    hold = Hold()
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await jobs.discovery.run_discovery()
        upsert = contract_enrichment.bulk_upsert

        async def slow_upsert(session, model, rows, **kwargs):
            await upsert(session, model, rows, **kwargs)
            if model is ContractItem:
                await hold()

        monkeypatch.setattr(contract_enrichment, "bulk_upsert", slow_upsert)
        persist = AsyncMock(wraps=jobs.discovery._persist_contracts)
        monkeypatch.setattr(jobs.discovery, "_persist_contracts", persist)
        rows = await jobs.discovery._look_up_contract_rows([ship_contract_dict(1)])
        monkeypatch.setattr(
            jobs.discovery, "_look_up_contract_rows", AsyncMock(return_value=rows)
        )
        # Discovery closes the client that both jobs have here. Enrichment needs it no more.
        async with asyncio.timeout(10):
            enrichment = asyncio.create_task(jobs.enrichment.run_enrichment())
            await hold.reached.wait()
            discovery = asyncio.create_task(jobs.discovery.run_discovery())
            await asyncio.sleep(0.2)
            wrote_meanwhile = persist.await_count
            hold.released.set()
            await enrichment
            assert await discovery is True
        assert (wrote_meanwhile, persist.await_count) == (0, 1)

    assert (await enrichment_state(db_session, 1))[1] == "COMPLETED"


async def test_contract_writes_are_committed_before_the_next_writer_starts(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The rows stay locked until the commit. A writer let in before it can still deadlock."""
    server = EsiServer(
        regions={REGION: [ship_contract_dict(1)]},
        item_pages={1: [[item_row(1, RIFTER)]]},
    )
    writers, held_at_commit = set(), []
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        engine = contract_enrichment.AsyncSessionLocal.kw["bind"].sync_engine

        @event.listens_for(engine, "before_cursor_execute")
        def note_writers(connection, cursor, statement, *args):
            if statement.startswith(
                ("INSERT INTO contracts", "UPDATE contracts SET is_")
            ):
                writers.add(statement.split()[0])

        @event.listens_for(engine, "commit")
        def note_lock(connection):
            if writers:
                held_at_commit.append((sorted(writers), jobs.write_lock.locked()))
                writers.clear()

        await jobs.run()

    assert held_at_commit == [(["INSERT"], True), (["UPDATE"], True)]


async def test_no_esi_call_happens_while_the_write_lock_is_held(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """A wait for ESI can last minutes. Neither the other job nor a database connection may
    be kept waiting through it."""
    asked = []
    server = EsiServer(
        regions={REGION: [ship_contract_dict(1)]},
        item_pages={1: [[item_row(1, RIFTER), item_row(2, TRITANIUM)]]},
    )

    def noting_what_is_held(request: httpx.Request) -> httpx.Response:
        pool = contract_enrichment.AsyncSessionLocal.kw["bind"].pool
        asked.append((request.url.path, jobs.write_lock.locked(), pool.checkedout()))
        return server(request)

    async with whole_runs_over(noting_what_is_held, monkeypatch) as (jobs, _):
        await jobs.run()

    paths = {path for path, _, _ in asked}
    assert "/v2/universe/stations/60003760/" in paths
    assert "/v1/universe/categories/6/" in paths
    assert "/v1/universe/groups/25/" in paths
    assert [held for held in asked if held[1:] != (False, 0)] == []


# --- the queue -----------------------------------------------------------------------


async def test_queue_order_puts_new_before_stale_and_large_before_small(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    now = datetime.now(timezone.utc)
    due, not_due = now - timedelta(seconds=1), now + timedelta(minutes=5)
    old = {
        "item_processing_status": "COMPLETED",
        "enrichment_version": ENRICHMENT_VERSION - 1,
    }
    current = {
        "item_processing_status": "COMPLETED",
        "enrichment_version": ENRICHMENT_VERSION,
    }
    retried = {"item_fetch_attempts": 1, "next_item_fetch_at": due}
    async with whole_runs_over(EsiServer(), monkeypatch) as (jobs, _):
        await _store(
            # The ids run against the order wanted, but for the last pair's tiebreak.
            _contract(90, volume=50_000),
            _contract(80, volume=2),
            _contract(81, volume=2),
            _contract(70, volume=None),
            _contract(60, volume=99_000, **retried),
            _contract(50, volume=None, **retried),
            _contract(40, volume=99_999, **old),
            _contract(30, volume=1, **old),
            _contract(20, volume=99_999, **old, **retried),
            # A type that never resolved, in a contract completed by an earlier version.
            _contract(
                10,
                volume=99_999,
                item_processing_status="ENRICHMENT_INCOMPLETE",
                enrichment_version=ENRICHMENT_VERSION,
                **retried,
            ),
            # Not in the queue.
            _contract(1, **current),
            _contract(2, item_fetch_attempts=1, next_item_fetch_at=not_due),
            _contract(3, type="courier"),
            _contract(4, date_expired=now - timedelta(hours=1)),
        )
        async with contract_enrichment.AsyncSessionLocal() as session:
            queue = await jobs.enrichment._next_batch(session, now)
            first_three = await jobs.enrichment._next_batch(session, now, limit=3)

    assert queue == [90, 80, 81, 70, 60, 50, 40, 30, 10, 20]
    assert first_three == [90, 80, 81]


async def test_a_delisted_contract_is_not_in_the_queue(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    server = EsiServer(regions={REGION: [ship_contract_dict(1), ship_contract_dict(2)]})
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await jobs.discovery.run_discovery()
        server.regions[REGION] = [ship_contract_dict(2)]
        await jobs.discovery.run_discovery()
        async with contract_enrichment.AsyncSessionLocal() as session:
            queue = await jobs.enrichment._next_batch(
                session, datetime.now(timezone.utc)
            )
    assert queue == [2]


async def test_queue_crosses_a_batch_boundary(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    ids = range(1, ENRICHMENT_BATCH_SIZE + 2)
    server = EsiServer(item_pages={cid: [[item_row(cid, RIFTER)]] for cid in ids})
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(*[_contract(cid) for cid in ids])
        await jobs.enrichment.run_enrichment()

    assert await _ids_with_status(db_session, "COMPLETED") == set(ids)
    assert sorted(_requests_for_items(server)) == list(ids)
    # Every type is looked up once for the run, not once for each batch.
    assert [r.url.path for r in server.requests].count("/v3/universe/types/587/") == 1


async def test_contracts_discovered_during_a_run_are_enriched_by_it(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The scheduler skips the wake-up while a run is in progress, so the run has to look."""
    server = EsiServer(item_pages={2: [[item_row(2, RIFTER)]]})
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(_contract(1))

        # The first contract's items arrive just as another contract is discovered.
        get_contract_items = jobs.esi_client.get_contract_items

        async def discover_meanwhile(contract_id):
            if contract_id == 1:
                async with contract_enrichment.AsyncSessionLocal.begin() as session:
                    session.add(_contract(2, start_location_region_id=REGION + 1))
                return [item_row(1, RIFTER)]
            return await get_contract_items(contract_id)

        monkeypatch.setattr(jobs.esi_client, "get_contract_items", discover_meanwhile)
        await jobs.enrichment.run_enrichment()

    assert await _ids_with_status(db_session, "COMPLETED") == {1, 2}


# --- retry times ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "page, attempts",
    [(_status_page(404), 1), ([], 1), (_status_page(500), 3), (_no_answer, 3)],
    ids=["gone", "empty", "server-error", "no-answer"],
)
async def test_attempted_contracts_are_never_picked_twice_in_one_run(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    no_waiting,
    page,
    attempts,
):
    """Three batches of contracts that all fail. A contract left due after its attempt would
    be the first one of the next batch, for as long as the time lasts."""
    monkeypatch.setattr(contract_enrichment, "ENRICHMENT_BATCH_SIZE", 2)
    monkeypatch.setattr(
        contract_enrichment.ContractEnrichmentService._next_batch, "__defaults__", (2,)
    )
    ids = [1, 2, 3, 4, 5]
    server = EsiServer(item_pages={cid: [page] for cid in ids})
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(*[_contract(cid) for cid in ids])
        async with asyncio.timeout(10):
            await jobs.enrichment.run_enrichment()

        assert list(dict.fromkeys(_requests_for_items(server))) == ids
        assert len(_requests_for_items(server)) == attempts * len(ids)
        for cid in ids:
            assert (await _retry_state(db_session, cid))[0] == 1

        # Nor by the next run, which comes before they are due.
        await jobs.enrichment.run_enrichment()
        assert len(_requests_for_items(server)) == attempts * len(ids)


async def test_a_retry_that_falls_due_during_a_run_waits_for_the_next(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, no_waiting
):
    """A long run can outlast a short retry time. Taking the contract up again would let a
    few that fail keep one run busy until its time is gone."""
    monkeypatch.setattr(contract_enrichment, "TRANSIENT_RETRY_SECONDS", 0)
    monkeypatch.setattr(
        contract_enrichment.ContractEnrichmentService._next_batch, "__defaults__", (1,)
    )
    server = EsiServer(item_pages={cid: [_status_page(500)] for cid in (1, 2)})
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        jobs.esi_client.governor = None
        await _store(_contract(1), _contract(2))
        async with asyncio.timeout(10):
            await jobs.enrichment.run_enrichment()
        assert _requests_for_items(server) == [1] * 3 + [2] * 3

        await jobs.enrichment.run_enrichment()
        assert _requests_for_items(server) == ([1] * 3 + [2] * 3) * 2


RETRY_CASES = {
    "network error": (_no_answer, 300),
    "connection dropped": (_dropped, 300),
    "server error": (_status_page(500), 300),
    "error limited": (_status_page(420), 300),
    "rate limited": (_status_page(429), 300),
    "gone": (_status_page(404), 3600),
    "forbidden": (_status_page(403), 3600),
    "empty": ([], 3600),
    "bad request": (_status_page(400), 3600),
    "invalid page": (
        lambda r: httpx.Response(200, json={}, headers={"X-Pages": "1"}),
        3600,
    ),
    "unusable item": ([{**item_row(1, RIFTER), "type_id": None}], 3600),
    "item with a list for a type": (
        [{**item_row(1, RIFTER), "type_id": [RIFTER]}],
        3600,
    ),
    "missing key": ([{"record_id": 1}], 3600),
    "refused by the database": ([{**item_row(1, RIFTER), "quantity": None}], 3600),
    "unknown type": ([item_row(1, 404404)], 3600),
}


@pytest.mark.parametrize("page, first_delay", RETRY_CASES.values(), ids=RETRY_CASES)
async def test_retry_backoff_schedule(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    no_waiting,
    page,
    first_delay,
):
    """Each failure doubles the wait, up to a day. The columns alone decide it, so attempts
    are set rather than gone through."""
    server = LookupFails(item_pages={1: [page]})
    server.failing["/v3/universe/types/404404/"] = 404
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        jobs.esi_client.governor = None
        await _store(_contract(1))
        # 5000 stands for a contract that has failed for years, where 2^n overflows.
        for attempts_before, doublings in (
            (0, 1),
            (1, 2),
            (2, 4),
            (19, 2**19),
            (5000, 2**20),
        ):
            async with contract_enrichment.AsyncSessionLocal.begin() as session:
                await session.execute(
                    text(
                        "UPDATE contracts SET item_fetch_attempts = :attempts, "
                        "next_item_fetch_at = now() - interval '1 second'"
                    ),
                    {"attempts": attempts_before},
                )
            before = datetime.now(timezone.utc)
            await jobs.enrichment.run_enrichment()
            after = datetime.now(timezone.utc)

            attempts, due_at = await _retry_state(db_session, 1)
            delay = timedelta(seconds=min(first_delay * doublings, 86_400))
            assert attempts == attempts_before + 1
            assert before + delay <= due_at <= after + delay


async def test_success_clears_the_retry_state(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    server = EsiServer(item_pages={1: [_status_page(404)]})
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(_contract(1))
        for _ in range(3):
            await jobs.enrichment.run_enrichment()
            await _all_retries_due()
        assert (await _retry_state(db_session, 1))[0] == 3

        server.item_pages[1] = [[item_row(1, RIFTER)]]
        await jobs.enrichment.run_enrichment()

    assert await _retry_state(db_session, 1) == (0, None)
    assert await enrichment_state(db_session, 1) == (
        True,
        "COMPLETED",
        ENRICHMENT_VERSION,
    )


async def test_contracts_that_always_fail_do_not_use_up_every_run(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """300 contracts fail whenever they are asked for, each taking a second, and sort before
    the healthy ones. A run has 180 seconds for items. Once every failing contract has been
    tried, the time goes to the others, and later runs are not spent on it again."""
    failing, healthy = range(1, 301), range(1001, 1021)
    clock = Clock(monkeypatch)

    def refused_after_a_second(request: httpx.Request) -> httpx.Response:
        clock.advance(1)
        return httpx.Response(404)

    server = EsiServer(
        item_pages={cid: [refused_after_a_second] for cid in failing}
        | {cid: [[item_row(cid, RIFTER)]] for cid in healthy}
    )
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(
            *[_contract(cid, volume=1000) for cid in failing],
            *[_contract(cid, volume=1) for cid in healthy],
        )
        await jobs.enrichment.run_enrichment()
        assert await _ids_with_status(db_session, "COMPLETED") == set()
        await jobs.enrichment.run_enrichment()
        assert await _ids_with_status(db_session, "COMPLETED") == set(healthy)
        assert len(_requests_for_items(server)) == len(failing) + len(healthy)

        # When the failing ones are due again, a contract never tried still comes first.
        await _all_retries_due()
        server.item_pages[2001] = [[item_row(2001, RIFTER)]]
        async with contract_enrichment.AsyncSessionLocal.begin() as session:
            session.add(_contract(2001, volume=1, start_location_region_id=REGION + 1))
        server.requests.clear()
        await jobs.enrichment.run_enrichment()
        assert _requests_for_items(server)[0] == 2001


async def test_types_that_always_fail_do_not_use_up_every_run(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """60 types ESI refuses to describe, in 120 contracts. Each is asked for once in a run,
    however many contracts and batches hold it, and not again until its contracts are due.
    """
    monkeypatch.setattr(
        contract_enrichment.ContractEnrichmentService._next_batch, "__defaults__", (50,)
    )
    bad_types = range(700_001, 700_061)
    holders = {cid: bad_types[cid % 60] for cid in range(1, 121)}
    healthy = range(1001, 1011)
    server = LookupFails(
        item_pages={cid: [[item_row(cid, type_id)]] for cid, type_id in holders.items()}
        | {cid: [[item_row(cid, RIFTER)]] for cid in healthy}
    )
    server.failing = {f"/v3/universe/types/{type_id}/": 404 for type_id in bad_types}
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(
            *[_contract(cid, volume=1000) for cid in holders],
            *[_contract(cid, volume=1) for cid in healthy],
        )
        for _ in range(3):
            await jobs.enrichment.run_enrichment()

    assert await _ids_with_status(db_session, "COMPLETED") == set(healthy)
    assert await _ids_with_status(db_session, "ENRICHMENT_INCOMPLETE") == set(holders)
    assert {server.times_requested(path) for path in server.failing} == {1}


# --- ESI being too slow --------------------------------------------------------------
# A run has 180 seconds for item fetches, and each attempt has 60.


def _passing_time(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the client's pauses take their time on the clock instead of the test's."""
    monkeypatch.setattr(
        "fastapi_app.core.esi_client_class.asyncio.sleep",
        AsyncMock(side_effect=clock.advance),
    )


class SlowEsi(EsiServer):
    """ESI that takes `seconds` over each answer to the paths in `slow`.

    An answer that takes longer than its attempt may never arrives.
    """

    def __init__(self, clock: Clock, slow: dict[str, float], **kwargs):
        super().__init__(**kwargs)
        self.clock = clock
        self.slow = slow
        self.jobs = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = super().__call__(request)
        needed = self.slow.get(request.url.path, 0)
        allowed = min(60, self.jobs.esi_client.deadline.remaining())
        self.clock.advance(min(needed, allowed))
        if needed > allowed:
            raise TimeoutError
        return response


def _items_path(contract_id: int) -> str:
    return f"/v1/contracts/public/items/{contract_id}/"


@pytest.mark.parametrize(
    "pages, seconds",
    [
        ([[item_row(1, RIFTER)]], 3600),
        ([_status_page(503)], 59.9),
        ([[item_row(number, RIFTER)] for number in range(4)], 50),
    ],
    ids=["never-finishes", "slow-error", "many-slow-pages"],
)
@pytest.mark.parametrize("ahead", [0, 1, 3], ids=["first", "second", "second-batch"])
async def test_a_contract_esi_is_too_slow_with_does_not_use_up_every_run(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    ahead,
    pages,
    seconds,
):
    """Its fetch outlasts the run's time, wherever in the run it comes. Left as it was, it
    would be next in the queue again, and the contracts behind it would never be reached.
    """
    monkeypatch.setattr(
        contract_enrichment.ContractEnrichmentService._next_batch, "__defaults__", (2,)
    )
    clock = Clock(monkeypatch)
    _passing_time(clock, monkeypatch)
    before, behind = range(11, 11 + ahead), (21, 22, 23)
    server = SlowEsi(
        clock,
        {_items_path(1): seconds},
        item_pages={1: pages}
        | {cid: [[item_row(cid * 100, RIFTER)]] for cid in (*before, *behind)},
    )
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        server.jobs = jobs
        await _store(
            *[_contract(cid, volume=3) for cid in before],
            _contract(1, volume=2),
            *[_contract(cid, volume=1) for cid in behind],
        )
        started_at = datetime.now(timezone.utc)
        await jobs.enrichment.run_enrichment()

        attempts, due_at = await _retry_state(db_session, 1)
        assert attempts == 1
        assert timedelta(seconds=300) <= due_at - started_at < timedelta(seconds=330)
        assert await enrichment_state(db_session, 1) == (False, "PENDING_ITEMS", 0)
        assert set(before) <= await _ids_with_status(db_session, "COMPLETED")

        server.requests.clear()
        await jobs.enrichment.run_enrichment()
        assert 1 not in _requests_for_items(server)

    assert await _ids_with_status(db_session, "COMPLETED") == {*before, *behind}


async def test_a_type_esi_is_too_slow_with_does_not_use_up_every_run(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Fetching items took all the time it may, so the type lookups have only what is kept
    for them. A type that uses that up must cost its contracts their turn, or the same batch
    would be fetched again by every run."""
    clock = Clock(monkeypatch)
    _passing_time(clock, monkeypatch)
    server = SlowEsi(
        clock,
        {
            **{_items_path(cid): 59 for cid in (1, 2, 3)},
            _items_path(4): 30,
            "/v3/universe/types/34/": 3600,
        },
        item_pages={cid: [[item_row(cid, TRITANIUM)]] for cid in (1, 2, 3)}
        | {cid: [[item_row(cid, RIFTER)]] for cid in (4, 5)},
    )
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        server.jobs = jobs
        await _store(*[_contract(cid) for cid in range(1, 6)])
        await jobs.enrichment.run_enrichment()
        assert _requests_for_items(server) == [1, 2, 3, 4]
        for cid in (1, 2, 3):
            assert (await _retry_state(db_session, cid))[0] == 1
        # Cut off after three seconds, which says nothing about the contract.
        assert await _retry_state(db_session, 4) == (0, None)

        await jobs.enrichment.run_enrichment()

    assert await _ids_with_status(db_session, "COMPLETED") == {4, 5}


async def test_waiting_for_esis_rate_limits_is_not_held_against_a_contract(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Others who share our address can spend ESI's error budget minute after minute. The
    contract whose turn it was stays first in the queue. One or two such runs are no cause
    for alarm; enrichment getting nowhere run after run is."""
    clock = Clock(monkeypatch)
    server = EsiServer(item_pages={cid: [[item_row(cid, RIFTER)]] for cid in (1, 2)})

    def spend_the_budget() -> None:
        jobs.esi_client.governor.observe(
            Lane.ENRICHMENT,
            "contract_items",
            404,
            {"X-Esi-Error-Limit-Remain": "0", "X-Esi-Error-Limit-Reset": "60"},
        )

    async def sleep_while_others_spend_it(seconds: float) -> None:
        clock.advance(seconds)
        spend_the_budget()

    def alarms() -> list[str]:
        return [
            message for _, level, message in loud_records(caplog) if level == "ERROR"
        ]

    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(_contract(1), _contract(2))
        govern(jobs, clock)
        spend_the_budget()
        with patch(
            "fastapi_app.core.esi_client_class.asyncio.sleep",
            new=sleep_while_others_spend_it,
        ):
            for _ in range(2):
                await jobs.enrichment.run_enrichment()
            assert alarms() == []
            await jobs.enrichment.run_enrichment()
        assert alarms() == [
            "Enrichment was stopped before it could try a single contract, 3 runs in a row. "
            "Still to be enriched: pending=2 incomplete=0 stale_version=0 "
            "repeatedly_failing=0."
        ]
        assert server.requests == []
        for cid in (1, 2):
            assert await _retry_state(db_session, cid) == (0, None)

        # One run that gets somewhere starts the count again.
        caplog.clear()
        govern(jobs, clock)
        await jobs.enrichment.run_enrichment()
        assert await _ids_with_status(db_session, "COMPLETED") == {1, 2}
        server.item_pages[3] = [[item_row(3, RIFTER)]]
        await _store(_contract(3))
        spend_the_budget()
        with patch(
            "fastapi_app.core.esi_client_class.asyncio.sleep",
            new=sleep_while_others_spend_it,
        ):
            for _ in range(2):
                await jobs.enrichment.run_enrichment()
        assert alarms() == []


async def test_an_empty_queue_is_no_stall_even_if_esi_holds_the_names_back(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """With no contract due the run only fills in missing names, which can be stopped too."""
    clock = Clock(monkeypatch)
    server = EsiServer(item_pages={1: [[item_row(1, RIFTER)]]})
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(_contract(1))
        await jobs.enrichment.run_enrichment()
        async with contract_enrichment.AsyncSessionLocal.begin() as session:
            await session.execute(text("DELETE FROM esi_taxonomy_cache"))
        jobs.esi_client.redis_client.store.clear()
        govern(jobs, clock)
        with patch.object(jobs.esi_client.governor, "wait_needed", return_value=3600.0):
            for _ in range(4):
                await jobs.enrichment.run_enrichment()

    assert [record for record in loud_records(caplog) if record[1] == "ERROR"] == []


# --- being stopped -------------------------------------------------------------------


async def test_a_stop_during_type_lookups_changes_nothing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The time runs out with one contract's type known and the other's never asked for.
    Nothing was learned about the second, so it is not put off, and the run ends."""
    clock = Clock(monkeypatch)

    class OneLookupUsesUpTheTime(EsiServer):
        def __call__(self, request):
            if request.url.path == "/v1/universe/groups/25/":
                clock.advance(240)
            return super().__call__(request)

    server = OneLookupUsesUpTheTime(
        item_pages={1: [[item_row(1, RIFTER)]], 2: [[item_row(2, TRITANIUM)]]}
    )
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(_contract(1), _contract(2), _contract(3, item_fetch_attempts=1))
        monkeypatch.setattr(
            contract_enrichment.ContractEnrichmentService._next_batch,
            "__defaults__",
            (2,),
        )
        # One lookup at a time, so that the second one always comes too late.
        monkeypatch.setattr(
            "fastapi_app.services.esi_lookups.ENRICHMENT_CONCURRENCY",
            1,
            raising=True,
        )
        await jobs.enrichment.run_enrichment()

    states = {cid: await enrichment_state(db_session, cid) for cid in (1, 2)}
    completed = {cid for cid, state in states.items() if state[1] == "COMPLETED"}
    [untouched] = {1, 2} - completed
    assert states[untouched] == (False, "PENDING_ITEMS", 0)
    assert await _retry_state(db_session, untouched) == (0, None)
    assert await stored_items(db_session, untouched) == []
    assert _requests_for_items(server) == [1, 2]  # contract 3 was not begun
    assert (
        "fastapi_app.services.contract_enrichment",
        "WARNING",
        "The items of 1 contracts were not stored, because looking up their types was stopped; "
        "they are tried again next run.",
    ) in loud_records(caplog)


@pytest.mark.parametrize(
    "pages, logs_an_error",
    [
        ([_status_page(500), _status_page(404)], True),
        ([[item_row(1, 404404)], _status_page(404)], True),
        ([[{**item_row(1, RIFTER), "quantity": None}], _status_page(404)], True),
        (
            [[{**item_row(1, RIFTER), "quantity": None}], [item_row(2, 404404)]],
            True,
        ),
        ([_status_page(404), _status_page(403)], False),
        ([_status_page(404), []], False),
        ([_status_page(500), [item_row(1, RIFTER)]], False),
        ([], False),
    ],
    ids=[
        "server-error",
        "unknown-type",
        "refused-by-the-database",
        "refused-beside-an-unknown-type",
        "all-gone",
        "gone-or-empty",
        "one-completed",
        "idle",
    ],
)
async def test_a_stalled_enrichment_run_logs_an_error(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    no_waiting,
    caplog,
    pages,
    logs_an_error,
):
    """`/ready` watches discovery alone, so this line is the only sign of a stall. Contracts
    accepted between the sweep and the fetch are no stall."""
    server = LookupFails(item_pages={cid: [page] for cid, page in enumerate(pages, 1)})
    server.failing["/v3/universe/types/404404/"] = 404
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(*[_contract(cid) for cid in server.item_pages])
        await jobs.enrichment.run_enrichment()

    stalls = [
        (level, message)
        for _, level, message in loud_records(caplog)
        if message.startswith("Enrichment tried")
    ]
    unknown_type = any(
        isinstance(page, list) and page and page[0]["type_id"] == 404404
        for page in pages
    )
    assert stalls == (
        [
            (
                "ERROR",
                "Enrichment tried 2 contracts and completed none. Still to be enriched: "
                f"pending={2 - unknown_type} incomplete={int(unknown_type)} stale_version=0 "
                "repeatedly_failing=0.",
            )
        ]
        if logs_an_error
        else []
    )


# --- one bad contract ----------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_value",
    [
        pytest.param({"quantity": None}, id="refused-by-postgresql"),
        pytest.param({"quantity": 2**40}, id="refused-by-the-driver"),
    ],
)
async def test_one_unpersistable_contract_does_not_block_its_batch(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog, bad_value
):
    server = EsiServer(
        item_pages={
            cid: [[item_row(cid, RIFTER), item_row(cid + 100, TRITANIUM)]]
            for cid in (1, 2, 3)
        }
    )
    server.item_pages[2][0][0].update(bad_value)
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(*[_contract(cid) for cid in (1, 2, 3)])
        await jobs.enrichment.run_enrichment()

        for cid in (1, 3):
            assert await _retry_state(db_session, cid) == (0, None)
        assert await _ids_with_status(db_session, "COMPLETED") == {1, 3}
        jobs.matcher.match_contracts.assert_awaited_once_with({1, 3})
        assert await enrichment_state(db_session, 2) == (False, "PENDING_ITEMS", 0)
        assert (await _retry_state(db_session, 2))[0] == 1
        assert await stored_items(db_session, 2) == []
        assert [message.split(":")[0] for _, _, message in loud_records(caplog)] == [
            "A batch of 3 contracts could not be stored; storing them one at a time.",
            "The items of contract 2 could not be stored",
        ]

        await jobs.enrichment.run_enrichment()
        assert _requests_for_items(server) == [1, 2, 3]


async def test_failed_lookups_keep_the_stored_values_of_every_item(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """The stored values are read a thousand records at a time."""
    records = range(1, 1003)
    server = LookupFails(
        item_pages={1: [[item_row(record, TRITANIUM) for record in records]]}
    )
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(_contract(1))
        await jobs.enrichment.run_enrichment()
        stored = await stored_items(db_session, 1)
        assert {item["type_name"] for item in stored} == {"Tritanium"}

        monkeypatch.setattr(
            contract_enrichment, "ENRICHMENT_VERSION", ENRICHMENT_VERSION + 1
        )
        jobs.esi_client.redis_client.store.clear()
        server.failing["/v3/universe/types/34/"] = 404
        await jobs.enrichment.run_enrichment()

    assert len(stored) == len(records)
    assert await stored_items(db_session, 1) == stored


async def test_version_bump_requeues_without_demoting(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, no_waiting
):
    """The items and the ship flag stay on the site until better ones are there."""
    server = EsiServer(item_pages={1: [[item_row(1, RIFTER)]]})
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(_contract(1))
        await jobs.enrichment.run_enrichment()
        items = await stored_items(db_session, 1)
        assert [item["type_name"] for item in items] == ["Rifter"]

        monkeypatch.setattr(
            contract_enrichment, "ENRICHMENT_VERSION", ENRICHMENT_VERSION + 1
        )
        server.item_pages[1] = [_status_page(500)]
        await jobs.enrichment.run_enrichment()
        assert await enrichment_state(db_session, 1) == (
            True,
            "COMPLETED",
            ENRICHMENT_VERSION,
        )
        assert await stored_items(db_session, 1) == items
        assert (await _retry_state(db_session, 1))[0] == 1

        await _all_retries_due()
        server.item_pages[1] = [[item_row(1, TRITANIUM)]]
        await jobs.enrichment.run_enrichment()

    assert await enrichment_state(db_session, 1) == (
        False,
        "COMPLETED",
        ENRICHMENT_VERSION + 1,
    )
    assert [i["type_name"] for i in await stored_items(db_session, 1)] == ["Tritanium"]


# --- alerts --------------------------------------------------------------------------


def _matcher() -> WatchlistMatcherService:
    settings = MagicMock()
    settings.WATCHLIST_MATCH_INTERVAL_SECONDS = 900
    settings.NOTIFICATION_RETENTION_DAYS = 90
    return WatchlistMatcherService(settings=settings)


async def _watch_rifters(*character_ids: int) -> None:
    async with contract_enrichment.AsyncSessionLocal.begin() as session:
        for character_id in character_ids:
            user = User(
                character_id=character_id,
                character_name="Pilot",
                owner_hash=f"OWN{character_id}",
                watchlist_alerts_enabled=True,
            )
            session.add(user)
            await session.flush()
            session.add(
                WatchlistItem(user_id=user.id, type_id=RIFTER, type_name="Rifter")
            )


async def _notified(db_session: AsyncSession) -> list[tuple[int, int]]:
    rows = await db_session.execute(
        select(Notification.user_id, Notification.contract_id).order_by(
            Notification.user_id, Notification.contract_id
        )
    )
    return [tuple(row) for row in rows]


async def test_new_contract_alerts_in_the_run_that_enriches_it(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Without waiting for the periodic pass, and for the contracts of this run alone."""
    server = EsiServer(
        item_pages={1: [[item_row(1, RIFTER)]], 2: [[item_row(2, TRITANIUM)]]},
    )
    async with whole_runs_over(server, monkeypatch, matcher=_matcher()) as (jobs, _):
        await _watch_rifters(91000001)
        await _store(
            _contract(1),
            _contract(2),
            _contract(
                3,
                item_processing_status="COMPLETED",
                enrichment_version=ENRICHMENT_VERSION,
            ),
        )
        async with contract_enrichment.AsyncSessionLocal.begin() as session:
            session.add(
                ContractItem(**item_row(3, RIFTER), contract_id=3, is_singleton=False)
            )
        await jobs.enrichment.run_enrichment()
        assert [contract for _, contract in await _notified(db_session)] == [1]

        # The periodic pass finds the other one, and does not repeat the first.
        with patch.object(watchlist_matcher, "job_lock"):
            await jobs.matcher.run_matching()
    assert [contract for _, contract in await _notified(db_session)] == [1, 3]


async def test_matcher_failure_keeps_enrichment_committed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    matcher = MagicMock(
        match_contracts=AsyncMock(side_effect=RuntimeError("matcher broke"))
    )
    server = EsiServer(item_pages={1: [[item_row(1, RIFTER)]]})
    async with whole_runs_over(server, monkeypatch, matcher=matcher) as (jobs, _):
        await _store(_contract(1))
        await jobs.enrichment.run_enrichment()

    assert await enrichment_state(db_session, 1) == (
        True,
        "COMPLETED",
        ENRICHMENT_VERSION,
    )
    assert loud_records(caplog) == [
        (
            "fastapi_app.services.contract_enrichment",
            "ERROR",
            "Could not match 1 enriched contracts against the watchlists; the next full pass will.",
        )
    ]


async def test_overlapping_match_passes_do_not_deadlock(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Two passes insert the same keys, one row per statement, while the database hands them
    over in opposite orders. Each holds its first insert until the other has made one too, or
    is seen to be waiting."""
    monkeypatch.setattr(watchlist_matcher, "NOTIFICATION_INSERT_CHUNK", 1)
    ids = [1, 2, 3]
    async with whole_runs_over(EsiServer(), monkeypatch, matcher=_matcher()) as (
        jobs,
        _,
    ):
        await _watch_rifters(91000001, 91000002)
        await _store(*[_contract(cid) for cid in ids])
        async with contract_enrichment.AsyncSessionLocal.begin() as session:
            session.add_all(
                ContractItem(
                    **item_row(cid, RIFTER), contract_id=cid, is_singleton=False
                )
                for cid in ids
            )

        async def one_pass(reverse: bool) -> int:
            async with contract_enrichment.AsyncSessionLocal() as session:
                execute = session.execute

                async def in_this_order(statement, *args, **kwargs):
                    result = await execute(statement, *args, **kwargs)
                    if statement.is_select:
                        rows = sorted(result.all(), key=str, reverse=reverse)
                        return MagicMock(all=lambda: rows)
                    await asyncio.sleep(0.1)
                    return result

                monkeypatch.setattr(session, "execute", in_this_order)
                _, created = await jobs.matcher._match_and_notify(session, ids)
                await session.commit()
                return created

        async with asyncio.timeout(20):
            created = await asyncio.gather(one_pass(False), one_pass(True))

    assert sum(created) == 6
    notified = await _notified(db_session)
    assert len(notified) == len(set(notified)) == 6


async def test_matching_an_id_list_ignores_every_other_contract(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    async with whole_runs_over(EsiServer(), monkeypatch, matcher=_matcher()) as (
        jobs,
        _,
    ):
        await _watch_rifters(91000001)
        await _store(*[_contract(cid) for cid in (1, 2, 3)])
        async with contract_enrichment.AsyncSessionLocal.begin() as session:
            session.add_all(
                ContractItem(
                    **item_row(cid, RIFTER), contract_id=cid, is_singleton=False
                )
                for cid in (1, 2, 3)
            )
        assert await jobs.matcher.match_contracts([]) == 0
        assert await jobs.matcher.match_contracts({3, 1}) == 2
        assert await jobs.matcher.match_contracts({3, 1}) == 0
    assert [contract for _, contract in await _notified(db_session)] == [1, 3]


# --- the database misbehaving ----------------------------------------------------------


async def test_a_run_ends_when_its_failures_cannot_be_recorded(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """With nothing written, the same contracts would be picked again at once, for ever."""
    server = EsiServer(item_pages={1: [_status_page(404)]})
    async with whole_runs_over(server, monkeypatch) as (jobs, store):
        await _store(_contract(1))
        with patch.object(
            jobs.enrichment,
            "_put_off",
            AsyncMock(side_effect=RuntimeError("read-only")),
        ):
            async with asyncio.timeout(5):
                await jobs.enrichment.run_enrichment()

    assert _requests_for_items(server) == [1]
    assert contract_enrichment.ENRICHMENT_LOCK_KEY not in store
    assert "An unexpected error ended contract enrichment: read-only" in caplog.text


async def test_taxonomy_failure_neither_loses_items_nor_ends_the_run(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Names of groups and categories are a convenience, filled in after the batch."""
    monkeypatch.setattr(
        contract_enrichment.ContractEnrichmentService._next_batch, "__defaults__", (1,)
    )
    server = EsiServer(item_pages={cid: [[item_row(cid, RIFTER)]] for cid in (1, 2)})
    async with whole_runs_over(server, monkeypatch) as (jobs, _):
        await _store(_contract(1), _contract(2))
        with patch.object(
            jobs.enrichment,
            "_store_names",
            AsyncMock(side_effect=RuntimeError("no table")),
        ):
            await jobs.enrichment.run_enrichment()

    assert await _ids_with_status(db_session, "COMPLETED") == {1, 2}
    assert {(level, message) for _, level, message in loud_records(caplog)} == {
        ("ERROR", "Could not fill the taxonomy name cache; the next batch tries again.")
    }
