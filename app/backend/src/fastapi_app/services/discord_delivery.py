# ABOUTME: The scheduled run that posts queued watchlist matches to each user's Discord webhook.
# ABOUTME: Claim, send, record: two short transactions with no connection held while Discord answers.
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Sequence

from sqlalchemy import Row, func, literal_column, or_, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core import metrics
from ..core.config import Settings
from ..core.logging import get_logger, log_key_event
from ..db import AsyncSessionLocal
from ..models import (
    Contract,
    ContractItem,
    DiscordWebhook,
    Notification,
    User,
    WatchlistItem,
)
from ..models.account import DiscordAlertState, WebhookStatus
from .contract_service import outstanding_contract
from .discord_message import MAX_EMBEDS, ContractAlert, build_alert_message
from .discord_pause import DiscordPause
from .discord_sender import DiscordSender, SendOutcome, SendResult
from .discord_webhook_service import (
    disable_webhook,
    read_credential,
    remove_previous_owners_webhooks,
)
from .notification_locks import locked_notification_ids

logger = get_logger(__name__)

TICK_BUDGET_SECONDS = 45
# Longer than any send can take, so an unexpired lease means the send may still be running.
LEASE_SECONDS = 60
MAX_ATTEMPTS = 12
MAX_ALERT_AGE = timedelta(hours=24)
REFUSALS_BEFORE_DISABLING = 3
MAX_ALERTS_PER_CLAIM = 2000

_SEND_SPACING_SECONDS = 60
_BACKOFF_MINUTES = (1, 2, 4, 8, 16, 30)
# Our own waits are measured from the start of the tick and shortened by this much. A 60 s wait
# that ended a moment after the next tick began would double to 120 s.
_SCHEDULING_SLACK_SECONDS = 5
_DEADLOCK_DETECTED = "40P01"

# A literal, not a bind value: PostgreSQL uses the partial index on pending rows only when it
# can see the predicate in the statement (SQLA-2).
_IS_PENDING = Notification.discord_state == literal_column("'pending'")


@dataclass(frozen=True)
class Claim:
    """One webhook reserved for one message, with the queued alerts read for it."""

    webhook_id: int
    user_id: int
    lease_token: uuid.UUID
    tick_started_at: datetime
    ciphertext: str = field(repr=False)
    rows: Sequence[Row] = field(repr=False)  # one per alert, newest contract first
    has_more: bool = False  # further alerts were waiting beyond the limit of one claim


class DiscordDeliveryService:
    """Holds no connection between runs. Delivery is at least once: a crash after Discord
    accepted a message, but before that is recorded, sends it again."""

    def __init__(
        self,
        settings: Settings,
        pause: DiscordPause,
        sender_factory: Callable[[str], DiscordSender] = DiscordSender,
        now_fn: Optional[Callable[[], datetime]] = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings
        self.pause = pause
        self.sender_factory = sender_factory
        self.now_fn = now_fn
        self.monotonic_fn = monotonic_fn

    def _now(self) -> datetime:
        return self.now_fn() if self.now_fn is not None else datetime.now(timezone.utc)

    async def run_delivery(self) -> None:
        """One tick. Never raises, except when it is cancelled."""
        # Reported with the feature off too, so that "off" does not look like "stopped".
        metrics.discord_last_tick_timestamp.set(self._now().timestamp())
        if not self.settings.DISCORD_DELIVERY_ENABLED:
            metrics.discord_oldest_pending_age_seconds.set(0)
            metrics.discord_paused.set(0)
            return
        started = self.monotonic_fn()
        outcomes: Counter[str] = Counter()
        try:
            await self._run_tick(started, outcomes)
        except Exception as e:  # noqa: BLE001
            # Job boundary: log, don't propagate to the scheduler.
            logger.error("discord_delivery_failed", exc_info=True)
            log_key_event(
                logger,
                "discord_delivery_run",
                success=False,
                duration_ms=(self.monotonic_fn() - started) * 1000,
                error_message=str(e),
                **outcomes,
            )
            return
        finally:
            metrics.discord_paused.set(self.pause.is_active())
        log_key_event(
            logger,
            "discord_delivery_run",
            success=True,
            duration_ms=(self.monotonic_fn() - started) * 1000,
            **outcomes,
        )

    async def _run_tick(self, started: float, outcomes: Counter[str]) -> None:
        tick_started_at = self._now()
        async with AsyncSessionLocal() as db:
            if (
                await db.scalar(select(Notification.id).where(_IS_PENDING).limit(1))
                is None
            ):
                metrics.discord_oldest_pending_age_seconds.set(0)
                return
            # First, so that the alerts queued for these webhooks are dropped with the rest.
            await remove_previous_owners_webhooks(db)
            await self._drop_undeliverable(db)
            await db.commit()

        await self._send_what_is_due(started, tick_started_at, outcomes)
        async with AsyncSessionLocal() as db:
            age = await self._oldest_sendable_age(db)
        metrics.discord_oldest_pending_age_seconds.set(age)

    async def _send_what_is_due(
        self, started: float, tick_started_at: datetime, outcomes: Counter[str]
    ) -> None:
        claim = await self._claim_within_budget(started, tick_started_at)
        if claim is None:
            return
        async with self.sender_factory(self.settings.FRONTEND_ORIGIN) as sender:
            while claim is not None:
                outcomes[await self._deliver(sender, claim)] += 1
                claim = await self._claim_within_budget(started, tick_started_at)

    async def _claim_within_budget(
        self, started: float, tick_started_at: datetime
    ) -> Optional[Claim]:
        if (
            self.pause.is_active()
            or self.monotonic_fn() - started >= TICK_BUDGET_SECONDS
        ):
            return None
        async with AsyncSessionLocal() as db:
            claim = await self._claim_next(db, tick_started_at)
            await db.commit()
        return claim

    async def _deliver(self, sender: DiscordSender, claim: Claim) -> str:
        """Send one claim and store the result. A failure here must not stop the other webhooks:
        the lease expires and the alerts are tried again, up to their attempt limit."""
        try:
            result = await self._send(sender, claim)
            if result.outcome is not SendOutcome.UNDECRYPTABLE:
                metrics.discord_posts_total.labels(
                    kind="alert", outcome=result.outcome.value
                ).inc()
            self._update_pause(claim, result)
            await self._store_result(claim, result)
            return result.outcome.value
        except Exception:  # noqa: BLE001 — see the docstring
            logger.error(
                "discord_delivery_webhook_failed",
                webhook_row_id=claim.webhook_id,
                exc_info=True,
            )
            return "error"

    async def _store_result(self, claim: Claim, result: SendResult) -> None:
        """Losing the record of an accepted message would send it again, so a deadlock gets one
        more try. Only the database work is repeated, and it was rolled back; nothing is sent.
        """
        try:
            await self._store_result_once(claim, result)
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) != _DEADLOCK_DETECTED:
                raise
            logger.warning(
                "discord_delivery_record_retried", webhook_row_id=claim.webhook_id
            )
            await self._store_result_once(claim, result)

    async def _store_result_once(self, claim: Claim, result: SendResult) -> None:
        async with AsyncSessionLocal() as db:
            await self._record(db, claim, result)
            await db.commit()

    # ---------- queue ----------

    async def _drop_undeliverable(self, db: AsyncSession) -> None:
        """Give up on alerts that are too old, too often tried, expired, or not wanted any more."""
        now = self._now()
        active_webhook = select(DiscordWebhook.id).where(
            DiscordWebhook.user_id == Notification.user_id,
            DiscordWebhook.status == WebhookStatus.ACTIVE,
        )
        alerts_off = select(User.id).where(
            User.id == Notification.user_id, User.watchlist_alerts_enabled.is_(False)
        )
        expired_contract = select(Contract.contract_id).where(
            Contract.contract_id == Notification.contract_id,
            Contract.date_expired <= now,
        )
        undeliverable = locked_notification_ids(
            _IS_PENDING,
            or_(
                Notification.discord_attempts >= MAX_ATTEMPTS,
                Notification.created_at <= now - MAX_ALERT_AGE,
                ~active_webhook.exists(),
                alerts_off.exists(),
                expired_contract.exists(),
            ),
        )
        result = await db.execute(
            update(Notification)
            .where(Notification.id.in_(undeliverable))
            .values(discord_state=DiscordAlertState.DROPPED)
            .execution_options(synchronize_session=False)
        )
        metrics.discord_notifications_total.labels(state="dropped").inc(result.rowcount)

    async def _oldest_sendable_age(self, db: AsyncSession) -> float:
        """How long, in seconds, the oldest alert that could be sent has waited; 0 if none is."""
        oldest = await db.scalar(
            select(func.min(Notification.created_at))
            .join(Contract, Contract.contract_id == Notification.contract_id)
            .where(_IS_PENDING, outstanding_contract())
        )
        if oldest is None:
            return 0
        return max(0, (self._now() - oldest).total_seconds())

    async def _claim_next(
        self, db: AsyncSession, tick_started_at: datetime
    ) -> Optional[Claim]:
        now = self._now()
        sendable = (
            select(Notification.id)
            .join(Contract, Contract.contract_id == Notification.contract_id)
            .where(
                Notification.user_id == DiscordWebhook.user_id,
                _IS_PENDING,
                outstanding_contract(),
            )
            .correlate(DiscordWebhook)
        )
        webhook = await db.scalar(
            select(DiscordWebhook)
            .join(User, User.id == DiscordWebhook.user_id)
            .where(
                DiscordWebhook.status == WebhookStatus.ACTIVE,
                # The start of the tick, not now: a webhook served in this tick is given a later
                # time than that, so it cannot come round again until the next one.
                DiscordWebhook.next_attempt_at <= tick_started_at,
                or_(
                    DiscordWebhook.lease_expires_at.is_(None),
                    DiscordWebhook.lease_expires_at <= now,
                ),
                User.watchlist_alerts_enabled.is_(True),
                User.owner_hash == DiscordWebhook.owner_hash,
                sendable.exists(),
            )
            .order_by(DiscordWebhook.next_attempt_at, DiscordWebhook.id)
            .limit(1)
            .with_for_update(of=DiscordWebhook, skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if webhook is None:
            return None

        rows = (await db.execute(_sendable_alerts(webhook.user_id))).all()
        if not rows:
            # Ingestion delisted the last contract between the two queries. This webhook is no
            # longer due in this tick, so the search moves on to the next one.
            webhook.next_attempt_at = tick_started_at + timedelta(seconds=1)
            await db.flush()
            return await self._claim_next(db, tick_started_at)
        rows, has_more = _limit_to_one_claim(rows)
        webhook.lease_token = uuid.uuid4()
        webhook.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
        await db.flush()
        await db.execute(
            update(Notification)
            .where(Notification.id.in_(_locked([row.id for row in rows])))
            .values(discord_attempts=Notification.discord_attempts + 1)
            .execution_options(synchronize_session=False)
        )
        return Claim(
            webhook_id=webhook.id,
            user_id=webhook.user_id,
            lease_token=webhook.lease_token,
            tick_started_at=tick_started_at,
            ciphertext=webhook.credential_ciphertext,
            rows=rows,
            has_more=has_more,
        )

    # ---------- send ----------

    async def _send(self, sender: DiscordSender, claim: Claim) -> SendResult:
        credential = read_credential(claim.ciphertext)
        if credential is None:
            logger.error(
                "discord_webhook_undecryptable", webhook_row_id=claim.webhook_id
            )
            return SendResult(SendOutcome.UNDECRYPTABLE)
        alerts = _group_by_contract(claim.rows)
        payload = build_alert_message(
            alerts[:MAX_EMBEDS],
            len(alerts),
            self.settings.FRONTEND_ORIGIN,
            has_more=claim.has_more,
        )
        return await sender.send(credential, payload)

    def _update_pause(self, claim: Claim, result: SendResult) -> None:
        if result.is_global and result.retry_after is not None:
            self.pause.pause_for(result.retry_after)
        elif result.outcome in (SendOutcome.BLOCKED, SendOutcome.UNAVAILABLE):
            self.pause.record_failure(claim.webhook_id)
        elif result.outcome is SendOutcome.REJECTED:
            self.pause.record_refusal(claim.webhook_id)
        elif result.outcome is SendOutcome.DELIVERED:
            self.pause.record_accepted()
        elif result.outcome is not SendOutcome.UNDECRYPTABLE:
            self.pause.record_answer()

    # ---------- record ----------

    async def _record(self, db: AsyncSession, claim: Claim, result: SendResult) -> None:
        now = self._now()
        webhook = await db.scalar(
            select(DiscordWebhook)
            .where(DiscordWebhook.id == claim.webhook_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if result.outcome is SendOutcome.DELIVERED:
            await self._mark_sent(db, claim, now)
        if webhook is None or webhook.lease_token != claim.lease_token:
            # Replaced, removed or disabled meanwhile: anything else this answer says is about
            # a webhook that is no longer the user's.
            return
        webhook.lease_token = None
        webhook.lease_expires_at = None
        if result.outcome is SendOutcome.DELIVERED:
            webhook.consecutive_failures = 0
            webhook.last_failure = None
            webhook.last_delivered_at = now
            webhook.next_attempt_at = _next_attempt(
                claim, result, _SEND_SPACING_SECONDS, now
            )
        elif result.outcome in (SendOutcome.GONE, SendOutcome.UNAUTHORIZED):
            await disable_webhook(db, webhook, result.outcome, now)
        else:
            await self._record_failure(db, webhook, claim, result, now)
        await db.flush()

    async def _record_failure(
        self,
        db: AsyncSession,
        webhook: DiscordWebhook,
        claim: Claim,
        result: SendResult,
        now: datetime,
    ) -> None:
        refused = result.outcome is SendOutcome.REJECTED
        # Refusals and other failures are counted separately, in one column: the count starts
        # again whenever the kind changes.
        same_kind = refused == (webhook.last_failure == SendOutcome.REJECTED)
        if not same_kind:
            webhook.consecutive_failures = 0
        if not (refused and self.pause.refusals_look_like_our_fault()):
            webhook.consecutive_failures += 1
        webhook.last_failure = result.outcome
        step = min(max(webhook.consecutive_failures, 1), len(_BACKOFF_MINUTES))
        backoff = _BACKOFF_MINUTES[step - 1]
        webhook.next_attempt_at = _next_attempt(claim, result, backoff * 60, now)
        if refused:
            if webhook.consecutive_failures >= REFUSALS_BEFORE_DISABLING:
                # Drops the refused alerts too, with all the others in one statement.
                await disable_webhook(db, webhook, result.outcome, now)
                return
            # Sending the same content again would be refused again. The alerts that were not
            # in the message stay queued.
            shown, _ = _split_by_shown(claim.rows)
            await _set_state(db, shown, DiscordAlertState.DROPPED)

    async def _mark_sent(self, db: AsyncSession, claim: Claim, now: datetime) -> None:
        shown, others = _split_by_shown(claim.rows)
        # Two statements follow, so take every lock first, in one order.
        await db.execute(_locked(shown + others))
        await _set_state(
            db, shown, DiscordAlertState.DELIVERED, discord_delivered_at=now
        )
        await _set_state(
            db, others, DiscordAlertState.SUMMARIZED, discord_delivered_at=now
        )


def _sendable_alerts(user_id: int):
    """A user's queued alerts for contracts still on offer, with what a message says about them."""
    hull_name = (
        select(func.max(ContractItem.type_name))
        .where(
            ContractItem.contract_id == Contract.contract_id,
            ContractItem.type_id == Notification.watch_type_id,
        )
        .correlate(Contract, Notification)
        .scalar_subquery()
    )
    watched_name = (
        select(WatchlistItem.type_name)
        .where(
            WatchlistItem.user_id == Notification.user_id,
            WatchlistItem.type_id == Notification.watch_type_id,
        )
        .correlate(Notification)
        .scalar_subquery()
    )
    requests_items = (
        select(ContractItem.record_id)
        .where(
            ContractItem.contract_id == Contract.contract_id,
            ContractItem.is_included.is_(False),
        )
        .correlate(Contract)
        .exists()
    )
    return (
        select(
            Notification.id,
            Notification.watch_type_id,
            func.coalesce(hull_name, watched_name).label("type_name"),
            Contract.contract_id,
            Contract.type,
            Contract.price,
            Contract.buyout,
            Contract.start_location_name,
            Contract.date_issued,
            Contract.date_expired,
            requests_items.label("requests_items"),
        )
        .join(Contract, Contract.contract_id == Notification.contract_id)
        .where(Notification.user_id == user_id, _IS_PENDING, outstanding_contract())
        .order_by(
            Contract.date_issued.desc(), Contract.contract_id.desc(), Notification.id
        )
        .limit(MAX_ALERTS_PER_CLAIM + 1)  # one extra, to learn whether there are more
    )


def _limit_to_one_claim(rows: Sequence[Row]) -> tuple[Sequence[Row], bool]:
    """At most MAX_ALERTS_PER_CLAIM rows, and whether others were left out.

    A contract is never split: its remaining alerts would announce it a second time.
    """
    if len(rows) <= MAX_ALERTS_PER_CLAIM:
        return rows, False
    kept = rows[:MAX_ALERTS_PER_CLAIM]
    first_left_out = rows[MAX_ALERTS_PER_CLAIM].contract_id
    whole = [row for row in kept if row.contract_id != first_left_out]
    # Empty only if one contract fills the whole claim; splitting it beats never sending it.
    return whole or kept, True


def _group_by_contract(rows: Sequence[Row]) -> list[ContractAlert]:
    """One alert per contract, in the order of the rows: a contract holding two watched hulls
    has two notifications but only one page, and Discord shows one embed per URL."""
    by_contract: dict[int, list[Any]] = {}
    for row in rows:
        by_contract.setdefault(row.contract_id, []).append(row)
    return [
        ContractAlert(
            contract_id=contract_id,
            contract_type=group[0].type,
            type_ids=tuple(row.watch_type_id for row in group),
            type_names=tuple(
                row.type_name or f"Type {row.watch_type_id}" for row in group
            ),
            price=group[0].price,
            buyout=group[0].buyout,
            location=group[0].start_location_name,
            date_issued=group[0].date_issued,
            date_expired=group[0].date_expired,
            requests_items=group[0].requests_items,
        )
        for contract_id, group in by_contract.items()
    ]


def _split_by_shown(rows: Sequence[Row]) -> tuple[list[int], list[int]]:
    """Notification ids of the alerts a message shows as embeds, and of all the others."""
    shown_contracts = {
        alert.contract_id for alert in _group_by_contract(rows)[:MAX_EMBEDS]
    }
    shown = [row.id for row in rows if row.contract_id in shown_contracts]
    others = [row.id for row in rows if row.contract_id not in shown_contracts]
    return shown, others


def _next_attempt(
    claim: Claim, result: SendResult, own_wait: float, now: datetime
) -> datetime:
    ours = claim.tick_started_at + timedelta(
        seconds=own_wait - _SCHEDULING_SLACK_SECONDS
    )
    if result.retry_after is None:
        return ours
    return max(ours, now + timedelta(seconds=result.retry_after))


def _locked(notification_ids: list[int]):
    return locked_notification_ids(Notification.id.in_(notification_ids))


async def _set_state(
    db: AsyncSession,
    notification_ids: list[int],
    state: DiscordAlertState,
    **values: Any,
) -> None:
    result = await db.execute(
        update(Notification)
        .where(Notification.id.in_(_locked(notification_ids)))
        .values(discord_state=state, **values)
        .execution_options(synchronize_session=False)
    )
    metrics.discord_notifications_total.labels(state=state.value).inc(result.rowcount)
