# ABOUTME: Tests for APScheduler construction — jobstore choice, app.state wiring and stopping.
# ABOUTME: Pins the in-memory jobstore: scheduler state must never live in an evicting cache.
import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.jobstores.redis import RedisJobStore
from fastapi import FastAPI

import fastapi_app.main as main_mod
from fastapi_app.core.config import settings
from fastapi_app.core.scheduler import (
    add_discord_delivery_job,
    add_discovery_job,
    add_enrichment_job,
    add_market_price_refresh_job,
    add_watchlist_matcher_job,
    create_scheduler,
    stop_scheduler,
)
from fastapi_app.services import scheduled_jobs


def test_create_scheduler_uses_in_memory_jobstore():
    """The lifespan re-registers every job on boot (replace_existing=True), so a
    persistent jobstore adds nothing — while a Redis-backed one colocates the
    scheduler's job records with a cache running allkeys-lru, where memory
    pressure silently evicts them: no due jobs, no errors, no ticks (production
    outage 2026-07-23, 3.6 days without a scheduler tick)."""
    app = FastAPI()
    scheduler = create_scheduler(app, settings)
    store = scheduler._jobstores["default"]
    assert isinstance(store, MemoryJobStore)
    assert not isinstance(store, RedisJobStore)


def test_create_scheduler_attaches_scheduler_to_app_state():
    app = FastAPI()
    scheduler = create_scheduler(app, settings)
    assert app.state.scheduler is scheduler


@pytest.mark.parametrize(
    "add_job, job_id",
    [(add_discovery_job, "discover_contracts"), (add_enrichment_job, "enrich_contracts")],
)
def test_each_ingestion_job_runs_single_instance(add_job, job_id):
    """max_instances=1 keeps two runs of a job in one process apart even where the Valkey
    lock cannot: the second would reset the deadline on the ESI client they share. The
    value must be pinned, not inherited from a library default.
    """
    app = FastAPI()
    scheduler = create_scheduler(app, settings)
    add_job(scheduler, MagicMock(), settings)
    job = scheduler.get_job(job_id)
    assert job.max_instances == 1


@pytest.fixture
def no_backlog(monkeypatch):
    monkeypatch.setattr(scheduled_jobs, "publish_enrichment_backlog", AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [True, False])
async def test_a_commit_wakes_enrichment(no_backlog, committed):
    """Contracts seen for the first time are enriched at once, not at the next interval.
    A discovery that stored nothing has nothing to announce."""
    scheduler = create_scheduler(FastAPI(), settings)
    enriched = asyncio.Event()
    enrichment = MagicMock(run_enrichment=AsyncMock(side_effect=lambda: enriched.set()))
    discovered = asyncio.Event()

    async def run_discovery():
        discovered.set()
        return committed

    add_enrichment_job(scheduler, enrichment, settings)
    add_discovery_job(scheduler, MagicMock(run_discovery=run_discovery), settings)
    scheduler.start()
    try:
        async with asyncio.timeout(5):
            await discovered.wait()
            if committed:
                await enriched.wait()
            else:
                await asyncio.sleep(0.1)
        assert enriched.is_set() is committed
        due_in = scheduler.get_job("enrich_contracts").next_run_time - datetime.now(timezone.utc)
        assert timedelta(seconds=290) < due_in <= timedelta(seconds=300)
    finally:
        await stop_scheduler(scheduler)


@pytest.mark.asyncio
async def test_waking_enrichment_while_it_runs_neither_doubles_nor_stops_it(no_backlog, caplog):
    """The running instance finds the new contracts by itself. The skipped one must not
    cost the job its place in the schedule either."""
    scheduler = create_scheduler(FastAPI(), settings)
    started, finish = asyncio.Event(), asyncio.Event()
    runs = []

    async def run_enrichment():
        runs.append("started")
        started.set()
        await finish.wait()
        runs.append("finished")

    add_enrichment_job(scheduler, MagicMock(run_enrichment=run_enrichment), settings)
    scheduler.start()
    try:
        async with asyncio.timeout(5):
            discovery = MagicMock(run_discovery=AsyncMock(return_value=True))
            await scheduled_jobs.run_discovery_job(discovery, scheduler)
            await started.wait()
            await scheduled_jobs.run_discovery_job(discovery, scheduler)
            while "maximum number of running instances reached" not in caplog.text:
                await asyncio.sleep(0.01)
            finish.set()
            while len(runs) < 2:
                await asyncio.sleep(0.01)
        assert runs == ["started", "finished"]
        assert scheduler.get_job("enrich_contracts").next_run_time > datetime.now(timezone.utc)
    finally:
        await stop_scheduler(scheduler)


@pytest.mark.asyncio
async def test_a_failing_wake_up_does_not_fail_discovery(no_backlog, caplog):
    scheduler = MagicMock()
    scheduler.modify_job.side_effect = RuntimeError("no such job")
    discovery = MagicMock(run_discovery=AsyncMock(return_value=True))

    await scheduled_jobs.run_discovery_job(discovery, scheduler)

    scheduled_jobs.publish_enrichment_backlog.assert_awaited_once_with()
    assert "An error occurred during the scheduled discovery job: no such job" in caplog.text


# --- stopping ----------------------------------------------------------------
# uvicorn ends the process as soon as the lifespan returns, so a cancelled job only gets to
# roll back, record its outcome and release its lock if shutdown waits for it.


class _SlowToStopService:
    """A job body that needs a moment to clean up once it is cancelled."""

    def __init__(self, cleanup_seconds: float = 0.05):
        self.started = asyncio.Event()
        self.cleaned_up = False
        self._cleanup_seconds = cleanup_seconds

    async def _run(self):
        self.started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(self._cleanup_seconds)
            self.cleaned_up = True

    run_discovery = _run
    run_enrichment = _run
    run_matching = _run
    run_delivery = _run
    run_refresh = _run


def _add_delivery_job_now(scheduler, service, app_settings):
    add_discord_delivery_job(scheduler, service, app_settings)
    scheduler.modify_job("deliver_discord_alerts", next_run_time=datetime.now())


class _StopsOnTheSecondCancellation(_SlowToStopService):
    """A job body whose first cancellation is waited out without end, as asyncpg does."""

    def __init__(self):
        super().__init__(cleanup_seconds=0)

    async def _run(self):
        try:
            await super()._run()
        finally:
            self.cleaned_up = False
            try:
                await asyncio.Event().wait()
            finally:
                self.cleaned_up = True

    run_discovery = _run
    run_enrichment = _run
    run_matching = _run
    run_refresh = _run


class _CleansUpThroughEveryCancellation(_SlowToStopService):
    """A job body that no cancellation ends before its clean-up is complete."""

    async def _run(self):
        self.started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup = asyncio.ensure_future(asyncio.sleep(self._cleanup_seconds))
            while not cleanup.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(cleanup)
            self.cleaned_up = True

    run_discovery = _run


def _add_matcher_job_now(scheduler, service, app_settings):
    add_watchlist_matcher_job(scheduler, service, app_settings)
    scheduler.modify_job("match_watchlists", next_run_time=datetime.now())


def _add_enrichment_job_now(scheduler, service, app_settings):
    add_enrichment_job(scheduler, service, app_settings)
    scheduler.modify_job("enrich_contracts", next_run_time=datetime.now())


def _add_price_job_now(scheduler, service, app_settings):
    turned_on = app_settings.model_copy(update={"MARKET_PRICE_REFRESH_ENABLED": True})
    add_market_price_refresh_job(scheduler, service, turned_on)
    scheduler.modify_job("refresh_market_prices", next_run_time=datetime.now())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "add_job",
    [
        add_discovery_job, _add_enrichment_job_now, _add_matcher_job_now, _add_delivery_job_now,
        _add_price_job_now,
    ],
)
async def test_stopping_waits_for_a_running_job_to_clean_up(add_job):
    scheduler = create_scheduler(FastAPI(), settings)
    service = _SlowToStopService()
    add_job(scheduler, service, settings)
    scheduler.start()
    async with asyncio.timeout(5):
        await service.started.wait()
        await stop_scheduler(scheduler)

    assert service.cleaned_up
    assert not scheduler.running


@pytest.mark.asyncio
async def test_stopping_with_no_job_running_does_not_wait():
    scheduler = create_scheduler(FastAPI(), settings)
    scheduler.start()
    async with asyncio.timeout(1):
        await stop_scheduler(scheduler)
    assert not scheduler.running


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "add_job",
    [add_discovery_job, _add_enrichment_job_now, _add_matcher_job_now, _add_price_job_now],
)
async def test_stopping_cancels_again_a_job_that_one_cancellation_does_not_end(
    monkeypatch, caplog, add_job
):
    """A query on a database that has stopped answering ends on the second cancellation only
    (DEPLOY-9). The job's lock is released after that, so it has to happen while there is
    still time to wait."""
    monkeypatch.setattr("fastapi_app.core.scheduler.JOB_STOP_TIMEOUT_SECONDS", 1)
    scheduler = create_scheduler(FastAPI(), settings)
    service = _StopsOnTheSecondCancellation()
    add_job(scheduler, service, settings)
    scheduler.start()
    async with asyncio.timeout(5):
        await service.started.wait()
        started_at = asyncio.get_running_loop().time()
        await stop_scheduler(scheduler)
        took = asyncio.get_running_loop().time() - started_at

    assert service.cleaned_up
    assert took < 1
    assert "still running" not in caplog.text


@pytest.mark.asyncio
async def test_stopping_gives_up_on_a_job_that_does_not_stop(monkeypatch, caplog):
    """The platform kills the process soon after asking it to stop, so waiting is bounded."""
    monkeypatch.setattr("fastapi_app.core.scheduler.JOB_STOP_TIMEOUT_SECONDS", 0.05)
    scheduler = create_scheduler(FastAPI(), settings)
    service = _CleansUpThroughEveryCancellation(cleanup_seconds=0.5)
    add_discovery_job(scheduler, service, settings)
    scheduler.start()
    async with asyncio.timeout(5):
        await service.started.wait()
        await stop_scheduler(scheduler)
        assert not service.cleaned_up
        assert "1 scheduled job(s) still running 0.05s after being cancelled" in caplog.text
        while not service.cleaned_up:
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_the_application_waits_for_its_running_job_before_it_exits(monkeypatch):
    service = _SlowToStopService()
    for name in ("create_db_tables", "init_cache", "close_cache", "close_http_client"):
        monkeypatch.setattr(main_mod, name, AsyncMock())
    for name in ("setup_logging", "validate_sso_configuration", "init_http_client", "ESIClient"):
        monkeypatch.setattr(main_mod, name, MagicMock())
    monkeypatch.setattr(main_mod, "ContractAggregationService", lambda **kwargs: service)

    app = FastAPI()
    app.state.discord_pause = main_mod.DiscordPause()
    async with asyncio.timeout(5):
        async with main_mod.lifespan(app):
            await service.started.wait()
    assert service.cleaned_up


@pytest.mark.asyncio
async def test_jobs_do_not_share_an_esi_client(monkeypatch):
    """A client keeps its connections and its run's deadline on itself, so two overlapping
    jobs would close each other's connections and use each other's time. They do share what
    is known of ESI's error limits, and the lock that keeps their writes apart."""
    for name in ("create_db_tables", "init_cache", "close_cache", "close_http_client"):
        monkeypatch.setattr(main_mod, name, AsyncMock())
    for name in ("setup_logging", "validate_sso_configuration", "init_http_client"):
        monkeypatch.setattr(main_mod, name, MagicMock())
    services = {}
    for name in ("ContractAggregationService", "ContractEnrichmentService"):

        def build(name=name, **kwargs):
            services[name] = kwargs
            return MagicMock(run_discovery=AsyncMock(return_value=False))

        monkeypatch.setattr(main_mod, name, build)
    monkeypatch.setattr(scheduled_jobs, "publish_enrichment_backlog", AsyncMock())

    app = FastAPI()
    app.state.discord_pause = main_mod.DiscordPause()
    async with main_mod.lifespan(app):
        job_ids = {job.id for job in app.state.scheduler.get_jobs()}

    discovery, enrichment = services.values()
    assert discovery["esi_client"] is not enrichment["esi_client"]
    assert discovery["esi_client"].governor is enrichment["esi_client"].governor
    assert discovery["esi_client"].governor is app.state.esi_governor
    assert discovery["write_lock"] is enrichment["write_lock"]
    assert job_ids == {
        "discover_contracts", "enrich_contracts", "match_watchlists", "deliver_discord_alerts"
    }
