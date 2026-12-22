# ABOUTME: F007 watchlist matcher — set-based match of enabled users' watchlists vs outstanding
# ABOUTME: contracts; dedup via a partial unique index (ON CONFLICT); defensive age-based prune.
import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import redis.asyncio as aioredis
from sqlalchemy import and_, case, delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import Settings
from ..db import AsyncSessionLocal
from ..core.logging import get_logger, log_key_event
from ..models.account import (
    DiscordAlertState,
    DiscordWebhook,
    Notification,
    WatchlistItem,
    WebhookStatus,
)
from ..models.contracts import Contract, ContractItem
from ..models.user import User
from ..schemas.contracts import ITEM_BEARING_CONTRACT_TYPES, ContractType
from .contract_service import outstanding_contract
from .notification_locks import locked_notification_ids

logger = logging.getLogger(__name__)
slog = get_logger(__name__)

# Own lock key — never the aggregation lock (reusing it would mutually serialize the two jobs).
WATCHLIST_MATCH_LOCK_KEY = "hangar-bay:watchlist-match:lock"
# Margin added to the match interval to form the lock TTL (see _lock_ttl_seconds):
# the TTL must strictly exceed the interval so a run that outlasts its own interval
# still holds the lock when the overlapping tick fires, and the margin keeps it held
# through that tick's acquisition attempt.
WATCHLIST_MATCH_LOCK_TTL_MARGIN_SECONDS = 300

# asyncpg caps a statement at 32767 bind params; ~8 params/row keeps 1000 comfortably safe.
NOTIFICATION_INSERT_CHUNK = 1000

# Compare-and-delete: release only if THIS runner still holds the token (guards TTL-expiry-then-reacquire).
_RELEASE_LOCK_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)

# One label per item-bearing contract type. The set must equal
# ITEM_BEARING_CONTRACT_TYPES, which is DERIVED from the enum — so a new ContractType
# member widens the matcher's gate to admit it while this hand-written table stays put,
# and its alerts would render through the "a contract" fallback below. Pinned by
# test_every_item_bearing_type_has_a_label_of_its_own so that drift fails at the moment
# the member is added rather than in somebody's notification feed.
_SHIP_TYPE_LABELS = {
    ContractType.item_exchange.value: "an item exchange",
    ContractType.auction.value: "an auction",
}


class ConcurrencyLockError(Exception):
    """Raised when the watchlist-match lock cannot be acquired (another run holds it)."""


def _requests_items():
    """Correlated EXISTS: does this contract ask for items as well as its price?

    An EXISTS rather than a second join to the items table, which would multiply the
    match by the number of requested rows.
    """
    return (
        select(ContractItem.record_id)
        .where(
            ContractItem.contract_id == Contract.contract_id,
            ContractItem.is_included.is_(False),
        )
        .correlate(Contract)
        .exists()
    )


def _render_message(
    type_name: str,
    contract_type: str,
    price,
    location: Optional[str],
    *,
    requests_items: bool,
) -> str:
    # Price-honest: name the CONTRACT as the priced thing (bundle price), not the ship (design §4.4).
    # The fallback is defense in depth, not a live branch: the query gates on
    # ITEM_BEARING_CONTRACT_TYPES and the label table is asserted equal to it, so a type
    # reaching here unlabelled is already a caught test failure. It renders a vague noun
    # rather than raising, because a KeyError here would abort the whole matching run
    # over one alert's wording.
    label = _SHIP_TYPE_LABELS.get(contract_type, "a contract")
    where = location or "an unknown location"
    # ESI marks price optional and the column is nullable; the dash is the same
    # unknown-price rendering the list surface uses, with no ISK suffix — a
    # dash is not an amount of ISK.
    priced = f"{price:,.0f} ISK" if price is not None else "—"
    # The price is not the whole cost of a contract that also requests items: an Orca at
    # 1 ISK plus 494 PLEX, reported as "priced 1 ISK", is a trap relayed as a bargain.
    if requests_items:
        priced += " plus requested items"
    return f"{type_name} available in {label} priced {priced} in {where}"


class WatchlistMatcherService:
    """Holds no live clients at rest — Redis/DB connections are created per run — mirroring
    ContractAggregationService. `now_fn` stays None in production;
    tests inject a fixed clock for the retention boundary."""

    def __init__(self, settings: Settings, now_fn: Optional[Callable[[], datetime]] = None):
        self.settings = settings
        self.now_fn = now_fn

    def _now(self) -> datetime:
        return self.now_fn() if self.now_fn is not None else datetime.now(timezone.utc)

    def _lock_ttl_seconds(self) -> int:
        """Mutual-exclusion window for one matcher run: the match interval plus a
        margin. A TTL equal to the interval expires exactly as the next tick fires,
        so a run slower than one interval leaves the lock free and the next tick
        legally starts a concurrent matcher — deriving from the interval keeps the
        window ahead of any run the schedule can overlap."""
        return (
            self.settings.WATCHLIST_MATCH_INTERVAL_SECONDS
            + WATCHLIST_MATCH_LOCK_TTL_MARGIN_SECONDS
        )

    @asynccontextmanager
    async def _concurrency_lock(self):
        redis_client = aioredis.from_url(str(self.settings.CACHE_URL))
        lock_ttl = self._lock_ttl_seconds()
        lock_token = uuid.uuid4().hex
        lock_acquired = False
        try:
            lock_acquired = await redis_client.set(
                WATCHLIST_MATCH_LOCK_KEY, lock_token,
                nx=True, ex=lock_ttl,
            )
            if not lock_acquired:
                raise ConcurrencyLockError("Could not acquire watchlist-match lock.")
            yield
        finally:
            if lock_acquired:
                released = await redis_client.eval(
                    _RELEASE_LOCK_LUA, 1, WATCHLIST_MATCH_LOCK_KEY, lock_token
                )
                if not released:
                    logger.warning(
                        "Watchlist-match lock token mismatch on release: the %ss TTL likely "
                        "expired mid-run and was reacquired by another runner. Leaving it intact.",
                        lock_ttl,
                    )
            await redis_client.aclose()

    async def run_matching(self) -> None:
        started = time.monotonic()
        matched = created = pruned = 0
        try:
            async with self._concurrency_lock():
                async with AsyncSessionLocal() as db_session:
                    matched, created = await self._match_and_notify(db_session)
                    pruned = await self._prune(db_session)
                    await db_session.commit()
        except ConcurrencyLockError:
            logger.info("Watchlist matcher skipped: lock held by another run.")
            return
        except Exception as e:  # noqa: BLE001 — job boundary: log, don't propagate to the scheduler
            log_key_event(
                slog, "watchlist_match_run", success=False,
                duration_ms=(time.monotonic() - started) * 1000, error_message=str(e),
            )
            logger.error("Watchlist matcher run failed: %s", e, exc_info=True)
            return
        log_key_event(
            slog, "watchlist_match_run", success=True,
            duration_ms=(time.monotonic() - started) * 1000,
            matches=matched, created=created, pruned=pruned,
        )

    async def _match_and_notify(self, db_session: AsyncSession) -> tuple[int, int]:
        # Set-based match: enabled users' watchlists vs OUTSTANDING item_exchange/auction contracts
        # carrying an INCLUDED item of the watched type_id, at or under the (optional) max_price.
        stmt = (
            select(
                WatchlistItem.user_id,
                WatchlistItem.type_id,
                WatchlistItem.type_name,
                Contract.contract_id,
                Contract.price,
                Contract.type,
                Contract.start_location_name,
                _requests_items().label("requests_items"),
                # Queued for Discord only if the user has a working webhook right now. Set at
                # insert and never afterwards, so a webhook saved later receives no old matches.
                case((DiscordWebhook.id.is_not(None), DiscordAlertState.PENDING.value)).label(
                    "discord_state"
                ),
            )
            .join(User, User.id == WatchlistItem.user_id)
            .outerjoin(
                DiscordWebhook,
                and_(
                    DiscordWebhook.user_id == User.id,
                    DiscordWebhook.status == WebhookStatus.ACTIVE,
                ),
            )
            .join(ContractItem, ContractItem.type_id == WatchlistItem.type_id)
            .join(Contract, Contract.contract_id == ContractItem.contract_id)
            .where(
                User.watchlist_alerts_enabled.is_(True),
                ContractItem.is_included.is_(True),
                Contract.type.in_(sorted(ITEM_BEARING_CONTRACT_TYPES)),
                # "Outstanding" is the same question the contracts list asks, so it gets
                # the same answer: expiry catches only contracts that ran out of time,
                # while a contract someone ACCEPTED vanishes from ESI's public list still
                # carrying a future date_expired. Without the watermark that contract keeps
                # generating alerts for as long as two weeks after it was bought — every
                # one of them sending the reader to a listing that is gone. The tradeoff we
                # take in exchange is stated in still_listed_by_esi: a contract that
                # momentarily drops out of an ESI page reads as gone, so an alert for it can
                # be missed. One missed opportunity beats a fortnight of alerts nobody can act
                # on, which is what teaches a reader to ignore the feature entirely.
                # The date_completed check is inert against public-route data (ESI never sends
                # it) and is kept for character/corp contracts, which do carry it.
                outstanding_contract(),
                or_(WatchlistItem.max_price.is_(None), Contract.price <= WatchlistItem.max_price),
            )
            .distinct()
        )
        rows = (await db_session.execute(stmt)).all()
        if not rows:
            return 0, 0

        payloads = [
            {
                "user_id": r.user_id,
                "type": "watchlist_match",
                "message": _render_message(
                    r.type_name,
                    r.type,
                    r.price,
                    r.start_location_name,
                    requests_items=r.requests_items,
                ),
                "contract_id": r.contract_id,
                "watch_type_id": r.type_id,
                "price": r.price,
                "is_read": False,
                "discord_state": r.discord_state,
            }
            for r in rows
        ]

        created = 0
        for start in range(0, len(payloads), NOTIFICATION_INSERT_CHUNK):
            chunk = payloads[start : start + NOTIFICATION_INSERT_CHUNK]
            # The conflict target MUST restate the partial-index predicate (index_where) or Postgres
            # raises "no unique or exclusion constraint matching the ON CONFLICT specification". The
            # predicate MUST be a literal identical to the index DDL: a parameterized predicate
            # compiles to `type = $1`, which Postgres's partial-index implication check cannot match
            # against the index's literal predicate, so inference can fail.
            stmt_ins = (
                pg_insert(Notification)
                .values(chunk)
                .on_conflict_do_nothing(
                    index_elements=["user_id", "contract_id", "watch_type_id"],
                    index_where=text("type = 'watchlist_match'"),
                )
                .returning(Notification.id)
            )
            result = await db_session.execute(stmt_ins)
            created += len(result.fetchall())
        return len(rows), created

    async def _prune(self, db_session: AsyncSession) -> int:
        cutoff = self._now() - timedelta(days=self.settings.NOTIFICATION_RETENTION_DAYS)
        # "Outstanding" here MUST mean what it means in _match_and_notify, or the prune
        # deletes aged notifications the very next match run recreates.
        outstanding = select(Contract.contract_id).where(
            Contract.contract_id == Notification.contract_id,
            outstanding_contract(),
        )
        # Delete only aged rows whose target contract is no longer outstanding (no-resurrection guard).
        aged = locked_notification_ids(
            Notification.created_at < cutoff, ~outstanding.exists(), for_delete=True
        )
        stmt = delete(Notification).where(Notification.id.in_(aged))
        result = await db_session.execute(stmt)
        return result.rowcount
