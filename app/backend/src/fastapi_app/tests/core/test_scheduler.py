# ABOUTME: Tests for APScheduler construction — jobstore choice, app.state wiring and stopping.
# ABOUTME: Pins the in-memory jobstore: scheduler state must never live in an evicting cache.
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.jobstores.redis import RedisJobStore
from fastapi import FastAPI

import fastapi_app.main as main_mod
from fastapi_app.core.config import settings
from fastapi_app.core.scheduler import (
    add_aggregation_job,
    add_discord_delivery_job,
    add_market_price_refresh_job,
    add_watchlist_matcher_job,
    create_scheduler,
    stop_scheduler,
)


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


def test_aggregation_job_runs_single_instance():
    """max_instances=1 is what actually serializes aggregation runs — a run's database
    time is unlimited, so it can outlast the Valkey lock's TTL (interval + margin), and a
    second in-process instance would race its tail and reset the deadline on the ESI
    client they share. The value must be pinned, not inherited from a library default.
    """
    app = FastAPI()
    scheduler = create_scheduler(app, settings)
    add_aggregation_job(scheduler, MagicMock(), settings)
    job = scheduler.get_job("aggregate_public_contracts")
    assert job.max_instances == 1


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

    run_aggregation = _run
    run_matching = _run
    run_delivery = _run
    run_refresh = _run


def _add_delivery_job_now(scheduler, service, app_settings):
    add_discord_delivery_job(scheduler, service, app_settings)
    scheduler.modify_job("deliver_discord_alerts", next_run_time=datetime.now())


def _add_matcher_job_now(scheduler, service, app_settings):
    add_watchlist_matcher_job(scheduler, service, app_settings)
    scheduler.modify_job("match_watchlists", next_run_time=datetime.now())


def _add_price_job_now(scheduler, service, app_settings):
    turned_on = app_settings.model_copy(update={"MARKET_PRICE_REFRESH_ENABLED": True})
    add_market_price_refresh_job(scheduler, service, turned_on)
    scheduler.modify_job("refresh_market_prices", next_run_time=datetime.now())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "add_job",
    [add_aggregation_job, _add_matcher_job_now, _add_delivery_job_now, _add_price_job_now],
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
async def test_stopping_gives_up_on_a_job_that_does_not_stop(monkeypatch, caplog):
    """The platform kills the process soon after asking it to stop, so waiting is bounded."""
    monkeypatch.setattr("fastapi_app.core.scheduler.JOB_STOP_TIMEOUT_SECONDS", 0.05)
    scheduler = create_scheduler(FastAPI(), settings)
    service = _SlowToStopService(cleanup_seconds=0.5)
    add_aggregation_job(scheduler, service, settings)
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
