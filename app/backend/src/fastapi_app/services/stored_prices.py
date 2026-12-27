# ABOUTME: Reads Jita prices back from the database for appraising contracts.
# ABOUTME: The age belongs to the whole table, so it is read apart from any one type's price.
from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import MarketTypePrice
from .db_upsert import chunk_ids


async def newest_priced_at(db: AsyncSession) -> datetime | None:
    """When the stored prices were read from ESI, or None if none ever were."""
    return await db.scalar(select(func.max(MarketTypePrice.priced_at)))


async def prices_by_type(
    db: AsyncSession, type_ids: Iterable[int]
) -> dict[int, MarketTypePrice]:
    """The stored price of each of these types that has one."""
    prices: dict[int, MarketTypePrice] = {}
    for ids in chunk_ids(set(type_ids)):
        rows = await db.scalars(
            select(MarketTypePrice).where(MarketTypePrice.type_id.in_(ids))
        )
        prices.update((row.type_id, row) for row in rows)
    return prices
