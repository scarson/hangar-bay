# ABOUTME: Tests the enrichment-backlog measurement and its publication as a gauge after each job.
# ABOUTME: Seeds real rows, so the live and delisted predicates are the production ones.
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fastapi_app.models.contracts import Contract
from fastapi_app.services import ingestion_backlog
from fastapi_app.services.enrichment_version import ENRICHMENT_VERSION
from fastapi_app.services.ingestion_backlog import (
    measure_enrichment_backlog,
    publish_enrichment_backlog,
)
from fastapi_app.services.scheduled_jobs import run_enrichment_job
from fastapi_app.tests.conftest import TEST_DATABASE_URL
from fastapi_app.tests.metric_samples import metric_value

pytestmark = pytest.mark.asyncio

REGION = 10000002
NOW = datetime.now(timezone.utc)
STATES = ("pending", "incomplete", "stale_version", "repeatedly_failing")


def _contract(
    contract_id: int,
    status: str,
    *,
    version: int = 0,
    contract_type: str = "item_exchange",
    expires_in: timedelta = timedelta(days=7),
    seen_at: datetime = NOW,
    attempts: int = 0,
) -> Contract:
    """A contract as ingestion leaves it: listed by the latest sweep unless told otherwise."""
    return Contract(
        contract_id=contract_id,
        issuer_id=1,
        issuer_corporation_id=1,
        start_location_id=60003760,
        start_location_region_id=REGION,
        type=contract_type,
        status="unknown",
        for_corporation=False,
        price=1_000_000,
        collateral=0,
        date_issued=NOW - timedelta(days=1),
        date_expired=NOW + expires_in,
        item_processing_status=status,
        enrichment_version=version,
        last_seen_at=seen_at,
        item_fetch_attempts=attempts,
    )


def _published_depths() -> dict[str, float]:
    return {
        state: metric_value("hangar_bay_ingest_queue_depth", state=state)
        for state in STATES
    }


def _loud_records(caplog) -> list[tuple[str, str, str]]:
    return [
        (record.name, record.levelname, record.getMessage())
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]


@pytest_asyncio.fixture
async def committed_sessions(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch):
    """The module's own session factory, pointed at the test database.

    publish_enrichment_backlog opens its own session, so it sees only committed rows;
    `db_session` is requested for the schema it creates and drops.
    """
    engine = create_async_engine(TEST_DATABASE_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(ingestion_backlog, "AsyncSessionLocal", maker)
    yield maker
    await engine.dispose()


async def test_backlog_counts_each_state_and_excludes_dead_and_courier_rows(
    db_session: AsyncSession,
):
    """A different number of rows per state, so two swapped states cannot still agree."""
    current, previous = ENRICHMENT_VERSION, ENRICHMENT_VERSION - 1
    db_session.add_all(
        [
            # Three pending: never enriched, whatever version their row carries.
            _contract(1, "PENDING_ITEMS"),
            _contract(2, "PENDING_ITEMS", contract_type="auction"),
            _contract(3, "PENDING_ITEMS", version=current, attempts=7),
            # Two incomplete. The second keeps the stamp of an earlier success, which says
            # nothing about its items now.
            _contract(4, "ENRICHMENT_INCOMPLETE"),
            _contract(5, "ENRICHMENT_INCOMPLETE", version=current),
            # One enriched by an earlier version of the enrichment code.
            _contract(6, "COMPLETED", version=previous),
            # Four that fail again and again, whatever else is true of them.
            _contract(11, "PENDING_ITEMS", attempts=8),
            _contract(12, "ENRICHMENT_INCOMPLETE", attempts=9),
            _contract(13, "COMPLETED", version=previous, attempts=30),
            _contract(14, "PENDING_ITEMS", attempts=8),
            # Done.
            _contract(7, "COMPLETED", version=current),
            # Never revisited, so never backlog: expired, delisted, and types without items.
            _contract(8, "PENDING_ITEMS", expires_in=timedelta(hours=-1)),
            _contract(9, "PENDING_ITEMS", seen_at=NOW - timedelta(hours=1), attempts=8),
            _contract(10, "PENDING_ITEMS", contract_type="courier"),
        ]
    )
    await db_session.flush()

    assert await measure_enrichment_backlog(db_session) == {
        "pending": 3,
        "incomplete": 2,
        "stale_version": 1,
        "repeatedly_failing": 4,
    }


async def test_backlog_of_an_empty_corpus_reports_every_state_as_zero(
    db_session: AsyncSession,
):
    assert await measure_enrichment_backlog(db_session) == dict.fromkeys(STATES, 0)


async def test_backlog_resets_an_emptied_state_to_zero(committed_sessions, caplog):
    """A gauge keeps its last value until told otherwise, so a drained state has to be
    published as 0 or it reads as a backlog that never clears."""
    async with committed_sessions.begin() as session:
        session.add_all(
            [_contract(1, "PENDING_ITEMS"), _contract(2, "ENRICHMENT_INCOMPLETE")]
        )
    await publish_enrichment_backlog()
    assert _published_depths() == {
        **dict.fromkeys(STATES, 0),
        "pending": 1,
        "incomplete": 1,
    }

    async with committed_sessions.begin() as session:
        await session.execute(
            update(Contract).values(
                item_processing_status="COMPLETED",
                enrichment_version=ENRICHMENT_VERSION,
            )
        )
    await publish_enrichment_backlog()

    assert _published_depths() == dict.fromkeys(STATES, 0)
    assert _loud_records(caplog) == []


@pytest.mark.parametrize("run_result", [None, RuntimeError("simulated run failure")])
async def test_the_job_publishes_the_backlog_after_every_run(
    committed_sessions, caplog, run_result
):
    """After the run, so the depth describes what the run left; and after a failed one
    too, which is when the queue is most worth seeing."""
    service = MagicMock()

    async def run_and_leave_one_pending():
        async with committed_sessions.begin() as session:
            session.add(_contract(1, "PENDING_ITEMS"))
        if run_result is not None:
            raise run_result

    service.run_enrichment = run_and_leave_one_pending
    ingestion_backlog.ingest_queue_depth.labels("pending").set(99)

    await run_enrichment_job(service)

    assert _published_depths() == {**dict.fromkeys(STATES, 0), "pending": 1}
    assert _loud_records(caplog) == (
        []
        if run_result is None
        else [
            (
                "fastapi_app.services.scheduled_jobs",
                "ERROR",
                "An error occurred during the scheduled enrichment job: simulated run failure",
            )
        ]
    )


async def test_backlog_failure_does_not_fail_the_job(
    monkeypatch: pytest.MonkeyPatch, caplog
):
    """Measuring is an observation: a database that will not answer costs the reading,
    never the job."""

    def refuse_a_session():
        raise RuntimeError("simulated pool exhaustion")

    monkeypatch.setattr(ingestion_backlog, "AsyncSessionLocal", refuse_a_session)
    service = MagicMock()
    service.run_enrichment = AsyncMock()

    await run_enrichment_job(service)  # must not raise

    service.run_enrichment.assert_awaited_once_with()
    assert _loud_records(caplog) == [
        (
            "fastapi_app.services.ingestion_backlog",
            "WARNING",
            "Failed to measure the enrichment backlog; the queue depth gauge keeps its "
            "last reading.",
        )
    ]
