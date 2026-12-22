# ABOUTME: Saving, testing, reading and removing a user's Discord webhook.
# ABOUTME: The transaction is committed before Discord is called, and rechecked before the result is stored.
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException
from redis.asyncio import Redis
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..core import metrics, token_cipher
from ..core.config import get_settings
from ..core.discord_webhook_url import (
    InvalidWebhookUrl,
    WebhookCredential,
    parse_stored_credential,
    parse_webhook_url,
)
from ..core.logging import get_logger
from ..models import DiscordWebhook, Notification, User
from ..models.account import DiscordAlertState, WebhookStatus
from ..schemas.account import DiscordWebhookStatusSchema
from .discord_message import build_test_message
from .discord_pause import DiscordPause
from .discord_sender import DiscordSender, SendOutcome, SendResult
from .notification_locks import locked_notification_ids

logger = get_logger(__name__)

# Test posts are what an attacker would use to check stolen tokens or to get our address blocked.
USER_TEST_POSTS = 5
SHARED_TEST_POSTS = 60
_TEST_POST_WINDOW_SECONDS = 600
_SHARED_TEST_POST_KEY = "hangar-bay:discord-test-posts:all"

_UNRECOGNISED = "Discord doesn't recognise this webhook. Check that it still exists."
_REFUSED = "Discord refused the test message."
_NO_ANSWER = (
    "Discord couldn't be reached or is limiting us. Try again in a few minutes."
)


def user_test_post_key(user_id: int) -> str:
    return f"hangar-bay:discord-test-posts:user:{user_id}"


async def get_status(db: AsyncSession, user_id: int) -> DiscordWebhookStatusSchema:
    available = get_settings().DISCORD_DELIVERY_ENABLED
    webhook = await _load(db, user_id)
    if webhook is None:
        return DiscordWebhookStatusSchema(available=available, state="not_configured")
    return DiscordWebhookStatusSchema(
        available=available,
        state=webhook.status,
        id_hint=webhook.id_hint,
        disabled_reason=webhook.disabled_reason,
        failing=webhook.last_failure is not None,
        last_delivered_at=webhook.last_delivered_at,
        created_at=webhook.created_at,
    )


async def save_webhook(
    db: AsyncSession, redis: Redis, pause: DiscordPause, user: User, pasted_url: str
) -> DiscordWebhookStatusSchema:
    _require_feature_available()
    try:
        credential = parse_webhook_url(pasted_url)
    except InvalidWebhookUrl as refused:
        raise HTTPException(status_code=400, detail=refused.detail) from None
    # Encrypted before sending: a broken key must not leave a channel told that it is connected.
    ciphertext = _encrypt(credential)
    _require_running(pause)
    await _count_test_post(redis, user.id)

    user_id, owner_hash = user.id, user.owner_hash
    await db.commit()  # gives the connection back; Discord can take seconds to answer
    result = await _send_test_message(credential, pause)
    if result.outcome is not SendOutcome.DELIVERED:
        raise _failure(result.outcome, "Nothing was saved.")

    if not await _lock_unchanged_owner(db, user_id, owner_hash):
        raise HTTPException(status_code=401, detail="Not authenticated")
    await _store_webhook(
        db, user_id, owner_hash, ciphertext, credential.webhook_id[-4:], result
    )
    await db.commit()
    return await get_status(db, user_id)


async def retest_saved_webhook(
    db: AsyncSession, redis: Redis, pause: DiscordPause, user: User
) -> DiscordWebhookStatusSchema:
    _require_feature_available()
    user_id = user.id
    if await remove_previous_owners_webhooks(db, user_id):
        await drop_pending_alerts(db, user_id)
        await db.commit()
    webhook = await _load(db, user_id)
    if webhook is None:
        raise HTTPException(status_code=404, detail="No Discord webhook is saved")
    ciphertext = webhook.credential_ciphertext
    credential = read_credential(ciphertext)
    if credential is None:
        logger.error("discord_webhook_undecryptable", webhook_row_id=webhook.id)
        raise HTTPException(
            status_code=503,
            detail="The saved webhook can't be read right now. Try again later.",
        )
    _require_running(pause)
    await _count_test_post(redis, user_id)

    await db.commit()  # gives the connection back; Discord can take seconds to answer
    result = await _send_test_message(credential, pause)

    webhook = await _load(db, user_id, for_update=True)
    if webhook is None or webhook.credential_ciphertext != ciphertext:
        # Replaced or removed meanwhile: the answer is about a webhook that is no longer saved.
        await db.commit()
        return await get_status(db, user_id)
    if result.outcome is SendOutcome.DELIVERED:
        _mark_working(webhook, result)
    elif result.outcome in (SendOutcome.GONE, SendOutcome.UNAUTHORIZED):
        await disable_webhook(db, webhook, result.outcome, datetime.now(timezone.utc))
    await db.commit()
    if result.outcome is not SendOutcome.DELIVERED:
        raise _failure(result.outcome)
    return await get_status(db, user_id)


async def delete_webhook(db: AsyncSession, user_id: int) -> None:
    """Remove the webhook and empty its queue, in the caller's transaction."""
    await db.execute(delete(DiscordWebhook).where(DiscordWebhook.user_id == user_id))
    await drop_pending_alerts(db, user_id)


async def remove_previous_owners_webhooks(
    db: AsyncSession, user_id: Optional[int] = None
) -> int:
    """Delete webhooks saved by someone who no longer owns the character; all users' by default.

    The caller drops the alerts queued for them. Returns how many were deleted.
    """
    query = delete(DiscordWebhook).where(
        DiscordWebhook.user_id == User.id,
        DiscordWebhook.owner_hash != User.owner_hash,
    )
    if user_id is not None:
        query = query.where(DiscordWebhook.user_id == user_id)
    result = await db.execute(query.execution_options(synchronize_session=False))
    if result.rowcount:
        logger.warning(
            "discord_webhooks_of_previous_owners_removed", count=result.rowcount
        )
    return result.rowcount


async def disable_webhook(
    db: AsyncSession, webhook: DiscordWebhook, reason: str, now: datetime
) -> None:
    """Stop using a webhook and empty its queue. The credential is kept, so that re-enabling
    does not need the URL again."""
    webhook.status = WebhookStatus.DISABLED
    webhook.disabled_reason = reason
    webhook.disabled_at = now
    webhook.last_failure = reason
    webhook.lease_token = None
    webhook.lease_expires_at = None
    await db.flush()
    await drop_pending_alerts(db, webhook.user_id)
    metrics.discord_webhooks_disabled_total.labels(reason=str(reason)).inc()
    logger.warning(
        "discord_webhook_disabled", webhook_row_id=webhook.id, reason=str(reason)
    )


async def drop_pending_alerts(db: AsyncSession, user_id: int) -> int:
    result = await db.execute(
        update(Notification)
        .where(
            Notification.id.in_(
                locked_notification_ids(
                    Notification.user_id == user_id,
                    Notification.discord_state == DiscordAlertState.PENDING,
                )
            )
        )
        .values(discord_state=DiscordAlertState.DROPPED)
        .execution_options(synchronize_session=False)
    )
    metrics.discord_notifications_total.labels(state="dropped").inc(result.rowcount)
    return result.rowcount


def read_credential(ciphertext: str) -> Optional[WebhookCredential]:
    """None if the value cannot be decrypted, or is not a webhook credential once it is."""
    try:
        return parse_stored_credential(token_cipher.decrypt_token(ciphertext))
    except Exception:  # noqa: BLE001
        # InvalidToken, a malformed or missing key, or a value that is not a webhook.
        return None


def _require_feature_available() -> None:
    if (
        not get_settings().DISCORD_DELIVERY_ENABLED
        or not token_cipher.is_token_cipher_configured()
    ):
        raise HTTPException(status_code=503, detail="Discord delivery is not available")


def _require_running(pause: DiscordPause) -> None:
    if pause.is_active():
        raise HTTPException(
            status_code=503,
            detail="Discord delivery is paused. Try again in a few minutes.",
        )


def _encrypt(credential: WebhookCredential) -> str:
    try:
        return token_cipher.encrypt_token(credential.serialize())
    except ValueError:
        logger.error("discord_webhook_encryption_failed")
        raise HTTPException(
            status_code=503, detail="Discord delivery is not available"
        ) from None


async def _count_test_post(redis: Redis, user_id: int) -> None:
    """Count first, then compare: INCR is atomic, so concurrent requests cannot share a slot."""
    limits = (
        (user_test_post_key(user_id), USER_TEST_POSTS),
        (_SHARED_TEST_POST_KEY, SHARED_TEST_POSTS),
    )
    for key, limit in limits:
        used = await redis.incr(key)
        # Set on every call and only where missing: the window is not extended, and a counter
        # left without an expiry by a crash cannot lock anyone out for good.
        await redis.expire(key, _TEST_POST_WINDOW_SECONDS, nx=True)
        if used > limit:
            raise HTTPException(
                status_code=429,
                detail="Too many test messages. Try again in ten minutes.",
            )


async def _send_test_message(
    credential: WebhookCredential, pause: DiscordPause
) -> SendResult:
    async with DiscordSender(get_settings().FRONTEND_ORIGIN) as sender:
        result = await sender.send(credential, build_test_message())
    metrics.discord_posts_total.labels(kind="test", outcome=result.outcome.value).inc()
    # Other failures do not count towards a pause: anyone can cause them on purpose here, and
    # must not be able to stop delivery for everyone.
    if result.is_global and result.retry_after is not None:
        pause.pause_for(result.retry_after)
    return result


def _failure(outcome: SendOutcome, consequence: str = "") -> HTTPException:
    if outcome in (SendOutcome.GONE, SendOutcome.UNAUTHORIZED):
        status, reason = 400, _UNRECOGNISED
    elif outcome is SendOutcome.REJECTED:
        status, reason = 400, _REFUSED
    else:
        status, reason = 502, _NO_ANSWER
    return HTTPException(status_code=status, detail=f"{reason} {consequence}".strip())


async def _load(
    db: AsyncSession, user_id: int, for_update: bool = False
) -> Optional[DiscordWebhook]:
    """The user's webhook, unless a previous owner of the character saved it."""
    query = (
        select(DiscordWebhook)
        .join(User, User.id == DiscordWebhook.user_id)
        .where(
            DiscordWebhook.user_id == user_id,
            DiscordWebhook.owner_hash == User.owner_hash,
        )
    )
    if for_update:
        query = query.with_for_update(of=DiscordWebhook)
    # The row can change between two reads in one request, so never answer from the session.
    return await db.scalar(query.execution_options(populate_existing=True))


async def _lock_unchanged_owner(
    db: AsyncSession, user_id: int, owner_hash: str
) -> bool:
    """False if the character changed hands since the request began.

    The lock makes a login that transfers the character wait until the webhook is committed,
    so that its cleanup finds it.
    """
    locked = await db.scalar(
        select(User.id)
        .where(User.id == user_id, User.owner_hash == owner_hash)
        .with_for_update(read=True)
    )
    return locked is not None


def _next_attempt(result: SendResult) -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=result.retry_after or 0)


async def _store_webhook(
    db: AsyncSession,
    user_id: int,
    owner_hash: str,
    ciphertext: str,
    id_hint: str,
    result: SendResult,
) -> None:
    # A replacement is a different webhook, so every column starts again.
    values = {
        "owner_hash": owner_hash,
        "credential_ciphertext": ciphertext,
        "id_hint": id_hint,
        "status": WebhookStatus.ACTIVE,
        "disabled_reason": None,
        "disabled_at": None,
        "consecutive_failures": 0,
        "last_failure": None,
        "next_attempt_at": _next_attempt(result),
        "lease_token": None,
        "lease_expires_at": None,
        "last_delivered_at": None,
        "created_at": func.now(),
        "updated_at": func.now(),
    }
    await db.execute(
        pg_insert(DiscordWebhook)
        .values(user_id=user_id, **values)
        .on_conflict_do_update(index_elements=["user_id"], set_=values)
    )


def _mark_working(webhook: DiscordWebhook, result: SendResult) -> None:
    webhook.status = WebhookStatus.ACTIVE
    webhook.disabled_reason = None
    webhook.disabled_at = None
    webhook.consecutive_failures = 0
    webhook.last_failure = None
    webhook.next_attempt_at = _next_attempt(result)
