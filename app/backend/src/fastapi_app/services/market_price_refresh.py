# ABOUTME: The hourly job that reads The Forge's order book and replaces the stored Jita prices.
# ABOUTME: A read that is not whole is discarded, so the last good prices stay; it then logs coverage.
import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from typing import Any

import httpx
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload

from ..core.config import Settings
from ..core.deadline import Deadline
from ..core.esi_client_class import ESIClient
from ..core.esi_governor import EsiGovernor
from ..core.exceptions import ESIRequestFailedError
from ..core.logging import get_logger, log_key_event
from ..db import AsyncSessionLocal
from ..models import Contract, ContractItem, MarketTypePrice
from .appraisal import Appraisal, AppraisalStatus, appraise
from .contract_service import live_item_bearing_contracts
from .market_pricing import SellOrderBook, SellPrices, levels_for_storage
from .stored_prices import newest_priced_at, prices_by_type

logger = get_logger(__name__)

# The region Jita is in.
THE_FORGE_REGION_ID = 10000002

# A read may use this much of the interval, so that it is over before the next is due.
MAX_READ_SHARE_OF_INTERVAL = 0.75

# A read is some 300 requests in a row, and one dropped connection must not cost it all.
CONNECTION_ATTEMPTS = 3
RECONNECT_WAIT_SECONDS = 2.0

# A price that moved by more than this between two reads counts as moved in the log.
MOVEMENT_THRESHOLD = Decimal("0.02")

# Few enough that the event loop is never held for long while rows are prepared.
ROWS_PER_INSERT = 1000
CONTRACTS_PER_BATCH = 200


class IncompleteReadError(Exception):
    """Raised when what ESI returned cannot be trusted to replace the stored prices."""


@dataclass(frozen=True)
class _MarketRead:
    """One whole read of the order book, with ESI's average prices."""

    prices: Mapping[int, SellPrices]
    averages: Mapping[int, Decimal]
    pages: int
    orders_kept: int


@dataclass(frozen=True)
class _Movement:
    """How the price of one unit changed since the previous read."""

    types_priced_before: int
    types_priced_both_times: int
    types_moved: int


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class MarketPriceRefreshService:
    """Keeps `market_type_prices` holding one recent, complete read of Jita's sell orders."""

    def __init__(
        self,
        settings: Settings,
        governor: EsiGovernor,
        http_client: httpx.AsyncClient | None = None,
    ):
        self.settings = settings
        # No patience with ESI's rate limits: contract ingestion needs what is left more, and
        # prices can wait for the next hour. A client of its own, because a client carries
        # the deadline of the work it is doing.
        self.esi_client = ESIClient(
            settings, http_client=http_client, governor=governor, rate_limit_wait_budget=0.0
        )
        self._has_run = False

    async def run_refresh(self) -> None:
        """Read the market and replace the stored prices, or leave them and log why."""
        started_at = _utc_now()
        if not self._has_run and await self._prices_are_recent(started_at):
            self._has_run = True
            logger.info("Market price refresh skipped: the stored prices are recent.")
            return
        self._has_run = True

        timer = time.perf_counter()
        try:
            market = await self._read_market()
            movement = await self._replace_prices(market, started_at)
        except (ESIRequestFailedError, httpx.RequestError, IncompleteReadError) as error:
            log_key_event(
                logger,
                "market_price_refresh",
                success=False,
                duration_ms=(time.perf_counter() - timer) * 1000,
                error_message=f"{type(error).__name__}: {error}",
            )
            return
        log_key_event(
            logger,
            "market_price_refresh",
            success=True,
            duration_ms=(time.perf_counter() - timer) * 1000,
            pages=market.pages,
            orders_kept=market.orders_kept,
            types_priced=len(market.prices),
            types_priced_before=movement.types_priced_before,
            types_priced_both_times=movement.types_priced_both_times,
            types_moved=movement.types_moved,
        )
        await self._log_appraisal_coverage()

    async def _prices_are_recent(self, now: datetime) -> bool:
        """Were the prices read less than one interval ago?

        Asked only after a restart. Scheduled runs are one interval apart give or take a
        moment, so asking every time would now and then skip one and double the age.
        """
        async with AsyncSessionLocal() as db:
            priced_at = await newest_priced_at(db)
        interval = timedelta(seconds=self.settings.MARKET_PRICE_REFRESH_INTERVAL_SECONDS)
        return priced_at is not None and now - priced_at < interval

    def _start_deadline(self) -> None:
        self.esi_client.deadline = Deadline.after(
            MAX_READ_SHARE_OF_INTERVAL * self.settings.MARKET_PRICE_REFRESH_INTERVAL_SECONDS
        )

    async def _read_market(self) -> _MarketRead:
        """Read ESI's averages, then every page of sell orders. Raises if any part fails."""
        self._start_deadline()
        async with self.esi_client:
            averages = await _with_reconnects(self.esi_client.get_market_prices)
            if not averages:
                raise IncompleteReadError("ESI returned no average prices")
            book, pages = await self._read_order_book()
        prices = await asyncio.to_thread(book.prices)
        return _MarketRead(prices, averages, pages, book.orders_kept)

    async def _read_order_book(self) -> tuple[SellOrderBook, int]:
        """The whole book and its number of pages.

        ESI rebuilds the list every five minutes, so its length can change between pages.
        Each page's own total is followed. When the list has just become one page shorter,
        the last page promised is a 404, which ends the read. Any other 404 is a failure.
        """
        book = SellOrderBook()
        page = total_pages = 1
        while page <= total_pages:
            try:
                orders, total_pages = await _with_reconnects(
                    partial(
                        self.esi_client.get_region_orders_page, THE_FORGE_REGION_ID, page
                    )
                )
            except ESIRequestFailedError as error:
                if error.status_code == 404 and 1 < page == total_pages:
                    break
                raise
            book.add_page(orders)
            page += 1
        return book, page - 1

    async def _replace_prices(self, market: _MarketRead, priced_at: datetime) -> _Movement:
        """Swap every stored price for the new ones in one transaction, or raise."""
        async with AsyncSessionLocal() as db, db.begin():
            previous = await _unit_prices(db)
            if not market.prices:
                raise IncompleteReadError("no type is on sale at Jita")
            if 2 * len(market.prices) < len(previous):
                raise IncompleteReadError(
                    f"only {len(market.prices)} types priced, {len(previous)} before"
                )
            await db.execute(delete(MarketTypePrice))
            for rows in _rows_in_batches(market, priced_at):
                await db.execute(insert(MarketTypePrice), rows)
        return _movement_since(previous, market.prices)

    async def _log_appraisal_coverage(self) -> None:
        """Log what the new prices make of the live ship contracts. Never raises.

        It is an observation about prices already stored, so failing to take it must not
        make their refresh look failed.
        """
        timer = time.perf_counter()
        try:
            async with AsyncSessionLocal() as db:
                counts, rejected_rows = await _appraisal_coverage(db)
        except Exception:
            logger.warning(
                "Failed to measure how many contracts the new prices can appraise.",
                exc_info=True,
            )
            return
        log_key_event(
            logger,
            "market_appraisal_coverage",
            success=True,
            duration_ms=(time.perf_counter() - timer) * 1000,
            live_ship_contracts=counts["live"],
            complete=counts["complete"],
            comparable=counts["comparable"],
            rejected_rows=dict(rejected_rows),
        )


async def _with_reconnects[T](request: Callable[[], Awaitable[T]]) -> T:
    """Make a request again if the connection broke, up to CONNECTION_ATTEMPTS in all.

    The client retries timeouts and server errors itself, but not a connection that was
    dropped or never opened in time.
    """
    for _ in range(CONNECTION_ATTEMPTS - 1):
        try:
            return await request()
        except httpx.TransportError as error:
            logger.warning(
                "Connection to ESI failed while reading the market; trying again.",
                error=type(error).__name__,
            )
            await asyncio.sleep(RECONNECT_WAIT_SECONDS)
    return await request()


async def _unit_prices(db: AsyncSession) -> dict[int, Decimal]:
    """The stored price of the cheapest unit of each type."""
    rows = await db.execute(
        select(MarketTypePrice.type_id, MarketTypePrice.sell_levels[(0, 0)].astext)
    )
    return {type_id: Decimal(price) for type_id, price in rows}


def _rows_in_batches(
    market: _MarketRead, priced_at: datetime
) -> Iterator[list[dict[str, Any]]]:
    type_ids = list(market.prices)
    for start in range(0, len(type_ids), ROWS_PER_INSERT):
        yield [
            {
                "type_id": type_id,
                "sell_levels": levels_for_storage(market.prices[type_id].levels),
                "sell_volume": market.prices[type_id].volume,
                "sell_order_count": market.prices[type_id].order_count,
                "average_price": market.averages.get(type_id),
                "priced_at": priced_at,
            }
            for type_id in type_ids[start : start + ROWS_PER_INSERT]
        ]


def _movement_since(
    previous: Mapping[int, Decimal], prices: Mapping[int, SellPrices]
) -> _Movement:
    in_both = previous.keys() & prices.keys()
    moved = sum(
        abs(prices[type_id].levels[0][0] - previous[type_id])
        > MOVEMENT_THRESHOLD * previous[type_id]
        for type_id in in_both
    )
    return _Movement(len(previous), len(in_both), moved)


async def _appraisal_coverage(db: AsyncSession) -> tuple[Counter[str], Counter[str]]:
    """Appraise every live ship contract, counting outcomes and the rows each rule rejected."""
    prices_as_of = await newest_priced_at(db)
    live_ship_contracts = (
        select(Contract.contract_id)
        .where(Contract.is_ship_contract.is_(True), *live_item_bearing_contracts())
    )
    contract_ids = list(await db.scalars(live_ship_contracts))
    counts: Counter[str] = Counter(live=len(contract_ids))
    rejected_rows: Counter[str] = Counter()
    for start in range(0, len(contract_ids), CONTRACTS_PER_BATCH):
        contracts = await _contracts_to_appraise(
            db, contract_ids[start : start + CONTRACTS_PER_BATCH]
        )
        prices = await prices_by_type(
            db, {item.type_id for contract in contracts for item in contract.items}
        )
        for contract in contracts:
            appraisal = appraise(
                contract, contract.items, prices,
                prices_as_of=prices_as_of, still_listed=True, now=_utc_now(),
            )
            counts["complete"] += appraisal.status == AppraisalStatus.COMPLETE
            counts["comparable"] += _is_comparable(appraisal)
            rejected_rows.update(
                outcome.rejected_by.value
                for outcome in appraisal.items.values()
                if outcome.rejected_by is not None
            )
        # Only one batch of contracts and their items is ever held in memory.
        db.expunge_all()
    return counts, rejected_rows


async def _contracts_to_appraise(
    db: AsyncSession, contract_ids: list[int]
) -> list[Contract]:
    """These contracts and their items, with only the columns an appraisal reads."""
    contracts = await db.scalars(
        select(Contract)
        .where(Contract.contract_id.in_(contract_ids))
        .options(
            load_only(
                Contract.type, Contract.price, Contract.buyout, Contract.date_expired,
                Contract.item_processing_status, Contract.enrichment_version,
            ),
            selectinload(Contract.items).load_only(
                ContractItem.contract_id, ContractItem.type_id, ContractItem.quantity,
                ContractItem.is_included, ContractItem.is_blueprint_copy,
                ContractItem.category_id, ContractItem.group_id, ContractItem.market_group_id,
            ),
        )
    )
    return list(contracts)


def _is_comparable(appraisal: Appraisal) -> bool:
    return appraisal.ask_to_value is not None or appraisal.buyout_to_value is not None
