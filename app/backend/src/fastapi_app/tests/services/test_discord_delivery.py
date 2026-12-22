# ABOUTME: Tests for the Discord delivery run: outcomes, crash points, races, queue tidying and pausing.
# ABOUTME: Everything commits for real, because the guarantees are about what survives a commit boundary.
import asyncio
import json
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import false, text, true, update
from structlog.testing import capture_logs

import fastapi_app.services.discord_delivery as delivery
from fastapi_app.core import token_cipher
from fastapi_app.core.config import settings
from fastapi_app.models import Notification, User
from fastapi_app.services import discord_webhook_service
from fastapi_app.tests.db_locks import wait_until_blocked
from fastapi_app.tests.services.discord_delivery_world import DeliveryWorld

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(committed_sessions, monkeypatch):
    monkeypatch.setattr(settings, "DISCORD_DELIVERY_ENABLED", True)
    monkeypatch.setattr(settings, "TOKEN_CIPHER_KEYS", SecretStr(Fernet.generate_key().decode()))
    monkeypatch.setattr(delivery, "AsyncSessionLocal", committed_sessions)
    return DeliveryWorld(committed_sessions)


def _seconds(world, moment: datetime) -> int:
    return round((moment - world.now).total_seconds())


# ---------- one digest per webhook ----------

async def test_a_queued_match_is_posted_once(world):
    user = await world.user()
    await world.alert(user, 7)
    await world.tick()

    [post] = world.posts
    assert post.url.path.endswith("/FAKE-token-1-" + "x" * 40)
    [embed] = world.embeds
    assert embed["title"] == "Caracal"
    assert embed["url"] == f"{settings.FRONTEND_ORIGIN}/contracts/7"
    [note] = await world.notifications(user)
    assert (note.discord_state, note.discord_attempts) == ("delivered", 1)
    assert note.discord_delivered_at == world.now
    webhook = await world.webhook(user)
    assert webhook.last_delivered_at == world.now
    assert (webhook.lease_token, webhook.lease_expires_at) == (None, None)

    await world.tick()
    assert len(world.posts) == 1


async def test_twenty_seven_contracts_make_one_message(world):
    user = await world.user()
    for contract_id in range(1, 28):
        await world.alert(user, contract_id)
    await world.tick()

    assert len(world.posts) == 1
    # The newest ten, newest first.
    urls = [embed["url"].rsplit("/", 1)[1] for embed in world.embeds]
    assert urls == [str(n) for n in range(27, 17, -1)]
    assert "All 27:" in world.posts[0].content.decode()
    assert Counter(await world.states(user)) == {"delivered": 10, "summarized": 17}
    await world.tick()
    assert len(world.posts) == 1


async def test_a_claim_is_capped_and_its_message_does_not_claim_to_be_complete(
    world, monkeypatch
):
    assert delivery.MAX_ALERTS_PER_CLAIM == 2000
    monkeypatch.setattr(delivery, "MAX_ALERTS_PER_CLAIM", 12)
    user = await world.user()
    for contract_id in range(1, 15):
        await world.alert(user, contract_id)
    await world.tick()
    content = json.loads(world.posts[-1].content)["content"]
    assert content.startswith("12+ new watchlist matches\nShowing the 10 newest. All 12+: <")
    # The two oldest were not in the claim, and are announced next.
    assert Counter(await world.states(user)) == {
        "pending": 2, "delivered": 10, "summarized": 2,
    }
    assert [n.discord_attempts for n in await world.notifications(user)] == [0] * 2 + [1] * 12

    await world.tick()
    content = json.loads(world.posts[-1].content)["content"]
    assert content == "2 new watchlist matches"
    assert "pending" not in await world.states(user)


async def test_a_claim_reads_no_more_rows_than_it_needs(world, monkeypatch):
    """The limit is there to bound memory, so it has to be in the query."""
    monkeypatch.setattr(delivery, "MAX_ALERTS_PER_CLAIM", 2)
    user = await world.user()
    for contract_id in range(1, 6):
        await world.alert(user, contract_id)
    async with world.sessions() as db:
        assert len((await db.execute(delivery._sendable_alerts(user.id))).all()) == 3


async def test_exactly_a_full_claim_is_reported_as_complete(world, monkeypatch):
    monkeypatch.setattr(delivery, "MAX_ALERTS_PER_CLAIM", 12)
    user = await world.user()
    for contract_id in range(1, 13):
        await world.alert(user, contract_id)
    await world.tick()
    assert "All 12: <" in json.loads(world.posts[-1].content)["content"]


async def test_a_claim_never_splits_the_alerts_of_one_contract(world, monkeypatch):
    """Half a contract would be announced now, and the same contract again a minute later."""
    monkeypatch.setattr(delivery, "MAX_ALERTS_PER_CLAIM", 2)
    user = await world.user()
    await world.alert(user, 1, type_ids=(621, 587))
    await world.alert(user, 2)
    await world.tick()
    assert json.loads(world.posts[-1].content)["content"] == "1+ new watchlist matches"
    assert await world.states(user) == ["pending", "pending", "delivered"]
    await world.tick()
    assert await world.states(user) == ["delivered"] * 3


async def test_two_watched_hulls_in_one_contract_make_one_embed(world):
    user = await world.user()
    await world.alert(user, 1, type_ids=(621, 587))
    await world.tick()
    [embed] = world.embeds
    assert sorted(embed["title"].split(", ")) == ["Caracal", "Rifter"]
    assert "1 new watchlist match\"" in world.posts[0].content.decode()
    assert await world.states(user) == ["delivered", "delivered"]


@pytest.mark.parametrize(
    "requested, price",
    [((44992,), "1 ISK plus requested items"), ((), "1 ISK")],
    ids=["requests items", "sells only"],
)
async def test_the_price_says_when_the_contract_also_requests_items(world, requested, price):
    user = await world.user()
    await world.alert(user, 1, price=1, requested=requested)
    await world.tick()
    assert world.embeds[0]["fields"][0] == {
        "name": "Contract price", "value": price, "inline": True,
    }


async def test_a_hull_without_a_stored_name_is_still_announced(world):
    user = await world.user()
    await world.alert(user, 1, type_ids=(99,))
    await world.tick()
    assert world.embeds[0]["title"] == "Type 99"


async def test_unqueued_notifications_are_never_sent(world):
    """500 notifications from before the webhook existed must not flood it."""
    user = await world.user()
    await world.alert(user, 1, queued=False)
    async with world.sessions.begin() as db:
        db.add_all(
            Notification(user_id=user.id, type="watchlist_match", message="m", contract_id=n,
                         watch_type_id=621)
            for n in range(2, 501)
        )
    for _ in range(3):
        await world.tick()
    assert world.posts == []
    assert set(await world.states(user)) == {None}


# ---------- schedule ----------

async def test_a_webhook_is_served_in_every_tick(world):
    user = await world.user()
    for number in range(1, 4):
        await world.alert(user, number)
        await world.tick(60)
        assert len(world.posts) == number


async def test_a_longer_reset_after_delays_the_next_send(world):
    user = await world.user()
    world.answer_with(200, X_RateLimit_Remaining="0", X_RateLimit_Reset_After="300")
    await world.alert(user, 1)
    await world.tick()
    assert _seconds(world, (await world.webhook(user)).next_attempt_at) == 300


@pytest.mark.parametrize(
    "status, headers",
    [
        (429, {"Retry-After": "700", "X-RateLimit-Scope": "user"}),
        (200, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "700"}),
    ],
)
async def test_discords_wait_starts_when_it_answers(world, status, headers):
    user = await world.user()
    await world.alert(user)

    def answer_slowly(_request):
        world.now += timedelta(seconds=4)
        return httpx.Response(status, headers=headers)

    world.answer = answer_slowly
    await world.tick()
    assert _seconds(world, (await world.webhook(user)).next_attempt_at) == 700


async def test_the_longest_waiting_webhook_goes_first(world):
    late = await world.user(1, next_attempt_at=world.now)
    early = await world.user(2, next_attempt_at=world.now - timedelta(hours=1))
    await world.alert(late, 1)
    await world.alert(early, 2)
    await world.tick()
    assert ["-1-" in p.url.path for p in world.posts] == [False, True]


# ---------- outcomes ----------

@pytest.mark.parametrize(
    "status, headers, failure, wait",
    [
        (429, {"Retry_After": "5", "X_RateLimit_Scope": "user"}, "rate_limited", 55),
        (429, {"Retry_After": "700", "X_RateLimit_Scope": "shared"}, "rate_limited", 700),
        (403, {}, "blocked", 55),
        (500, {}, "unavailable", 55),
    ],
)
async def test_failures_that_may_pass_keep_the_alert(world, status, headers, failure, wait):
    user = await world.user()
    await world.alert(user)
    world.answer_with(status, **headers)
    await world.tick()

    webhook = await world.webhook(user)
    assert (webhook.status, webhook.last_failure) == ("active", failure)
    assert webhook.consecutive_failures == 1
    assert _seconds(world, webhook.next_attempt_at) == wait
    assert (webhook.lease_token, webhook.last_delivered_at) == (None, None)
    assert await world.states(user) == ["pending"]

    world.answer_with(204)
    await world.tick(max(wait, 60))
    webhook = await world.webhook(user)
    assert (webhook.last_failure, webhook.consecutive_failures) == (None, 0)
    assert await world.states(user) == ["delivered"]


@pytest.mark.parametrize("status, reason", [(404, "gone"), (401, "unauthorized")])
async def test_a_webhook_discord_no_longer_knows_is_disabled_at_once(world, status, reason):
    user = await world.user()
    await world.alert(user, 1)
    await world.alert(user, 2, last_seen_at=world.now - timedelta(days=1))
    await world.alert(await world.user(2, webhook=False), 3, last_seen_at=world.now)
    world.answer_with(status)
    await world.tick()

    webhook = await world.webhook(user)
    assert (webhook.status, webhook.disabled_reason) == ("disabled", reason)
    assert webhook.disabled_at == world.now
    assert webhook.credential_ciphertext    # kept, so re-enabling needs no new paste
    # The unlisted alert was not in this batch; it goes too.
    assert await world.states(user) == ["dropped", "dropped"]
    await world.tick()
    assert len(world.posts) == 1


@pytest.mark.parametrize("status", [400, 302, 413])
async def test_three_refusals_in_a_row_disable_the_webhook(world, status):
    user = await world.user()
    world.answer_with(status)
    for number in range(1, 4):
        await world.alert(user, number)
        assert (await world.webhook(user)).status == "active"
        await world.tick(600)
        assert (await world.states(user))[number - 1] == "dropped"
    webhook = await world.webhook(user)
    assert (webhook.status, webhook.disabled_reason) == ("disabled", "rejected")


async def test_a_refusal_drops_only_the_alerts_that_were_in_the_message(world):
    user = await world.user()
    await world.alert(user, 100, type_ids=(621, 587))
    for contract_id in range(1, 12):
        await world.alert(user, contract_id)
    world.answer_with(400)
    await world.tick()
    # The newest ten: contract 100, with both its alerts, and contracts 11 to 3.
    assert await world.states(user) == ["pending"] * 2 + ["dropped"] * 11

    world.answer_with(204)
    await world.tick()
    assert sorted(embed["url"].rsplit("/", 1)[1] for embed in world.embeds) == ["1", "2"]
    assert await world.states(user) == ["delivered"] * 2 + ["dropped"] * 11


async def test_refusals_of_every_webhook_are_our_fault_and_disable_none(world, monkeypatch):
    """A fault in our own payload is refused everywhere; it must not disconnect every user."""
    monkeypatch.setattr(delivery, "MAX_EMBEDS", 1)
    users = [await world.user(n) for n in range(1, 5)]
    for number in range(80):
        await world.alert(users[number % 4], number)
    world.answer_with(400)
    await world.tick()
    assert len(world.posts) == 3
    assert world.pause.is_active()

    for _ in range(120):
        await world.tick()
    webhooks = [await world.webhook(user) for user in users]
    assert [webhook.status for webhook in webhooks] == ["active"] * 4
    # Only the very first refusal could have been the webhook's own fault.
    assert sorted(webhook.consecutive_failures for webhook in webhooks) == [0, 0, 0, 1]
    # One message per pause, not one per webhook and minute.
    assert len(world.posts) <= 3 + 120 / 5

    world.answer_with(204)
    await world.tick(1800)
    assert [(await world.webhook(user)).last_failure for user in users] == [None] * 4
    assert not world.pause.refusals_look_like_our_fault()


async def test_a_webhook_near_its_limit_survives_a_fault_of_ours(world):
    first = await world.user(1, next_attempt_at=world.now - timedelta(hours=1))
    second = await world.user(2, last_failure="rejected", consecutive_failures=2)
    await world.alert(first, 1)
    await world.alert(second, 2)
    world.answer_with(400)
    await world.tick()
    webhook = await world.webhook(second)
    assert (webhook.status, webhook.consecutive_failures) == ("active", 2)
    assert await world.states(second) == ["dropped"]


async def test_a_refused_webhook_is_disabled_while_others_are_accepted(world):
    broken, healthy = await world.user(1), await world.user(2)
    world.answer = lambda request: httpx.Response(400 if "-1-" in request.url.path else 204)
    for number in range(3):
        await world.alert(broken, 10 + number)
        await world.alert(healthy, 20 + number)
        await world.tick(600)
    assert (await world.webhook(broken)).status == "disabled"
    assert await world.states(healthy) == ["delivered"] * 3


async def test_two_timeouts_and_a_refusal_are_not_three_refusals(world):
    user = await world.user()
    await world.alert(user, 1)
    for status in (500, 500, 400, 400):
        world.answer_with(status)
        await world.tick(600)
        await world.alert(user, 100 + len(world.posts))
        assert (await world.webhook(user)).status == "active"
    assert (await world.webhook(user)).consecutive_failures == 2


@pytest.mark.parametrize("stored", ["wrong key", "not a webhook"])
async def test_a_credential_that_cannot_be_read_is_not_sent_or_disabled(world, stored):
    foreign = {
        "wrong key": Fernet(Fernet.generate_key()).encrypt(b"x").decode(),
        "not a webhook": token_cipher.encrypt_token("evil.example/an-esi-refresh-token"),
    }
    user = await world.user(credential_ciphertext=foreign[stored])
    await world.alert(user)
    await world.tick()
    assert world.posts == []
    webhook = await world.webhook(user)
    assert (webhook.status, webhook.last_failure) == ("active", "undecryptable")
    assert await world.states(user) == ["pending"]
    assert not world.pause.is_active()


async def test_one_second_retry_after_does_not_use_up_the_attempts(world):
    """Each webhook is claimed at most once a tick, and a 429 backs off like any failure."""
    user = await world.user()
    await world.alert(user)
    world.answer_with(429, Retry_After="1", X_RateLimit_Scope="user")
    await world.tick()
    assert len(world.posts) == 1
    for _ in range(30):
        await world.tick()
    assert len(world.posts) == 5    # at 0, 1, 3, 7 and 15 minutes
    assert await world.states(user) == ["pending"]


async def test_an_outage_disables_nothing_and_gives_up_after_twelve_attempts(world):
    user = await world.user()
    await world.alert(user)
    world.fail_with(httpx.ReadTimeout("slow"))
    attempts_at = []
    for minute in range(6 * 60):
        before = len(world.posts)
        await world.tick()
        if len(world.posts) > before:
            attempts_at.append(minute)

    assert (await world.webhook(user)).status == "active"
    assert len(attempts_at) == 12
    assert 3.4 * 60 < attempts_at[-1] < 3.6 * 60
    assert await world.states(user) == ["dropped"]


# ---------- crash points ----------

class _Crash(asyncio.CancelledError):
    """What a shutdown looks like: it is not an Exception, so nothing in the run handles it."""


async def _crash_then_recover(world, user):
    with pytest.raises(asyncio.CancelledError):
        await world.tick()
    world.service = world.new_service()    # the process restarts with none of its memory
    await world.tick(30)
    posts_within_the_lease = len(world.posts)
    await world.tick(30)
    assert await world.states(user) == ["delivered"]    # never lost
    return posts_within_the_lease


async def test_a_crash_before_the_claim_commits_changes_nothing(world, monkeypatch):
    user = await world.user()
    await world.alert(user)
    claim_next = delivery.DiscordDeliveryService._claim_next

    async def claim_then_crash(self, *args):
        await claim_next(self, *args)
        raise _Crash

    monkeypatch.setattr(delivery.DiscordDeliveryService, "_claim_next", claim_then_crash)
    with pytest.raises(asyncio.CancelledError):
        await world.tick()
    monkeypatch.undo()
    monkeypatch.setattr(delivery, "AsyncSessionLocal", world.sessions)
    webhook = await world.webhook(user)
    assert webhook.lease_token is None
    assert (await world.notifications(user))[0].discord_attempts == 0


async def test_a_crash_between_the_claim_and_the_post_sends_once(world):
    user = await world.user()
    await world.alert(user)

    def crash(_request):
        world.posts.clear()    # the process died before anything left it
        world.answer_with(204)
        raise _Crash

    world.answer = crash
    assert await _crash_then_recover(world, user) == 0    # the lease holds for 60 s
    assert len(world.posts) == 1
    assert (await world.notifications(user))[0].discord_attempts == 2


async def test_a_crash_after_discord_accepted_sends_twice(world, monkeypatch):
    user = await world.user()
    await world.alert(user)
    record = delivery.DiscordDeliveryService._record
    crashes = iter([_Crash])

    async def record_then_crash(self, *args):
        await record(self, *args)
        for crash in crashes:
            raise crash

    monkeypatch.setattr(delivery.DiscordDeliveryService, "_record", record_then_crash)
    assert await _crash_then_recover(world, user) == 1
    assert len(world.posts) == 2


async def test_a_timeout_after_discord_accepted_sends_twice(world):
    user = await world.user()
    await world.alert(user)
    world.fail_with(httpx.ReadTimeout("the answer was lost"))
    await world.tick()
    world.answer_with(204)
    await world.tick()
    assert len(world.posts) == 2
    assert await world.states(user) == ["delivered"]


async def test_a_failure_while_recording_one_webhook_does_not_stop_the_others(
    world, monkeypatch
):
    first = await world.user(1, next_attempt_at=world.now - timedelta(hours=1))
    second = await world.user(2)
    await world.alert(first, 1)
    await world.alert(second, 2)
    record = delivery.DiscordDeliveryService._record

    async def fail_for_the_first(self, db, claim, result):
        if claim.user_id == first.id:
            raise RuntimeError("simulated recording failure")
        await record(self, db, claim, result)

    monkeypatch.setattr(delivery.DiscordDeliveryService, "_record", fail_for_the_first)
    with capture_logs() as logs:
        await world.tick()
    failures = [entry for entry in logs if entry["event"] == "discord_delivery_webhook_failed"]
    assert [entry["log_level"] for entry in failures] == ["error"]
    assert await world.states(first) == ["pending"]
    assert await world.states(second) == ["delivered"]


@pytest.mark.parametrize(
    "deadlocks, attempts, state", [(1, 2, "delivered"), (5, 2, "pending")],
    ids=["one deadlock", "deadlocks every time"],
)
async def test_recording_is_retried_once_after_a_deadlock_without_sending_again(
    world, monkeypatch, deadlocks, attempts, state
):
    user = await world.user()
    await world.alert(user)
    record = delivery.DiscordDeliveryService._record
    calls = []

    async def record_or_deadlock(self, db, claim, result):
        calls.append(claim)
        await record(self, db, claim, result)
        if len(calls) <= deadlocks:
            await db.execute(text("DO $$ BEGIN RAISE deadlock_detected; END $$"))

    monkeypatch.setattr(delivery.DiscordDeliveryService, "_record", record_or_deadlock)
    await world.tick()
    assert (len(calls), len(world.posts)) == (attempts, 1)
    assert await world.states(user) == [state]


# ---------- changes while a send is in progress ----------

@pytest.mark.parametrize(
    "status, state", [(404, "pending"), (400, "pending"), (500, "pending"), (204, "delivered")]
)
async def test_a_late_answer_for_a_replaced_webhook(world, status, state):
    user = await world.user()
    await world.alert(user)
    replacement = token_cipher.encrypt_token("300000000000000003/NEW-fake-token-" + "z" * 40)

    async def replace_then_answer(_request):
        async with world.sessions.begin() as db:
            await discord_webhook_service._store_webhook(
                db, user.id, user.owner_hash, replacement, "0003",
                delivery.SendResult(delivery.SendOutcome.DELIVERED),
            )
        # The save uses the real clock, which this test's clock has already overtaken.
        await world.set_webhook(user, next_attempt_at=world.now + timedelta(seconds=1))
        return httpx.Response(status)

    world.answer = replace_then_answer
    await world.tick()
    webhook = await world.webhook(user)
    assert (webhook.status, webhook.last_failure, webhook.id_hint) == ("active", None, "0003")
    assert webhook.consecutive_failures == 0
    assert await world.states(user) == [state]

    if state == "pending":
        world.answer_with(204)
        await world.tick()
        assert "/300000000000000003/" in world.posts[-1].url.path
        assert await world.states(user) == ["delivered"]


async def test_a_404_waits_for_a_replacement_that_is_being_saved(world):
    """Without the row lock it would read the old webhook, then disable the new one."""
    user = await world.user()
    await world.alert(user)
    async with world.sessions.begin() as db:
        claim = await world.service._claim_next(db, world.now)
    replacement = token_cipher.encrypt_token("300000000000000003/NEW-fake-token-" + "z" * 40)

    async def record():
        async with world.sessions.begin() as db:
            gone = delivery.SendResult(delivery.SendOutcome.GONE)
            await world.service._record(db, claim, gone)

    async with world.sessions() as saving:
        await discord_webhook_service._store_webhook(
            saving, user.id, user.owner_hash, replacement, "0003",
            delivery.SendResult(delivery.SendOutcome.DELIVERED),
        )
        recording = asyncio.create_task(record())
        await wait_until_blocked(world.sessions)
        await saving.commit()
    await asyncio.wait_for(recording, 10)
    webhook = await world.webhook(user)
    assert (webhook.id_hint, webhook.status, webhook.last_failure) == ("0003", "active", None)
    assert await world.states(user) == ["pending"]


async def test_a_webhook_removed_while_sending_stays_removed(world):
    user = await world.user()
    await world.alert(user)

    async def remove_then_answer(_request):
        async with world.sessions.begin() as db:
            await discord_webhook_service.delete_webhook(db, user.id)
        return httpx.Response(500)

    world.answer = remove_then_answer
    await world.tick()
    assert await world.webhook(user) is None
    assert await world.states(user) == ["dropped"]


async def test_two_runners_claim_different_webhooks(world):
    users = [await world.user(1), await world.user(2)]
    for number, user in enumerate(users, 1):
        await world.alert(user, number)
    async with world.sessions() as one, world.sessions() as two, world.sessions() as three:
        first = await world.service._claim_next(one, world.now)
        second = await world.service._claim_next(two, world.now)
        assert {first.user_id, second.user_id} == {user.id for user in users}
        assert await world.service._claim_next(three, world.now) is None
        # Once committed, the lease keeps other runners away without a lock.
        await one.commit()
        await two.commit()
        assert await world.service._claim_next(three, world.now) is None


async def test_a_contract_delisted_between_choosing_and_reading_sends_nothing(
    world, monkeypatch
):
    """Ingestion can commit between the claim's two queries; an empty digest must not go out."""
    user = await world.user()
    bystander = await world.user(2, webhook=False)
    stamp = datetime.now(timezone.utc)
    await world.alert(user, 1, last_seen_at=stamp)
    await world.alert(bystander, 2, queued=False, last_seen_at=stamp)
    sendable_alerts = delivery._sendable_alerts
    monkeypatch.setattr(
        delivery, "_sendable_alerts",
        lambda user_id: sendable_alerts(user_id).where(false() if user_id == user.id else true()),
    )
    after = await world.user(3)
    await world.alert(after, 3, last_seen_at=stamp)
    await world.tick()
    assert await world.states(user) == ["pending"]
    # The other webhooks do not have to wait for the next tick.
    assert await world.states(after) == ["delivered"]
    assert len(world.posts) == 1

    monkeypatch.setattr(delivery, "_sendable_alerts", sendable_alerts)
    await world.tick()
    assert await world.states(user) == ["delivered"]


async def test_no_connection_is_held_while_sending(world):
    user = await world.user()
    await world.alert(user)
    pool = world.sessions.kw["bind"].pool
    held = []

    def answer(_request):
        held.append(pool.checkedout())
        return httpx.Response(204)

    world.answer = answer
    await world.tick()
    assert held == [0]


# ---------- tidying the queue ----------

async def test_an_unlisted_contract_waits_and_is_sent_if_it_returns(world):
    user = await world.user()
    bystander = await world.user(2, webhook=False)
    stamp = datetime.now(timezone.utc)
    await world.alert(user, 1, last_seen_at=stamp - timedelta(hours=1))
    await world.alert(bystander, 2, queued=False, last_seen_at=stamp)
    due = (await world.webhook(user)).next_attempt_at
    await world.tick()
    assert world.posts == []
    assert await world.states(user) == ["pending"]
    webhook = await world.webhook(user)
    assert (webhook.lease_token, webhook.next_attempt_at) == (None, due)    # never even claimed
    assert (await world.notifications(user))[0].discord_attempts == 0

    await world.set_contract(1, last_seen_at=stamp)
    await world.tick()
    assert await world.states(user) == ["delivered"]


async def test_an_unlisted_contract_is_left_out_of_a_message_about_listed_ones(world):
    user = await world.user()
    stamp = datetime.now(timezone.utc)
    await world.alert(user, 1, last_seen_at=stamp - timedelta(hours=1))
    await world.alert(user, 2, last_seen_at=stamp)
    await world.tick()
    assert [embed["url"].rsplit("/", 1)[1] for embed in world.embeds] == ["2"]
    assert [
        (note.discord_state, note.discord_attempts) for note in await world.notifications(user)
    ] == [("pending", 0), ("delivered", 1)]


async def test_an_unlisted_contract_is_given_up_after_a_day(world):
    user = await world.user()
    bystander = await world.user(2, webhook=False)
    stamp = datetime.now(timezone.utc)
    await world.alert(user, 1, last_seen_at=stamp - timedelta(hours=1))
    await world.alert(bystander, 2, queued=False, last_seen_at=stamp)
    await world.tick(24 * 3600 - 60)
    assert await world.states(user) == ["pending"]
    await world.tick()
    assert await world.states(user) == ["dropped"]
    assert world.posts == []


async def test_an_expired_contract_is_dropped(world):
    user = await world.user()
    await world.alert(user, 1, date_expired=datetime.now(timezone.utc) - timedelta(seconds=1))
    await world.tick()
    assert await world.states(user) == ["dropped"]
    assert world.posts == []


@pytest.mark.parametrize("why", ["no webhook", "disabled webhook", "alerts off"])
async def test_a_queue_nobody_wants_is_emptied(world, why):
    user = await world.user(webhook=why != "no webhook")
    if why == "disabled webhook":
        await world.set_webhook(user, status="disabled", disabled_reason="gone")
    if why == "alerts off":
        async with world.sessions.begin() as db:
            await db.execute(update(User).values(watchlist_alerts_enabled=False))
    await world.alert(user, 1)
    await world.alert(user, 2, queued=False)
    await world.tick()
    assert await world.states(user) == ["dropped", None]
    assert world.posts == []


async def test_an_idle_tick_runs_one_query(world):
    from sqlalchemy import event

    user = await world.user()
    await world.alert(user, 1, queued=False)
    statements = []
    engine = world.sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    await world.tick()
    assert len(statements) == 1
    assert "'pending'" in statements[0]    # a literal, so the partial index can be used


# ---------- a webhook left behind by a previous owner ----------

async def test_a_previous_owners_webhook_is_deleted_and_never_used(world):
    """Login normally deletes it. After a rollback, an older release may have handled the login."""
    sold, kept = await world.user(1), await world.user(2)
    await world.alert(sold, 1)
    await world.alert(kept, 2)
    await world.transfer(sold)
    await world.tick()
    assert ["-2-" in post.url.path for post in world.posts] == [True]
    assert await world.webhook(sold) is None
    assert await world.states(sold) == ["dropped"]
    assert await world.states(kept) == ["delivered"]


async def test_a_character_sold_after_the_tidy_up_is_not_claimed(world):
    user = await world.user()
    await world.alert(user)
    await world.transfer(user)
    async with world.sessions() as db:
        assert await world.service._claim_next(db, world.now) is None


# ---------- pausing and the time budget ----------

async def test_three_different_failing_webhooks_pause_delivery(world):
    users = [await world.user(n) for n in range(1, 5)]
    for number, user in enumerate(users, 1):
        await world.alert(user, number)
    world.answer_with(500)
    await world.tick()
    assert len(world.posts) == 3    # the fourth was not tried

    world.answer_with(204)
    await world.tick(240)
    assert len(world.posts) == 3
    await world.tick(60)
    assert len(world.posts) == 7
    assert [await world.states(user) for user in users] == [["delivered"]] * 4


async def _fail_around(world, third: dict, third_status: int = 500, **headers):
    """Four webhooks in one tick: two fail, the third is special, the fourth fails."""
    start = world.now - timedelta(hours=1)
    for number in range(1, 5):
        fields = third if number == 3 else {}
        due = start + timedelta(minutes=number)
        await world.alert(await world.user(number, next_attempt_at=due, **fields), number)
    world.answer = lambda request: httpx.Response(
        third_status if "-3-" in request.url.path else 500, headers=headers
    )
    await world.tick()


@pytest.mark.parametrize(
    "status, headers", [(204, {}), (404, {}), (400, {}), (429, {"X-RateLimit-Scope": "user"})]
)
async def test_an_answer_from_discord_breaks_a_run_of_failures(world, status, headers):
    await _fail_around(world, {}, status, **headers)
    assert len(world.posts) == 4
    assert not world.pause.is_active()


async def test_an_unreadable_webhook_does_not_break_a_run_of_failures(world):
    """Nothing was sent, so it says nothing about whether Discord answers."""
    await _fail_around(world, {"credential_ciphertext": "unreadable"})
    assert len(world.posts) == 3
    assert world.pause.is_active()


async def test_one_broken_webhook_does_not_pause_the_rest(world):
    broken, healthy = await world.user(1), await world.user(2)
    await world.alert(broken, 1)
    world.answer = lambda request: httpx.Response(403 if "-1-" in request.url.path else 204)
    for _ in range(4):
        await world.tick(1800)
    assert (await world.webhook(broken)).consecutive_failures == 4
    await world.alert(healthy, 2)
    await world.tick()
    assert await world.states(healthy) == ["delivered"]


@pytest.mark.parametrize("scope, posts", [("user", 2), ("global", 1), (None, 1)])
async def test_a_global_limit_stops_the_tick_at_once(world, scope, posts):
    for number in (1, 2):
        await world.alert(await world.user(number), number)
    scoped = {} if scope is None else {"X_RateLimit_Scope": scope}
    world.answer_with(429, Retry_After="90", **scoped)
    await world.tick()
    assert len(world.posts) == posts
    assert world.pause.is_active() is (scope != "user")


async def test_a_paused_tick_still_tidies_the_queue(world):
    user = await world.user()
    await world.alert(user, 1, created_at=world.now - timedelta(hours=25))
    await world.alert(user, 2)
    world.pause.pause_for(600)
    await world.tick()
    assert await world.states(user) == ["dropped", "pending"]
    assert world.posts == []


async def test_a_tick_stops_claiming_once_its_budget_is_spent(world):
    for number in range(1, 5):
        await world.alert(await world.user(number), number)

    def slow(_request):
        world.elapsed += 20
        return httpx.Response(204)

    world.answer = slow
    await world.tick()
    assert len(world.posts) == 3    # started at 0, 20 and 40 s; not at 60


# ---------- the job boundary ----------

async def test_a_broken_database_is_logged_and_not_raised(world, monkeypatch):
    def broken():
        raise RuntimeError("simulated connection failure")

    monkeypatch.setattr(delivery, "AsyncSessionLocal", broken)
    with capture_logs() as logs:
        await world.tick()
    assert [entry["log_level"] for entry in logs] == ["error", "error"]
    assert logs[0]["event"] == "discord_delivery_failed"
    assert (logs[1]["success"], logs[1]["error_message"]) == (
        False, "simulated connection failure",
    )


async def test_a_claim_does_not_show_its_secrets():
    claim = delivery.Claim(
        webhook_id=1, user_id=1, lease_token=uuid.uuid4(), tick_started_at=datetime.now(),
        ciphertext="ciphertext-value", rows=(),
    )
    assert "ciphertext-value" not in repr(claim)
