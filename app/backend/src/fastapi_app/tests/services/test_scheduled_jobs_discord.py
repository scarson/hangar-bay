# ABOUTME: Tests for the scheduled Discord delivery job: registration, the off switch, metrics and log events.
# ABOUTME: Includes one pass from a watchlist match to the request Discord receives, through the real job.
import json
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from prometheus_client import REGISTRY
from pydantic import SecretStr
from structlog.testing import capture_logs

import fastapi_app.services.discord_delivery as delivery
import fastapi_app.services.discord_webhook_service as webhook_service
import fastapi_app.services.watchlist_matcher as matcher
from fastapi_app.core.config import settings
from fastapi_app.core.scheduler import add_discord_delivery_job, create_scheduler
from fastapi_app.main import app
from fastapi_app.models import WatchlistItem
from fastapi_app.services.discord_delivery import DiscordDeliveryService
from fastapi_app.services.discord_pause import DiscordPause
from fastapi_app.services.discord_sender import SendOutcome, SendResult
from fastapi_app.services.scheduled_jobs import run_discord_delivery_job
from fastapi_app.tests.services.discord_delivery_world import DeliveryWorld


@pytest_asyncio.fixture
async def world(committed_sessions, monkeypatch):
    monkeypatch.setattr(settings, "DISCORD_DELIVERY_ENABLED", True)
    monkeypatch.setattr(settings, "TOKEN_CIPHER_KEYS", SecretStr(Fernet.generate_key().decode()))
    monkeypatch.setattr(delivery, "AsyncSessionLocal", committed_sessions)
    monkeypatch.setattr(matcher, "AsyncSessionLocal", committed_sessions)
    return DeliveryWorld(committed_sessions)


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(f"hangar_bay_discord_{name}", labels) or 0


class _Increase:
    """How much a counter grew since this was created; the registry is shared by all tests."""

    def __init__(self, name: str, **labels: str):
        self._read = lambda: _sample(name, **labels)
        self._before = self._read()

    def __call__(self) -> float:
        return self._read() - self._before


# ---------- registration ----------

def test_the_job_is_registered_even_while_the_feature_is_off():
    assert settings.DISCORD_DELIVERY_ENABLED is False
    scheduler = create_scheduler(MagicMock(), settings)
    service = DiscordDeliveryService(settings, DiscordPause())
    add_discord_delivery_job(scheduler, service, settings)
    job = scheduler.get_job("deliver_discord_alerts")
    assert job.func is run_discord_delivery_job
    assert job.args == (service,)
    assert job.trigger.interval == timedelta(seconds=60)
    assert job.max_instances == 1


@pytest.mark.asyncio
async def test_the_lifespan_schedules_delivery_with_the_pause_the_api_uses(monkeypatch):
    import fastapi_app.main as main

    # An unset ENVIRONMENT means production, where startup refuses an incomplete SSO setup.
    monkeypatch.setattr(main.settings, "ENVIRONMENT", "test")
    registered = []
    for name in ("init_cache", "close_cache", "close_http_client", "create_db_tables"):
        monkeypatch.setattr(main, name, AsyncMock())
    for name in (
        "setup_logging", "init_http_client", "create_scheduler", "add_discovery_job",
        "add_enrichment_job", "add_watchlist_matcher_job",
    ):
        monkeypatch.setattr(main, name, MagicMock())
    monkeypatch.setattr(
        main, "add_discord_delivery_job", lambda scheduler, service, _: registered.append(service)
    )
    async with main.lifespan(app):
        pass
    assert [service.pause for service in registered] == [app.state.discord_pause]


@pytest.mark.asyncio
async def test_the_job_never_raises(caplog):
    service = MagicMock()
    service.run_delivery = AsyncMock(side_effect=RuntimeError("simulated job failure"))
    with caplog.at_level("INFO"):
        await run_discord_delivery_job(service)
    service.run_delivery.assert_awaited_once()
    assert "simulated job failure" in caplog.text


# ---------- the off switch ----------

@pytest.mark.asyncio
async def test_nothing_is_read_or_sent_while_the_feature_is_off(world, monkeypatch):
    user = await world.user()
    await world.alert(user, 1, created_at=world.now - timedelta(minutes=5))
    world.fail_with(httpx.ReadTimeout("slow"))
    await world.tick()
    world.pause.pause_for(6000)
    await world.tick()
    assert _sample("oldest_pending_age_seconds") > 0
    assert _sample("paused") == 1

    monkeypatch.setattr(settings, "DISCORD_DELIVERY_ENABLED", False)
    monkeypatch.setattr(delivery, "AsyncSessionLocal", MagicMock(side_effect=AssertionError))
    await world.tick()
    assert len(world.posts) == 1
    assert _sample("last_tick_timestamp") == world.now.timestamp()
    assert _sample("oldest_pending_age_seconds") == 0
    assert _sample("paused") == 0


# ---------- metrics ----------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, outcome",
    [
        (204, "delivered"), (429, "rate_limited"), (404, "gone"), (401, "unauthorized"),
        (400, "rejected"), (403, "blocked"), (500, "unavailable"),
    ],
)
async def test_every_outcome_is_counted(world, status, outcome):
    posts = _Increase("posts_total", kind="alert", outcome=outcome)
    await world.alert(await world.user())
    world.answer_with(status)
    await world.tick()
    assert posts() == 1


@pytest.mark.asyncio
async def test_an_unreadable_webhook_is_not_counted_as_a_post(world):
    posts = _Increase("posts_total", kind="alert", outcome="undecryptable")
    await world.alert(await world.user(credential_ciphertext="unreadable"))
    with capture_logs() as logs:
        await world.tick()
    assert "discord_webhook_undecryptable" in [entry["event"] for entry in logs]    # guard
    assert posts() == 0


@pytest.mark.asyncio
async def test_notification_states_are_counted(world):
    grown = {
        state: _Increase("notifications_total", state=state)
        for state in ("delivered", "summarized", "dropped")
    }
    user = await world.user()
    for contract_id in range(1, 13):
        await world.alert(user, contract_id)
    await world.alert(user, 13, created_at=world.now - timedelta(days=2))
    await world.tick()
    assert {state: increase() for state, increase in grown.items()} == {
        "delivered": 10, "summarized": 2, "dropped": 1,
    }


@pytest.mark.asyncio
async def test_a_disabled_webhook_is_counted_with_its_dropped_alerts(world):
    disabled = _Increase("webhooks_disabled_total", reason="gone")
    dropped = _Increase("notifications_total", state="dropped")
    await world.alert(await world.user())
    world.answer_with(404)
    await world.tick()
    assert (disabled(), dropped()) == (1, 1)


@pytest.mark.asyncio
async def test_test_posts_are_counted_apart_from_alerts(monkeypatch):
    class Sender:
        def __init__(self, origin):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            pass

        async def send(self, credential, payload):
            return SendResult(SendOutcome.BLOCKED)

    monkeypatch.setattr(webhook_service, "DiscordSender", Sender)
    posts = _Increase("posts_total", kind="test", outcome="blocked")
    await webhook_service._send_test_message(MagicMock(), DiscordPause())
    assert posts() == 1


def test_no_metric_identifies_a_user_or_webhook():
    labels = {
        label
        for metric in REGISTRY.collect() if metric.name.startswith("hangar_bay_discord_")
        for sample in metric.samples
        for label in sample.labels
    }
    assert labels == {"kind", "outcome", "state", "reason"}


@pytest.mark.asyncio
async def test_the_pending_age_is_measured_while_delivery_is_paused(world):
    user = await world.user()
    await world.alert(user, 1, created_at=world.now - timedelta(minutes=5))
    world.pause.pause_for(600)
    await world.tick()
    assert _sample("oldest_pending_age_seconds") == 360
    assert _sample("paused") == 1

    await world.tick(600)
    assert _sample("oldest_pending_age_seconds") == 0
    assert _sample("paused") == 0


@pytest.mark.asyncio
async def test_the_pending_age_ignores_alerts_that_cannot_be_sent(world):
    user = await world.user()
    bystander = await world.user(2, webhook=False)
    await world.alert(user, 1, last_seen_at=world.now - timedelta(hours=1))
    await world.alert(bystander, 2, queued=False, last_seen_at=world.now)
    await world.tick()
    assert await world.states(user) == ["pending"]
    assert _sample("oldest_pending_age_seconds") == 0


@pytest.mark.asyncio
async def test_a_failing_tick_still_shows_that_the_job_runs(world, monkeypatch):
    monkeypatch.setattr(delivery, "AsyncSessionLocal", MagicMock(side_effect=RuntimeError))
    with capture_logs():
        await world.tick()
    assert _sample("last_tick_timestamp") == world.now.timestamp()


# ---------- logs ----------

@pytest.mark.asyncio
async def test_one_event_per_tick_without_secrets_or_content(world):
    user = await world.user()
    await world.alert(user)
    world.answer_with(404)
    with capture_logs() as logs:
        await world.tick()
    [run] = [entry for entry in logs if entry.get("event_name") == "discord_delivery_run"]
    assert (run["success"], run["gone"]) == (True, 1)
    [disabled] = [entry for entry in logs if entry["event"] == "discord_webhook_disabled"]
    webhook = await world.webhook(user)
    assert (disabled["webhook_row_id"], disabled["reason"]) == (webhook.id, "gone")

    logged = json.dumps(logs, default=str)
    for private in (
        "FAKE-token", "100000000000000001", webhook.credential_ciphertext, "Caracal", "Pilot 1",
        user.owner_hash,
    ):
        assert private not in logged


# ---------- the whole path ----------

@pytest.mark.asyncio
async def test_a_match_reaches_discord_through_the_real_job(world, httpx_mock):
    httpx_mock.add_response(status_code=204)
    user = await world.user()
    bystander = await world.user(2, webhook=False)
    await world.alert(bystander, 7, queued=False)
    async with world.sessions.begin() as db:
        db.add(WatchlistItem(user_id=user.id, type_id=621, type_name="Caracal"))
    async with world.sessions.begin() as db:
        await matcher.WatchlistMatcherService(settings=settings)._match_and_notify(db)
    assert await world.states(user) == ["pending"]

    await run_discord_delivery_job(DiscordDeliveryService(settings, DiscordPause()))
    [request] = httpx_mock.get_requests()
    assert (request.method, request.url.host) == ("POST", "discord.com")
    assert request.url.params["wait"] == "true"
    [embed] = json.loads(request.content)["embeds"]
    assert embed["url"] == f"{settings.FRONTEND_ORIGIN}/contracts/7"
    assert await world.states(user) == ["delivered"]
    await run_discord_delivery_job(DiscordDeliveryService(settings, DiscordPause()))
    assert len(httpx_mock.get_requests()) == 1
