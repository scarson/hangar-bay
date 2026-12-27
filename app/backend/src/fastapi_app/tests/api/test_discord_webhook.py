# ABOUTME: HTTP tests for /me/discord-webhook, with real commits and with Discord replaced by httpx_mock.
# ABOUTME: Covers secrecy of the URL, limits, error statuses, and changes made while a test message is in flight.
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select, update

import fastapi_app.db as app_db
import fastapi_app.services.discord_webhook_service as service
from fastapi_app.core import session as sess
from fastapi_app.core import token_cipher
from fastapi_app.core.config import settings
from fastapi_app.main import app
from fastapi_app.models import DiscordWebhook, Notification, User
from fastapi_app.schemas.account import DiscordWebhookUpdate
from fastapi_app.services.discord_pause import DiscordPause
from fastapi_app.tests.db_locks import wait_until_blocked
from fastapi_app.tests.discord_fakes import (
    FAKE_TOKEN,
    FAKE_WEBHOOK_ID,
    OTHER_TOKEN,
    OTHER_WEBHOOK_ID,
    webhook_url,
)
from fastapi_app.tests.fake_redis import FakeRedis

pytestmark = pytest.mark.asyncio

PATH = "/me/discord-webhook"
OTHER_URL = webhook_url(OTHER_WEBHOOK_ID, OTHER_TOKEN)
NOT_CONFIGURED = {
    "available": True,
    "state": "not_configured",
    "id_hint": None,
    "disabled_reason": None,
    "failing": False,
    "last_delivered_at": None,
    "created_at": None,
}


class Api:
    """The app over HTTP, plus direct access to the committed database state."""

    def __init__(self, http: httpx.AsyncClient, sessions, redis: FakeRedis):
        self.http = http
        self.sessions = sessions
        self.redis = redis

    async def login(self, character_id: int = 91000001) -> User:
        async with self.sessions.begin() as db:
            user = User(
                character_id=character_id, character_name="Pilot", owner_hash=f"OWN{character_id}"
            )
            db.add(user)
        await self.act_as(user)
        return user

    async def act_as(self, user: User) -> None:
        sid = await sess.create_session(
            self.redis, user_id=user.id, character_id=user.character_id,
            character_name=user.character_name, owner_hash=user.owner_hash,
        )
        self.http.cookies.set(settings.SESSION_COOKIE_NAME, sid)

    async def webhook(self, user: User) -> DiscordWebhook | None:
        async with self.sessions() as db:
            return await db.scalar(select(DiscordWebhook).where(DiscordWebhook.user_id == user.id))

    async def store_webhook(self, user: User, **fields) -> None:
        stored = f"{FAKE_WEBHOOK_ID}/{FAKE_TOKEN}"
        async with self.sessions.begin() as db:
            db.add(
                DiscordWebhook(
                    **{
                        "user_id": user.id,
                        "owner_hash": user.owner_hash,
                        "credential_ciphertext": token_cipher.encrypt_token(stored),
                        "id_hint": FAKE_WEBHOOK_ID[-4:],
                    } | fields
                )
            )

    async def queue(self, user: User, *states) -> None:
        async with self.sessions.begin() as db:
            for number, state in enumerate(states):
                db.add(
                    Notification(
                        user_id=user.id, type="watchlist_match", message="m",
                        contract_id=number, watch_type_id=1, discord_state=state,
                    )
                )

    async def queue_states(self, user: User) -> list[str | None]:
        async with self.sessions() as db:
            rows = select(Notification.discord_state).where(Notification.user_id == user.id)
            return list(await db.scalars(rows.order_by(Notification.contract_id)))


@pytest_asyncio.fixture
async def api(committed_sessions, httpx_mock, monkeypatch):
    """httpx_mock patches httpx's network transport, so nothing here can reach Discord."""
    monkeypatch.setattr(settings, "DISCORD_DELIVERY_ENABLED", True)
    monkeypatch.setattr(settings, "TOKEN_CIPHER_KEYS", SecretStr(Fernet.generate_key().decode()))
    monkeypatch.setattr(app_db, "AsyncSessionLocal", committed_sessions)    # the real get_db
    redis = FakeRedis()
    monkeypatch.setattr(app.state, "redis", redis, raising=False)
    monkeypatch.setattr(app.state, "discord_pause", DiscordPause())
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield Api(http, committed_sessions, redis)


# ---------- access ----------

@pytest.mark.parametrize(
    "method, path", [("GET", ""), ("PUT", ""), ("POST", "/test"), ("DELETE", "")]
)
async def test_every_route_needs_a_session(api, method, path):
    body = {"json": {"url": webhook_url()}} if method == "PUT" else {}
    response = await api.http.request(method, PATH + path, **body)
    assert response.status_code == 401


async def test_one_users_calls_never_touch_anothers_webhook(api, httpx_mock):
    httpx_mock.add_response(status_code=204)
    alice = await api.login(91000001)
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 200
    await api.queue(alice, "pending")
    before = (await api.webhook(alice)).credential_ciphertext

    await api.login(91000002)
    assert (await api.http.get(PATH)).json() == NOT_CONFIGURED
    assert (await api.http.post(PATH + "/test")).status_code == 404
    assert (await api.http.delete(PATH)).status_code == 204
    assert (await api.webhook(alice)).credential_ciphertext == before
    assert await api.queue_states(alice) == ["pending"]


# ---------- saving ----------

async def test_saving_sends_a_test_message_and_stores_only_ciphertext(api, httpx_mock):
    httpx_mock.add_response(status_code=200, json={"id": "1"})
    user = await api.login()
    response = await api.http.put(PATH, json={"url": webhook_url(host="ptb.discord.com")})

    assert response.status_code == 200
    body = response.json()
    assert body.pop("created_at") is not None
    assert body == {
        "available": True, "state": "active", "id_hint": "0001", "disabled_reason": None,
        "failing": False, "last_delivered_at": None,
    }
    assert (await api.http.get(PATH)).json() == response.json()

    [request] = httpx_mock.get_requests()
    assert request.url.host == "discord.com"
    assert "Hangar Bay is connected" in request.content.decode()

    stored = await api.webhook(user)
    assert FAKE_TOKEN not in stored.credential_ciphertext
    assert stored.owner_hash == user.owner_hash
    decrypted = token_cipher.decrypt_token(stored.credential_ciphertext)
    assert decrypted == f"{FAKE_WEBHOOK_ID}/{FAKE_TOKEN}"


async def test_replacing_a_webhook_starts_it_afresh_and_keeps_the_queue(api, httpx_mock):
    httpx_mock.add_response(status_code=204)
    user = await api.login()
    past = datetime(2026, 1, 1, tzinfo=timezone.utc)
    await api.store_webhook(
        user, owner_hash="PREVIOUS-OWNER",
        status="disabled", disabled_reason="gone", disabled_at=past, last_failure="gone",
        consecutive_failures=4, last_delivered_at=past, created_at=past,
        lease_token="00000000-0000-0000-0000-000000000001", lease_expires_at=past,
        next_attempt_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    await api.queue(user, "pending", None)
    assert (await api.http.put(PATH, json={"url": OTHER_URL})).status_code == 200

    webhook = await api.webhook(user)
    assert webhook.id_hint == OTHER_WEBHOOK_ID[-4:]
    assert webhook.owner_hash == user.owner_hash
    assert webhook.status == "active"
    assert webhook.consecutive_failures == 0
    assert webhook.next_attempt_at <= datetime.now(timezone.utc)
    assert webhook.created_at > past
    for column in (
        "disabled_reason", "disabled_at", "last_failure", "last_delivered_at", "lease_token",
        "lease_expires_at",
    ):
        assert getattr(webhook, column) is None, column
    # Nothing is ever queued by saving, so old notifications cannot flood the channel.
    assert await api.queue_states(user) == ["pending", None]


@pytest.mark.parametrize(
    "url, detail",
    [
        (webhook_url(host="evil.example"), "That isn't a Discord webhook URL."),
        (
            webhook_url(suffix="?thread_id=1"),
            "Remove everything from the ? onwards. Threads aren't supported.",
        ),
    ],
)
async def test_a_refused_url_is_a_400_and_nothing_is_contacted(api, httpx_mock, url, detail):
    await api.login()
    response = await api.http.put(PATH, json={"url": url})
    assert (response.status_code, response.json()) == (400, {"detail": detail})
    assert httpx_mock.get_requests() == []


FAILURES = [
    ({"status_code": 404}, 400),
    ({"status_code": 401}, 400),
    ({"status_code": 400}, 400),
    ({"status_code": 302, "headers": {"Location": "http://127.0.0.1/"}}, 400),
    ({"status_code": 403}, 502),
    ({"status_code": 429, "headers": {"X-RateLimit-Scope": "user", "Retry-After": "5"}}, 502),
    ({"status_code": 500}, 502),
]


@pytest.mark.parametrize("discord, expected", FAILURES)
async def test_a_failed_save_leaves_the_previous_webhook_working(
    api, httpx_mock, discord, expected
):
    httpx_mock.add_response(**discord)
    user = await api.login()
    await api.store_webhook(user)
    before = await api.webhook(user)
    response = await api.http.put(PATH, json={"url": OTHER_URL})

    assert response.status_code == expected
    assert "Nothing was saved" in response.json()["detail"]
    after = await api.webhook(user)
    assert (after.credential_ciphertext, after.status, after.last_failure) == (
        before.credential_ciphertext, "active", None,
    )


async def test_a_timeout_is_a_502(api, httpx_mock):
    httpx_mock.add_exception(httpx.ReadTimeout("slow"))
    await api.login()
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 502


@pytest.mark.parametrize("keys", ["", "not-a-fernet-key"])
async def test_saving_without_a_working_cipher_is_a_503_before_anything_is_sent(
    api, httpx_mock, monkeypatch, keys
):
    """Otherwise the channel would be told it is connected and nothing would be saved."""
    monkeypatch.setattr(settings, "TOKEN_CIPHER_KEYS", SecretStr(keys))
    user = await api.login()
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 503
    assert httpx_mock.get_requests() == []
    assert await api.webhook(user) is None


# ---------- the URL never comes back ----------

@pytest.mark.parametrize(
    "request_body",
    [
        {"json": {"uri": webhook_url()}},
        {"json": {"url": [webhook_url()]}},
        {"json": {"url": {"nested": webhook_url()}}},
        {"json": {webhook_url(): "x"}},
        {"json": webhook_url()},
        {"json": [webhook_url()]},
        {"content": '{"url": "' + webhook_url(), "headers": {"content-type": "application/json"}},
        {"content": webhook_url(), "headers": {"content-type": "text/plain"}},
        {"data": {"url": webhook_url()}},
    ],
    ids=[
        "wrong field", "list", "object", "url as key", "bare string", "array", "malformed json",
        "plain text", "form",
    ],
)
async def test_a_malformed_body_is_refused_without_an_echo(api, caplog, capsys, request_body):
    await api.login()
    with caplog.at_level("DEBUG"):
        response = await api.http.put(PATH, **request_body)
    assert response.status_code == 422
    for error in response.json()["detail"]:
        assert set(error) == {"type", "loc", "msg"}
    captured = capsys.readouterr()
    for text in (response.text, caplog.text, captured.out, captured.err):
        assert FAKE_TOKEN not in text


async def test_other_routes_keep_the_ordinary_422_body(api):
    await api.login()
    response = await api.http.put("/me/notification-settings", json={"wrong": 1})
    assert "input" in response.json()["detail"][0]


@pytest.mark.parametrize("discord, _expected", [({"status_code": 204}, 200), *FAILURES])
async def test_no_response_to_any_route_contains_the_token(api, httpx_mock, discord, _expected):
    httpx_mock.add_response(**discord, is_reusable=True)
    await api.login()
    responses = [
        await api.http.put(PATH, json={"url": webhook_url()}),
        await api.http.get(PATH),
        await api.http.post(PATH + "/test"),
        await api.http.delete(PATH),
        await api.http.put(PATH, json={"url": webhook_url(suffix="?x=1")}),
    ]
    for response in responses:
        assert FAKE_TOKEN not in response.text + str(response.headers)
        assert FAKE_WEBHOOK_ID not in response.text


async def test_an_unexpected_error_reveals_nothing(api, httpx_mock, monkeypatch, capsys, caplog):
    """The catch-all handler logs str(exc) and the traceback, so the exception must be clean."""
    httpx_mock.add_response(status_code=204)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(service, "_store_webhook", broken)
    await api.login()
    response = await api.http.put(PATH, json={"url": webhook_url()})
    assert response.status_code == 500
    captured = capsys.readouterr()
    logged = captured.out + captured.err + caplog.text
    assert "simulated failure" in logged    # guard: it was logged
    assert FAKE_TOKEN not in logged + response.text


# ---------- limits, pause, feature flag ----------

async def test_the_sixth_test_post_in_ten_minutes_is_refused_without_contacting_discord(
    api, httpx_mock
):
    httpx_mock.add_response(status_code=204, is_reusable=True)
    user = await api.login()
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 200
    for _ in range(3):
        assert (await api.http.post(PATH + "/test")).status_code == 200
    # Deleting the webhook does not reset the count.
    assert (await api.http.delete(PATH)).status_code == 204
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 200

    assert (await api.http.post(PATH + "/test")).status_code == 429
    assert (await api.http.put(PATH, json={"url": OTHER_URL})).status_code == 429
    assert len(httpx_mock.get_requests()) == 5
    assert api.redis.ttl_for(service.user_test_post_key(user.id)) == 600


async def test_failed_posts_count_too(api, httpx_mock):
    httpx_mock.add_response(status_code=404, is_reusable=True)
    await api.login()
    statuses = [
        (await api.http.put(PATH, json={"url": webhook_url()})).status_code for _ in range(6)
    ]
    assert statuses == [400] * 5 + [429]


async def test_all_users_share_a_second_limit(api, httpx_mock, monkeypatch):
    assert (service.USER_TEST_POSTS, service.SHARED_TEST_POSTS) == (5, 60)
    monkeypatch.setattr(service, "USER_TEST_POSTS", 1)
    monkeypatch.setattr(service, "SHARED_TEST_POSTS", 2)
    httpx_mock.add_response(status_code=204, is_reusable=True)
    statuses = []
    for character_id, posts in ((91000001, 3), (91000002, 1), (91000003, 1)):
        await api.login(character_id)
        for _ in range(posts):
            response = await api.http.put(PATH, json={"url": webhook_url()})
            statuses.append(response.status_code)
    # The first user's two refused posts did not use up the shared allowance.
    assert statuses == [200, 429, 429, 200, 429]


async def test_a_counter_that_lost_its_expiry_regains_one(api, httpx_mock):
    """A crash between INCR and EXPIRE must not lock the user out for good."""
    httpx_mock.add_response(status_code=204)
    user = await api.login()
    await api.redis.set(service.user_test_post_key(user.id), "1")
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 200
    assert api.redis.ttl_for(service.user_test_post_key(user.id)) == 600


async def test_refused_posts_do_not_extend_the_window(api, httpx_mock):
    now = {"t": 1000.0}
    api.redis._clock = lambda: now["t"]
    httpx_mock.add_response(status_code=204, is_reusable=True)
    await api.login()
    for _ in range(5):
        await api.http.put(PATH, json={"url": webhook_url()})
    now["t"] += 599
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 429
    now["t"] += 1
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 200


async def test_reading_and_removing_work_while_the_feature_is_off(api, httpx_mock, monkeypatch):
    user = await api.login()
    await api.store_webhook(user)
    monkeypatch.setattr(settings, "DISCORD_DELIVERY_ENABLED", False)

    status = (await api.http.get(PATH)).json()
    assert (status["available"], status["state"]) == (False, "active")
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 503
    assert (await api.http.post(PATH + "/test")).status_code == 503
    assert (await api.http.delete(PATH)).status_code == 204
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("keys", ["", " , ", "not-a-fernet-key"])
async def test_without_a_working_cipher_the_feature_is_unavailable_but_can_be_removed(
    api, monkeypatch, keys
):
    """Otherwise the page offers a form on which every save fails."""
    user = await api.login()
    monkeypatch.setattr(settings, "TOKEN_CIPHER_KEYS", SecretStr(keys))
    assert (await api.http.get(PATH)).json() == NOT_CONFIGURED | {"available": False}

    monkeypatch.setattr(settings, "TOKEN_CIPHER_KEYS", SecretStr(Fernet.generate_key().decode()))
    await api.store_webhook(user)
    monkeypatch.setattr(settings, "TOKEN_CIPHER_KEYS", SecretStr(keys))
    status = (await api.http.get(PATH)).json()
    assert (status["available"], status["state"]) == (False, "active")
    assert (await api.http.post(PATH + "/test")).status_code == 503
    assert (await api.http.delete(PATH)).status_code == 204
    assert await api.webhook(user) is None


async def test_the_feature_is_off_by_default():
    fields = type(settings).model_fields
    assert fields["DISCORD_DELIVERY_ENABLED"].default is False
    assert fields["DISCORD_DELIVERY_INTERVAL_SECONDS"].default == 60


async def test_nothing_is_sent_while_delivery_is_paused(api, httpx_mock):
    user = await api.login()
    await api.store_webhook(user)
    app.state.discord_pause.pause_for(60)
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 503
    assert (await api.http.post(PATH + "/test")).status_code == 503
    assert httpx_mock.get_requests() == []
    # A refusal of ours does not use up the user's allowance.
    assert await api.redis.get(service.user_test_post_key(user.id)) is None


async def test_a_global_limit_pauses_delivery_but_other_failures_do_not(api, httpx_mock):
    for number in range(4):
        httpx_mock.add_response(status_code=403)
        await api.login(91000001 + number)
        await api.http.put(PATH, json={"url": webhook_url()})
    assert not app.state.discord_pause.is_active()

    httpx_mock.add_response(status_code=429, headers={"Retry-After": "30"})
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 502
    assert app.state.discord_pause.is_active()


@pytest.mark.parametrize("method, path", [("PUT", ""), ("POST", "/test")])
async def test_a_test_post_cannot_pause_delivery_for_more_than_an_hour(
    api, httpx_mock, method, path
):
    now = {"t": 0.0}
    app.state.discord_pause = DiscordPause(lambda: now["t"])
    httpx_mock.add_response(status_code=429, headers={"Retry-After": "86400"})
    await api.store_webhook(await api.login())
    body = {"json": {"url": OTHER_URL}} if method == "PUT" else {}
    assert (await api.http.request(method, PATH + path, **body)).status_code == 502
    now["t"] = 3599
    assert app.state.discord_pause.is_active()
    now["t"] = 3600
    assert not app.state.discord_pause.is_active()


# ---------- testing a saved webhook ----------

async def test_a_successful_test_re_enables_a_disabled_webhook(api, httpx_mock):
    httpx_mock.add_response(status_code=204)
    user = await api.login()
    await api.store_webhook(
        user, status="disabled", disabled_reason="rejected", last_failure="rejected",
        disabled_at=datetime.now(timezone.utc), consecutive_failures=3,
        next_attempt_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    await api.queue(user, None)
    response = await api.http.post(PATH + "/test")

    assert response.status_code == 200
    assert (response.json()["state"], response.json()["failing"]) == ("active", False)
    webhook = await api.webhook(user)
    assert (webhook.disabled_at, webhook.consecutive_failures) == (None, 0)
    assert webhook.next_attempt_at <= datetime.now(timezone.utc)
    # Matches made while it was disabled stay in the app only.
    assert await api.queue_states(user) == [None]


@pytest.mark.parametrize("status, reason", [(404, "gone"), (401, "unauthorized")])
async def test_a_webhook_discord_no_longer_knows_is_disabled(api, httpx_mock, status, reason):
    httpx_mock.add_response(status_code=status)
    user = await api.login()
    await api.store_webhook(user)
    await api.queue(user, "pending", "delivered", None)
    assert (await api.http.post(PATH + "/test")).status_code == 400

    body = (await api.http.get(PATH)).json()
    assert (body["state"], body["disabled_reason"]) == ("disabled", reason)
    assert await api.queue_states(user) == ["dropped", "delivered", None]


@pytest.mark.parametrize("status, expected", [(400, 400), (403, 502), (500, 502)])
async def test_other_test_failures_change_nothing(api, httpx_mock, status, expected):
    httpx_mock.add_response(status_code=status)
    user = await api.login()
    await api.store_webhook(user)
    await api.queue(user, "pending")
    assert (await api.http.post(PATH + "/test")).status_code == expected
    webhook = await api.webhook(user)
    assert (webhook.status, webhook.last_failure) == ("active", None)
    assert await api.queue_states(user) == ["pending"]


async def test_a_stored_value_that_cannot_be_decrypted_is_a_503(api, httpx_mock, monkeypatch):
    user = await api.login()
    await api.store_webhook(user)
    monkeypatch.setattr(settings, "TOKEN_CIPHER_KEYS", SecretStr(Fernet.generate_key().decode()))
    assert (await api.http.post(PATH + "/test")).status_code == 503
    assert httpx_mock.get_requests() == []
    assert (await api.webhook(user)).status == "active"


# ---------- while the test message is in flight ----------

async def test_no_database_connection_is_held_while_discord_answers(api, httpx_mock):
    engine = api.sessions.kw["bind"]
    held = []

    def answer(_request):
        held.append(engine.pool.checkedout())
        return httpx.Response(204)

    httpx_mock.add_callback(answer, is_reusable=True)
    await api.login()
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 200
    assert (await api.http.post(PATH + "/test")).status_code == 200
    assert held == [0, 0]


@pytest.mark.parametrize("status", [404, 204])
async def test_a_late_answer_about_a_replaced_webhook_changes_nothing(api, httpx_mock, status):
    user = await api.login()
    await api.store_webhook(user, last_failure="unavailable", consecutive_failures=2)
    await api.queue(user, "pending")
    replacement = token_cipher.encrypt_token(f"{OTHER_WEBHOOK_ID}/{OTHER_TOKEN}")

    async def replace_then_answer(_request):
        async with api.sessions.begin() as db:
            await db.execute(update(DiscordWebhook).values(credential_ciphertext=replacement))
        return httpx.Response(status)

    httpx_mock.add_callback(replace_then_answer)
    response = await api.http.post(PATH + "/test")
    assert (response.status_code, response.json()["state"]) == (200, "active")
    webhook = await api.webhook(user)
    assert (webhook.status, webhook.consecutive_failures) == ("active", 2)
    assert await api.queue_states(user) == ["pending"]


async def test_a_404_waits_for_a_replacement_that_is_being_saved(api, httpx_mock):
    """Without the row lock it would read the old webhook, then disable the new one."""
    user = await api.login()
    await api.store_webhook(user)
    replacement = token_cipher.encrypt_token(f"{OTHER_WEBHOOK_ID}/{OTHER_TOKEN}")
    async with api.sessions() as saving:

        async def replace_then_answer(_request):
            await saving.execute(update(DiscordWebhook).values(credential_ciphertext=replacement))
            return httpx.Response(404)

        httpx_mock.add_callback(replace_then_answer)
        testing = asyncio.create_task(api.http.post(PATH + "/test"))
        await wait_until_blocked(api.sessions)
        await saving.commit()
    response = await asyncio.wait_for(testing, 10)
    assert (response.status_code, response.json()["state"]) == (200, "active")
    assert (await api.webhook(user)).status == "active"


async def test_disabling_ends_the_lease_of_a_delivery_in_progress(api, httpx_mock):
    """The delivery's own late answer must then change nothing about the webhook."""
    httpx_mock.add_response(status_code=404)
    user = await api.login()
    await api.store_webhook(
        user, lease_token="00000000-0000-0000-0000-000000000001",
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    assert (await api.http.post(PATH + "/test")).status_code == 400
    webhook = await api.webhook(user)
    assert webhook.status == "disabled"
    assert (webhook.lease_token, webhook.lease_expires_at) == (None, None)


@pytest.mark.parametrize("method, path", [("PUT", ""), ("POST", "/test")])
async def test_an_exhausted_allowance_after_a_test_post_delays_the_first_delivery(
    api, httpx_mock, method, path
):
    httpx_mock.add_response(
        status_code=200,
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "300"},
    )
    user = await api.login()
    await api.store_webhook(user)
    body = {"json": {"url": OTHER_URL}} if method == "PUT" else {}
    started = datetime.now(timezone.utc)
    assert (await api.http.request(method, PATH + path, **body)).status_code == 200
    wait = (await api.webhook(user)).next_attempt_at - started
    assert timedelta(seconds=300) <= wait < timedelta(seconds=330)


async def test_a_character_sold_during_the_save_gets_no_webhook(api, httpx_mock):
    """The previous owner's save must not land after the new owner's login has cleaned up."""
    user = await api.login()

    async def sell_then_answer(_request):
        async with api.sessions.begin() as db:
            await db.execute(update(User).values(owner_hash="NEW-OWNER"))
        return httpx.Response(204)

    httpx_mock.add_callback(sell_then_answer)
    assert (await api.http.put(PATH, json={"url": webhook_url()})).status_code == 401
    assert await api.webhook(user) is None


# ---------- a webhook left behind by a previous owner ----------

async def test_a_previous_owners_webhook_is_invisible_and_deleted_instead_of_tested(
    api, httpx_mock
):
    """Login normally deletes it. After a rollback, an older release may have handled the login."""
    user = await api.login()
    await api.store_webhook(user, owner_hash="PREVIOUS-OWNER")
    await api.queue(user, "pending", "delivered")
    assert (await api.http.get(PATH)).json() == NOT_CONFIGURED

    assert (await api.http.post(PATH + "/test")).status_code == 404
    assert httpx_mock.get_requests() == []
    assert await api.webhook(user) is None
    assert await api.queue_states(user) == ["dropped", "delivered"]


async def test_a_character_sold_during_a_test_keeps_nothing_active(api, httpx_mock):
    user = await api.login()
    await api.store_webhook(user, status="disabled", disabled_reason="gone")

    async def sell_then_answer(_request):
        async with api.sessions.begin() as db:
            await db.execute(update(User).values(owner_hash="NEW-OWNER"))
        return httpx.Response(204)

    httpx_mock.add_callback(sell_then_answer)
    response = await api.http.post(PATH + "/test")
    assert (response.status_code, response.json()["state"]) == (200, "not_configured")
    assert (await api.webhook(user)).status == "disabled"


# ---------- removing ----------

async def test_deleting_drops_the_queue_and_is_idempotent(api):
    user = await api.login()
    await api.store_webhook(user)
    await api.queue(user, "pending", "summarized", None)
    for _ in range(2):
        response = await api.http.delete(PATH)
        assert (response.status_code, response.content) == (204, b"")
    assert await api.webhook(user) is None
    assert await api.queue_states(user) == ["dropped", "summarized", None]


async def test_the_parsed_request_body_hides_the_url():
    assert FAKE_TOKEN not in repr(DiscordWebhookUpdate(url=webhook_url()))


async def test_the_contract_exposes_no_way_to_read_the_url():
    schema = app.openapi()
    assert set(schema["paths"][PATH]) == {"get", "put", "delete"}
    assert set(schema["paths"][PATH + "/test"]) == {"post"}
    status = schema["components"]["schemas"]["DiscordWebhookStatusSchema"]["properties"]
    assert set(status) == set(NOT_CONFIGURED)
    [url] = schema["components"]["schemas"]["DiscordWebhookUpdate"]["properties"].values()
    assert url["writeOnly"] is True
