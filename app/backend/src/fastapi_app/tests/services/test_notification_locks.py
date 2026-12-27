# ABOUTME: Every statement that changes several notifications must lock them in id order.
# ABOUTME: Two orders would let "mark all read" and Discord delivery deadlock, failing one of them.
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select, text

import fastapi_app.services.discord_delivery as delivery
from fastapi_app.api.notifications import mark_all_read
from fastapi_app.core.config import settings
from fastapi_app.models import Notification
from fastapi_app.services import discord_webhook_service
from fastapi_app.services.discord_sender import SendOutcome, SendResult
from fastapi_app.services.watchlist_matcher import WatchlistMatcherService
from fastapi_app.tests.db_locks import wait_until_blocked
from fastapi_app.tests.services.discord_delivery_world import DeliveryWorld

pytestmark = pytest.mark.asyncio

LOW, MIDDLE, HIGH = 97, 98, 99


@pytest_asyncio.fixture
async def world(committed_sessions, monkeypatch):
    monkeypatch.setattr(settings, "DISCORD_DELIVERY_ENABLED", True)
    monkeypatch.setattr(settings, "TOKEN_CIPHER_KEYS", SecretStr(Fernet.generate_key().decode()))
    monkeypatch.setattr(delivery, "AsyncSessionLocal", committed_sessions)
    # One contract shown and two summarised, so that recording a success changes two groups.
    monkeypatch.setattr(delivery, "MAX_EMBEDS", 1)
    return DeliveryWorld(committed_sessions)


async def _queue_three(world, webhook: dict, alerts: dict, newest: int = 1):
    """Three alerts whose ids run against both their order on disk and the order of a message.

    Without an explicit order, PostgreSQL would lock them from HIGH to LOW.
    """
    user = await world.user(**webhook)
    now = datetime.now(timezone.utc)
    for contract_id in (1, 2, 3):
        issued = now - timedelta(minutes=abs(contract_id - newest))
        await world.alert(user, contract_id, date_issued=issued, **alerts)
    async with world.sessions.begin() as db:
        await db.execute(text("UPDATE notifications SET id = 100 - id"))
    return user


async def _claim(world):
    async with world.sessions.begin() as db:
        return await world.service._claim_next(db, world.now)


# Each builds the statement under test, after whatever has to be committed before it.

async def _mark_all_read(world, user):
    return lambda db: mark_all_read(user=user, db=db)


async def _drop_pending(world, user):
    return lambda db: discord_webhook_service.drop_pending_alerts(db, user.id)


async def _tidy_up(world, user):
    return world.service._drop_undeliverable


async def _claim_alerts(world, user):
    return lambda db: world.service._claim_next(db, world.now)


async def _record_success(world, user):
    claim = await _claim(world)
    return lambda db: world.service._record(db, claim, SendResult(SendOutcome.DELIVERED))


async def _record_third_refusal(world, user):
    claim = await _claim(world)
    return lambda db: world.service._record(db, claim, SendResult(SendOutcome.REJECTED))


async def _prune(world, user):
    return WatchlistMatcherService(settings=settings)._prune


_LONG_AGO = datetime(2026, 1, 1, tzinfo=timezone.utc)
_EXPIRED = {"created_at": _LONG_AGO, "date_expired": _LONG_AGO}
_TWO_REFUSALS = {"last_failure": "rejected", "consecutive_failures": 2}

PATHS = [
    pytest.param(_mark_all_read, {}, {}, id="mark all read"),
    pytest.param(_drop_pending, {}, {}, id="drop pending"),
    pytest.param(_tidy_up, {}, _EXPIRED, id="tidy up"),
    pytest.param(_claim_alerts, {}, {}, id="claim"),
    pytest.param(_record_success, {}, {}, id="record success"),
    pytest.param(_record_third_refusal, _TWO_REFUSALS, {}, id="record third refusal"),
    pytest.param(_prune, {}, _EXPIRED, id="prune"),
]


async def _run(world, statement):
    async with world.sessions.begin() as db:
        await statement(db)


@pytest.mark.parametrize("path, webhook, alerts", PATHS)
async def test_rows_are_locked_from_the_lowest_id_up(world, path, webhook, alerts):
    user = await _queue_three(world, webhook, alerts)
    statement = await path(world, user)
    async with world.sessions() as blocker, world.sessions() as probe:
        await blocker.execute(select(Notification.id).where(Notification.id == MIDDLE)
                              .with_for_update())
        running = asyncio.create_task(_run(world, statement))
        await wait_until_blocked(world.sessions)
        free = await probe.scalars(select(Notification.id).with_for_update(skip_locked=True))
        still_free = list(free)
        await probe.rollback()
        await blocker.rollback()
    await asyncio.wait_for(running, 10)
    assert still_free == [HIGH]


async def test_recording_a_success_never_deadlocks_with_mark_all_read(world):
    """The message shows the alert with the lowest id, and mark all read reaches that one last."""
    user = await _queue_three(world, {}, {}, newest=3)
    record = await _record_success(world, user)
    async with world.sessions() as blocker:
        await blocker.execute(select(Notification.id).where(Notification.id == MIDDLE)
                              .with_for_update())
        reading = asyncio.create_task(_run(world, await _mark_all_read(world, user)))
        await wait_until_blocked(world.sessions, 1)
        recording = asyncio.create_task(_run(world, record))
        await wait_until_blocked(world.sessions, 2)
        await blocker.rollback()
    # With two orders, each would now hold a row the other needs: DeadlockDetectedError.
    await asyncio.wait_for(asyncio.gather(reading, recording), 10)
    notes = await world.notifications(user)
    assert [note.discord_state for note in notes] == ["summarized", "summarized", "delivered"]
    assert all(note.is_read for note in notes)


async def test_a_success_is_recorded_in_full_after_waiting_for_mark_all_read(world):
    user = await _queue_three(world, {}, {})
    record = await _record_success(world, user)
    async with world.sessions() as reading:
        await mark_all_read(user=user, db=reading)
        recording = asyncio.create_task(_run(world, record))
        await wait_until_blocked(world.sessions)
        await reading.commit()
    await asyncio.wait_for(recording, 10)
    notes = await world.notifications(user)
    assert [note.discord_state for note in notes] == ["delivered", "summarized", "summarized"]
    assert all(note.is_read for note in notes)
