# ABOUTME: Tests that a job's time limits hold even while the database does not answer.
# ABOUTME: Runs the real jobs against a database that freezes while they write to it.
import asyncio
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from fastapi_app.services import (
    background_aggregation,
    contract_enrichment,
    ingestion_backlog,
)
from fastapi_app.services.job_limits import JobLimits, time_limit
from fastapi_app.tests.freezing_database import FreezingDatabase
from fastapi_app.tests.ingestion_double import (
    SESSION_USERS,
    EsiServer,
    item_row,
    ship_contract_dict,
    whole_runs_over,
)

pytestmark = pytest.mark.asyncio

REGION = 10000002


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


async def test_restarting_a_limit_puts_off_both_cancellations(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("fastapi_app.services.job_limits.UNWIND_SECONDS", 0.05)
    async with time_limit(0.1) as limit:
        limit.restart(5)
        await asyncio.sleep(0.4)
    assert not limit.expired()

    with pytest.raises(TimeoutError):
        async with time_limit(5) as limit:
            limit.restart(0.1)
            async with asyncio.timeout(2):
                await asyncio.Event().wait()
    assert limit.expired()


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
        database = FreezingDatabase()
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
    database = FreezingDatabase()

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
