# ABOUTME: Hourly job that reads The Forge's sell orders from ESI and replaces the stored Jita prices.
# ABOUTME: A pull either replaces every price in one transaction or changes nothing.
import asyncio
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import batched
from typing import Optional

import httpx
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..core.config import Settings
from ..core.esi_client_class import ESIClient
from ..core.logging import get_logger, log_key_event
from ..db import AsyncSessionLocal
from ..models.contracts import Contract
from ..models.market import MarketTypePrice
from .appraisal import AppraisalStatus, ItemReason, appraise
from .contract_service import live_item_bearing_contracts
from .market_pricing import SellOrderBook, TypeSupply

slog = get_logger(__name__)

# The Forge, the region Jita is in. ESI serves orders by region only.
FORGE_REGION_ID = 10000002

# The most of the refresh interval that a pull may take, so that it ends before the next one.
MAX_PULL_SHARE_OF_INTERVAL = 0.75

# What a commit may take, which is not part of the time allowed for the pull. Cut off half way
# it could take effect all the same, and the run would report prices it replaced as kept.
COMMIT_TIMEOUT_SECONDS = 60

# The most the measurement after a pull may take. The next pull waits for it.
COVERAGE_TIMEOUT_SECONDS = 300

# A pull is some 300 requests in a row, so one dropped connection must not cost all of them.
CONNECTION_ATTEMPTS = 3
RECONNECT_WAIT_SECONDS = 2.0

# Rows per insert. Other work in the process gets a turn between two of them.
INSERT_BATCH_SIZE = 1000

# Contracts appraised at a time, which limits how many are in memory at once.
APPRAISAL_BATCH_SIZE = 500

# The rules that can deny an item a price. An excluded rig is not one of them.
_REJECTIONS = [reason for reason in ItemReason if reason is not ItemReason.RIG_NOT_COUNTED]


class PullRejectedError(Exception):
    """Raised when ESI answered every request but the result is not fit to replace the prices."""


class MarketPriceRefreshService:
    """Needs an ESI client of its own, which it opens and closes with each pull."""

    def __init__(
        self,
        esi_client: ESIClient,
        settings: Settings,
        now_fn: Optional[Callable[[], datetime]] = None,
    ):
        self.esi_client = esi_client
        self.settings = settings
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._is_first_run = True

    async def run_refresh(self) -> None:
        """Pull once and log the outcome. A pull that fails leaves the stored prices alone."""
        started_at = self._now()
        started = time.perf_counter()
        try:
            # Around the database work too, which an ESI client's deadline would not limit.
            async with asyncio.timeout(
                self.settings.MARKET_PRICE_REFRESH_INTERVAL_SECONDS * MAX_PULL_SHARE_OF_INTERVAL
            ) as time_limit:
                if await self._can_wait_for_the_next_run(started_at):
                    return
                figures = await self._pull(started_at, time_limit)
        except Exception as error:  # noqa: BLE001 — job boundary: whatever failed, the old prices stay
            log_key_event(
                slog, "market_price_refresh", success=False,
                duration_ms=(time.perf_counter() - started) * 1000,
                error_message=f"{type(error).__name__}: {error}",
                exc_info=True,
            )
            return
        log_key_event(
            slog, "market_price_refresh", success=True,
            duration_ms=(time.perf_counter() - started) * 1000,
            **figures,
        )
        await self._report_appraisal_coverage(started_at)

    async def _report_appraisal_coverage(self, prices_as_of: datetime) -> None:
        """Log how the appraisal rules fare on every live ship contract. Never raises.

        An observation about the prices just stored, so failing to take it is not a failure
        of the refresh.
        """
        started = time.perf_counter()
        try:
            async with asyncio.timeout(COVERAGE_TIMEOUT_SECONDS):
                figures = await _measure_appraisal_coverage(prices_as_of, self._now())
        except Exception as error:  # noqa: BLE001 — see the docstring
            log_key_event(
                slog, "market_appraisal_coverage", success=False,
                duration_ms=(time.perf_counter() - started) * 1000,
                error_message=f"{type(error).__name__}: {error}",
                exc_info=True,
            )
            return
        log_key_event(
            slog, "market_appraisal_coverage", success=True,
            duration_ms=(time.perf_counter() - started) * 1000,
            **figures,
        )

    async def _can_wait_for_the_next_run(self, now: datetime) -> bool:
        """Whether this process has just started and found prices from its predecessor.

        Asked once per process. Asked every time, it would skip every second run, because
        runs one interval apart find prices a moment younger than that.
        """
        if not self._is_first_run:
            return False
        self._is_first_run = False
        async with AsyncSessionLocal() as session:
            priced_at = await session.scalar(select(func.max(MarketTypePrice.priced_at)))
        if priced_at is None:
            return False
        interval = timedelta(seconds=self.settings.MARKET_PRICE_REFRESH_INTERVAL_SECONDS)
        if now - priced_at >= interval:
            return False
        slog.info("market_price_refresh_skipped", priced_at=priced_at.isoformat())
        return True

    async def _pull(self, started_at: datetime, time_limit: asyncio.Timeout) -> dict[str, int]:
        """Read the market and store it, returning the figures to log."""
        async with self.esi_client as client:
            averages = {
                row["type_id"]: row.get("average_price")
                for row in await _with_reconnects(client.get_market_prices)
            }
            if not any(average is not None and average > 0 for average in averages.values()):
                raise PullRejectedError("ESI sent no average prices")
            supply, figures = await _read_supply(client)

        # Opened only now: reading the market takes a minute or more, and the API shares the connection pool.
        async with AsyncSessionLocal() as session:
            previous = await _stored_unit_prices(session)
            if not supply or 2 * len(supply) < len(previous):
                raise PullRejectedError(
                    f"The pull priced {len(supply)} types and the one before it {len(previous)}"
                )
            # Before the commit, so that nothing can fail once the prices are replaced.
            figures |= _movement(previous, supply)
            await _replace_prices(session, supply, averages, started_at)
            time_limit.reschedule(asyncio.get_running_loop().time() + COMMIT_TIMEOUT_SECONDS)
            await session.commit()
        return figures


async def _read_supply(client: ESIClient) -> tuple[dict[int, TypeSupply], dict[str, int]]:
    """What is on sale at Jita by type, and the size of the pull that found it.

    The page total is taken from the page just read, because ESI rebuilds the book during a
    pull. A page within that total always holds orders, so an empty one is a fault.
    """
    book = SellOrderBook()
    page, total_pages = 0, 1
    while page < total_pages:
        page += 1
        orders, total_pages = await _with_reconnects(
            client.get_region_sell_orders_page, FORGE_REGION_ID, page
        )
        if not orders:
            raise PullRejectedError(f"Page {page} is empty, of {total_pages}")
        book.add_page(orders)
    supply = book.supply()
    return supply, {"pages": page, "orders": book.order_count, "types": len(supply)}


async def _with_reconnects[**P, T](
    request: Callable[P, Awaitable[T]], *args: P.args, **kwargs: P.kwargs
) -> T:
    """Repeat a request that got no answer, CONNECTION_ATTEMPTS times in all.

    The client itself repeats a server error, a refused connection and an answer that is slow
    to come. This adds the rest, chiefly a connection that ESI closed or was slow to open.
    """
    for _ in range(CONNECTION_ATTEMPTS - 1):
        try:
            return await request(*args, **kwargs)
        except httpx.TransportError as error:
            slog.warning("market_price_connection_dropped", error_type=type(error).__name__)
            await asyncio.sleep(RECONNECT_WAIT_SECONDS)
    return await request(*args, **kwargs)


async def _stored_unit_prices(session: AsyncSession) -> dict[int, Decimal]:
    """What one unit of each type cost at the last successful pull."""
    rows = await session.execute(select(MarketTypePrice.type_id, MarketTypePrice.sell_levels))
    return {type_id: levels[0][0] for type_id, levels in rows}


async def _replace_prices(
    session: AsyncSession,
    supply: Mapping[int, TypeSupply],
    averages: Mapping[int, Decimal | None],
    priced_at: datetime,
) -> None:
    """Swap the whole table. Readers see the old prices until the caller commits."""
    await session.execute(delete(MarketTypePrice))
    for batch in batched(supply.items(), INSERT_BATCH_SIZE):
        await session.execute(
            insert(MarketTypePrice),
            [
                {
                    "type_id": type_id,
                    "sell_levels": on_sale.levels,
                    "sell_volume": on_sale.units,
                    "sell_order_count": on_sale.order_count,
                    "average_price": averages.get(type_id),
                    "priced_at": priced_at,
                }
                for type_id, on_sale in batch
            ],
            # Otherwise a missing average is left out of its row, and rows of a different
            # shape cannot share a statement.
            execution_options={"render_nulls": True},
        )


def _movement(
    previous: Mapping[int, Decimal], supply: Mapping[int, TypeSupply]
) -> dict[str, int]:
    """How many types cost over 2% more or less for one unit than in the last successful pull.

    Out of the types priced in both. This is the evidence for or against an hourly refresh.
    """
    compared = previous.keys() & supply.keys()
    moved = sum(
        1
        for type_id in compared
        if _moved(previous[type_id], supply[type_id].levels[0][0])
    )
    return {"types_moved": moved, "types_compared": len(compared)}


def _moved(old_price: Decimal, new_price: Decimal) -> bool:
    return 100 * abs(new_price - old_price) > 2 * old_price


async def _measure_appraisal_coverage(prices_as_of: datetime, now: datetime) -> dict[str, object]:
    """Counts over live ship contracts: all, complete, comparable, and item rows per rejection."""
    contracts = complete = comparable = 0
    rejected: Counter[ItemReason] = Counter()
    async with AsyncSessionLocal() as session:
        # One snapshot for all batches. Ingestion decides which contracts are still listed, so
        # a commit of its own between two batches would mix the contracts of two sweeps.
        await session.connection(
            execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True}
        )
        async for batch in _live_ship_contracts(session):
            prices = await _prices_of(
                session, {item.type_id for contract in batch for item in contract.items}
            )
            for contract in batch:
                result = appraise(
                    contract=contract,
                    items=contract.items,
                    prices=prices,
                    prices_as_of=prices_as_of,
                    still_listed=True,  # the query selects no others
                    now=now,
                )
                contracts += 1
                complete += result.status is AppraisalStatus.COMPLETE
                comparable += (
                    result.ask_to_value is not None or result.buyout_to_value is not None
                )
                rejected.update(item.unpriced_reason for item in result.items.values())
    return {
        "contracts": contracts,
        "complete": complete,
        "comparable": comparable,
        "rejected_rows": {reason.value: rejected[reason] for reason in _REJECTIONS},
    }


async def _live_ship_contracts(session: AsyncSession) -> AsyncIterator[Sequence[Contract]]:
    """Every live ship contract with its items, a batch at a time."""
    last_id = 0
    while True:
        batch = (
            await session.scalars(
                select(Contract)
                .where(
                    *live_item_bearing_contracts(),
                    Contract.is_ship_contract.is_(True),
                    Contract.contract_id > last_id,
                )
                .order_by(Contract.contract_id)
                .limit(APPRAISAL_BATCH_SIZE)
                .options(selectinload(Contract.items))
            )
        ).all()
        if not batch:
            return
        last_id = batch[-1].contract_id
        yield batch
        session.expunge_all()


async def _prices_of(
    session: AsyncSession, type_ids: Iterable[int]
) -> dict[int, MarketTypePrice]:
    # Bound as one array, because a batch has no limit on its types and asyncpg has one on
    # the values in a statement.
    rows = await session.scalars(
        select(MarketTypePrice).where(MarketTypePrice.type_id == func.any(list(type_ids)))
    )
    return {row.type_id: row for row in rows}
