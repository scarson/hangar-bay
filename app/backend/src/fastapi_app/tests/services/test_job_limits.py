# ABOUTME: Tests that a job's time limits hold even while the database does not answer.
# ABOUTME: A small TCP proxy in front of the test database stands in for a frozen server.
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fastapi_app.services import (
    background_aggregation,
    contract_enrichment,
    ingestion_backlog,
)
from fastapi_app.services.job_limits import JobLimits
from fastapi_app.tests.conftest import TEST_DATABASE_URL
from fastapi_app.tests.ingestion_double import (
    SESSION_USERS,
    EsiServer,
    item_row,
    ship_contract_dict,
    whole_runs_over,
)

pytestmark = pytest.mark.asyncio

REGION = 10000002


class _FreezingDatabase:
    """A proxy to the test database that forwards everything until it is frozen."""

    def __init__(self):
        self.url = make_url(TEST_DATABASE_URL)
        self.frozen = False
        self._writers: list[asyncio.StreamWriter] = []
        self._pumps: list[asyncio.Task] = []

    async def _pump(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        while data := await reader.read(65536):
            if self.frozen:
                await asyncio.Event().wait()
            writer.write(data)

    async def _connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ):
        db_reader, db_writer = await asyncio.open_connection(
            self.url.host, self.url.port
        )
        self._writers += [writer, db_writer]
        self._pumps += [
            asyncio.create_task(self._pump(reader, db_writer)),
            asyncio.create_task(self._pump(db_reader, writer)),
        ]

    @asynccontextmanager
    async def sessions(self):
        """A session factory whose connections all pass through the proxy."""
        server = await asyncio.start_server(self._connect, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        engine = create_async_engine(self.url.set(host="127.0.0.1", port=port))
        tasks_before = asyncio.all_tasks()
        try:
            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            for pump in self._pumps:
                pump.cancel()
            for writer in self._writers:
                writer.close()
            server.close()
            await engine.dispose()
            # Closing a connection that was dropped goes on waiting for the database. Left
            # alone, those tasks are reported as errors in whichever test runs later.
            left_over = asyncio.all_tasks() - tasks_before
            for task in left_over:
                task.cancel()
            await asyncio.gather(*left_over, return_exceptions=True)


@pytest.fixture
def short_limits(monkeypatch: pytest.MonkeyPatch):
    """Limits that run out while a test waits, in the proportions of the real ones."""
    limits = MagicMock(
        wraps=JobLimits(600),
        esi_budget_seconds=600,
        hard_limit_seconds=0.5,
        lock_ttl_seconds=60,
    )
    monkeypatch.setattr(background_aggregation, "DISCOVERY_LIMITS", limits)
    monkeypatch.setattr(contract_enrichment, "ENRICHMENT_LIMITS", limits)
    monkeypatch.setattr(
        "fastapi_app.services.job_limits.UNWIND_SECONDS", 0.2, raising=False
    )


@pytest.mark.parametrize("job", ["discovery", "enrichment"])
async def test_a_database_that_stops_answering_cannot_hold_a_job(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, short_limits, caplog, job
):
    """Cancelling a query makes the driver wait for the server to confirm it, for ever if
    need be. The job would keep its lock, the write lock and its only slot in the scheduler,
    and ingestion would stop until the process is restarted."""
    server = EsiServer(
        regions={REGION: [ship_contract_dict(1)]}, item_pages={1: [[item_row(1, 587)]]}
    )
    module = {"discovery": background_aggregation, "enrichment": contract_enrichment}[
        job
    ]
    async with whole_runs_over(server, monkeypatch) as (jobs, store):
        run_job, key = {
            "discovery": (
                jobs.discovery.run_discovery,
                background_aggregation.DISCOVERY_LOCK_KEY,
            ),
            "enrichment": (
                jobs.enrichment.run_enrichment,
                contract_enrichment.ENRICHMENT_LOCK_KEY,
            ),
        }[job]
        if job == "enrichment":
            await jobs.discovery.run_discovery()
        healthy_sessions = module.AsyncSessionLocal
        database = _FreezingDatabase()
        async with database.sessions() as sessions:
            monkeypatch.setattr(module, "AsyncSessionLocal", sessions)
            upsert = module.bulk_upsert

            async def upsert_into_a_frozen_database(*args, **kwargs):
                database.frozen = True
                await upsert(*args, **kwargs)

            monkeypatch.setattr(module, "bulk_upsert", upsert_into_a_frozen_database)
            async with asyncio.timeout(5):
                await run_job()  # must not raise

            assert key not in store
            assert not jobs.write_lock.locked()
            assert "run cut off after 0.5s" in caplog.text

            # The database is back, and so is the job.
            monkeypatch.setattr(module, "AsyncSessionLocal", healthy_sessions)
            monkeypatch.setattr(module, "bulk_upsert", upsert)
            await jobs.run()

    status = await db_session.execute(
        text("SELECT item_processing_status FROM contracts")
    )
    assert status.scalars().all() == ["COMPLETED"]


async def test_a_database_that_stops_answering_cannot_hold_the_backlog_measurement(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, short_limits, caplog
):
    """Each job measures the backlog last, after its own time limit has ended."""
    monkeypatch.setattr(ingestion_backlog, "MEASUREMENT_TIMEOUT_SECONDS", 0.3)
    measure = ingestion_backlog.measure_enrichment_backlog
    database = _FreezingDatabase()

    async def measure_in_a_frozen_database(session):
        await session.execute(text("SELECT 1"))
        database.frozen = True
        return await measure(session)

    monkeypatch.setattr(
        ingestion_backlog, "measure_enrichment_backlog", measure_in_a_frozen_database
    )
    async with database.sessions() as sessions:
        monkeypatch.setattr(ingestion_backlog, "AsyncSessionLocal", sessions)
        async with asyncio.timeout(5):
            await ingestion_backlog.publish_enrichment_backlog()  # must not raise

    assert "Failed to measure the enrichment backlog" in caplog.text
