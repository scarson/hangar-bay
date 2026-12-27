# ABOUTME: Hourly job that reads The Forge's sell orders from ESI and replaces the stored Jita prices.
# ABOUTME: A pull either replaces every price in one transaction or changes nothing.
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import Settings
from ..core.deadline import Deadline
from ..core.esi_client_class import ESIClient
from ..core.logging import get_logger, log_key_event
from ..db import AsyncSessionLocal
from ..models.market import MarketTypePrice
from .market_pricing import PriceLevel, SellOrderBook, TypeSupply

slog = get_logger(__name__)

# The Forge, the region Jita is in. ESI serves orders by region only.
FORGE_REGION_ID = 10000002

# The most of the refresh interval that a pull may take, so that it ends before the next one.
MAX_PULL_SHARE_OF_INTERVAL = 0.75


class PullRejectedError(Exception):
    """Raised when ESI answered every request but the result is not fit to replace the prices."""


class MarketPriceRefreshService:
    """Needs an ESI client of its own: each pull sets that client's deadline."""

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
            if await self._can_wait_for_the_next_run(started_at):
                return
            figures = await self._pull(started_at)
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

    async def _pull(self, started_at: datetime) -> dict[str, int]:
        """Read the market and store it, returning the figures to log."""
        self.esi_client.deadline = Deadline.after(
            self.settings.MARKET_PRICE_REFRESH_INTERVAL_SECONDS * MAX_PULL_SHARE_OF_INTERVAL
        )
        async with self.esi_client as client:
            averages = {
                row["type_id"]: row.get("average_price") for row in await client.get_market_prices()
            }
            if not averages:
                raise PullRejectedError("ESI sent no average prices")
            book, pages = await _read_order_book(client)
        supply = book.supply()

        # Opened only now: a pull takes minutes, and the API shares the connection pool.
        async with AsyncSessionLocal() as session:
            previous = await _stored_levels(session)
            if not supply or 2 * len(supply) < len(previous):
                raise PullRejectedError(
                    f"The pull priced {len(supply)} types and the one before it {len(previous)}"
                )
            await _replace_prices(session, supply, averages, started_at)
            await session.commit()
        return {
            "pages": pages,
            "orders": book.order_count,
            "types": len(supply),
            **_movement(previous, supply),
        }


async def _read_order_book(client: ESIClient) -> tuple[SellOrderBook, int]:
    """Every page of The Forge's sell orders, and how many there were.

    The total is taken from the page just read, because ESI rebuilds the book during a pull.
    """
    book = SellOrderBook()
    page, total_pages = 0, 1
    while page < total_pages:
        page += 1
        orders, total_pages = await client.get_region_sell_orders_page(FORGE_REGION_ID, page)
        book.add_page(orders)
    return book, page


async def _stored_levels(session: AsyncSession) -> dict[int, tuple[PriceLevel, ...]]:
    rows = await session.execute(select(MarketTypePrice.type_id, MarketTypePrice.sell_levels))
    return {type_id: levels for type_id, levels in rows}


async def _replace_prices(
    session: AsyncSession,
    supply: Mapping[int, TypeSupply],
    averages: Mapping[int, Decimal | None],
    priced_at: datetime,
) -> None:
    """Swap the whole table. Readers see the old prices until the caller commits."""
    await session.execute(delete(MarketTypePrice))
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
            for type_id, on_sale in supply.items()
        ],
    )


def _movement(
    previous: Mapping[int, tuple[PriceLevel, ...]], supply: Mapping[int, TypeSupply]
) -> dict[str, int]:
    """How many types cost over 2% more or less for one unit than in the last successful pull.

    Out of the types priced in both. This is the evidence for or against an hourly refresh.
    """
    compared = previous.keys() & supply.keys()
    moved = sum(
        1
        for type_id in compared
        if _moved(previous[type_id][0][0], supply[type_id].levels[0][0])
    )
    return {"types_moved": moved, "types_compared": len(compared)}


def _moved(old_price: Decimal, new_price: Decimal) -> bool:
    return 100 * abs(new_price - old_price) > 2 * old_price
