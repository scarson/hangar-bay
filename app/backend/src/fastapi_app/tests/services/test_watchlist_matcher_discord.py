# ABOUTME: Tests for how the matcher queues notifications for Discord as it creates them.
# ABOUTME: The central promise: a webhook only ever receives matches found after it was saved.
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select

import fastapi_app.services.watchlist_matcher as wm
from fastapi_app.core.config import settings
from fastapi_app.models import (
    Contract,
    ContractItem,
    DiscordWebhook,
    Notification,
    User,
    WatchlistItem,
)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def watcher(db_session) -> User:
    user = User(character_id=91000001, character_name="Pilot", owner_hash="OWN")
    db_session.add(user)
    await db_session.flush()
    db_session.add(WatchlistItem(user_id=user.id, type_id=621, type_name="Caracal"))
    await db_session.flush()
    return user


async def _list_contracts(db, contract_ids) -> None:
    now = datetime.now(timezone.utc)
    for contract_id in contract_ids:
        db.add(
            Contract(
                contract_id=contract_id, price=1_000_000, collateral=0, status="unknown",
                type="item_exchange", issuer_id=1, issuer_corporation_id=1, for_corporation=False,
                start_location_region_id=10000002, date_issued=now,
                date_expired=now + timedelta(days=7),
                items=[
                    ContractItem(
                        record_id=contract_id, type_id=621, quantity=1, is_included=True,
                        is_singleton=False,
                    )
                ],
            )
        )
    await db.flush()


async def _save_webhook(db, user, **fields) -> None:
    db.add(
        DiscordWebhook(
            user_id=user.id, owner_hash=user.owner_hash, credential_ciphertext="c",
            id_hint="0001", **fields,
        )
    )
    await db.flush()


async def _match(db) -> tuple[int, int]:
    return await wm.WatchlistMatcherService(settings=settings)._match_and_notify(db)


async def _states(db) -> dict[int, str | None]:
    rows = await db.execute(select(Notification.contract_id, Notification.discord_state))
    return dict(rows.tuples().all())


@pytest.mark.parametrize(
    "webhook, state",
    [
        ({}, "pending"),
        ({"status": "disabled", "disabled_reason": "gone"}, None),
        (None, None),
    ],
    ids=["active", "disabled", "none"],
)
async def test_a_match_is_queued_only_for_an_active_webhook(db_session, watcher, webhook, state):
    if webhook is not None:
        await _save_webhook(db_session, watcher, **webhook)
    await _list_contracts(db_session, [1])
    assert await _match(db_session) == (1, 1)
    assert await _states(db_session) == {1: state}


async def test_another_users_webhook_does_not_queue_a_match(db_session, watcher):
    other = User(character_id=91000002, character_name="Other", owner_hash="OWN2")
    db_session.add(other)
    await db_session.flush()
    await _save_webhook(db_session, other)
    await _list_contracts(db_session, [1])
    await _match(db_session)
    assert await _states(db_session) == {1: None}


async def test_existing_notifications_stay_unqueued_when_a_webhook_is_saved(db_session, watcher):
    await _list_contracts(db_session, range(1, 501))
    assert await _match(db_session) == (500, 500)

    await _save_webhook(db_session, watcher)
    await _list_contracts(db_session, [501])
    # The run sees all 501 contracts again, and creates only the last one.
    assert await _match(db_session) == (501, 1)
    assert await _states(db_session) == {n: None for n in range(1, 501)} | {501: "pending"}


async def test_every_chunk_of_a_large_insert_is_queued(db_session, watcher, monkeypatch):
    monkeypatch.setattr(wm, "NOTIFICATION_INSERT_CHUNK", 2)
    await _save_webhook(db_session, watcher)
    await _list_contracts(db_session, range(1, 6))
    assert await _match(db_session) == (5, 5)
    pending = select(func.count()).where(Notification.discord_state == "pending")
    assert await db_session.scalar(pending) == 5


async def test_a_full_chunk_stays_inside_the_driver_parameter_limit(db_session, watcher):
    """asyncpg refuses a statement with more than 32767 parameters."""
    await _save_webhook(db_session, watcher)
    count = wm.NOTIFICATION_INSERT_CHUNK
    await _list_contracts(db_session, range(1, count + 1))
    assert await _match(db_session) == (count, count)
