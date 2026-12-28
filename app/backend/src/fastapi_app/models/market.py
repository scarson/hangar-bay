# ABOUTME: Jita sell prices per type, replaced as a whole by each successful price refresh.
# ABOUTME: Defines the column type that keeps price levels exact inside a JSONB value.
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import BigInteger, DateTime, Integer, Numeric
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from ..db import Base


class PriceLevels(TypeDecorator):
    """(price, units) pairs, stored as JSON with each price as text.

    A JSON number is read back as a binary float, which cannot hold every ISK amount exactly.
    """

    impl = JSONB
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return [[str(price), units] for price, units in value]

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return tuple((Decimal(price), units) for price, units in value)


class MarketTypePrice(Base):
    """What one type costs at Jita.

    Every row holds the same `priced_at`, the time the refresh that wrote it started. The newest
    one in the table is therefore the age of all prices, and an empty table means none were ever
    loaded, whichever types are asked for.
    """

    __tablename__ = "market_type_prices"

    type_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    # The cheapest quarter of the units on sale (services/market_pricing.py).
    sell_levels: Mapped[tuple[tuple[Decimal, int], ...]] = mapped_column(
        PriceLevels, nullable=False
    )
    # Every unit on sale. Some types have more than 2^31.
    sell_volume: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sell_order_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # ESI's average across all regions. NULL when ESI gives none, which is not zero (ESI-3).
    average_price: Mapped[Optional[Decimal]] = mapped_column(Numeric, nullable=True)
    priced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    def __repr__(self):
        return f"<MarketTypePrice(type_id={self.type_id}, priced_at={self.priced_at})>"
