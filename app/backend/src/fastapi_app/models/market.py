# ABOUTME: What each item type costs to buy at Jita, as of the last complete read of the order book.
# ABOUTME: One row per type on sale there; every row is replaced together, so they share one age.
from datetime import datetime
from decimal import Decimal
from typing import Any, List, Optional

from sqlalchemy import BigInteger, DateTime, Integer, Numeric
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class MarketTypePrice(Base):
    __tablename__ = 'market_type_prices'

    type_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    # [price, units] pairs, cheapest first, covering the cheapest quarter of the units on
    # sale. The price is a string, so that ISK never passes through a binary float.
    sell_levels: Mapped[List[Any]] = mapped_column(JSONB, nullable=False)
    # Units and orders in the whole book. 64-bit: Tritanium alone has 13 billion units on sale.
    sell_volume: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sell_order_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # ESI's own average, used to reject a manipulated order book. NULL when ESI has none,
    # which is not a price of zero (ESI-3).
    average_price: Mapped[Optional[Decimal]] = mapped_column(Numeric, nullable=True)
    # When the read of the order book started, the same in every row. The newest one in the
    # table is therefore the age of all of them, and an empty table means no prices yet.
    priced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    def __repr__(self):
        return f"<MarketTypePrice(type_id={self.type_id}, priced_at={self.priced_at})>"
