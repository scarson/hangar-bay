# ABOUTME: Tests that stored market prices come back from Postgres exactly as they were written.
# ABOUTME: Covers the price-level column's string encoding and 64-bit unit counts.
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text

from fastapi_app.models import MarketTypePrice

pytestmark = pytest.mark.asyncio

PRICED_AT = datetime(2026, 12, 27, 13, 0, tzinfo=timezone.utc)


async def _store(db_session, **overrides) -> MarketTypePrice:
    values = {
        "type_id": 34,
        "sell_levels": ((Decimal("3.99"), 3_250_000_000), (Decimal("4.05"), 1)),
        "sell_volume": 13_000_000_000,
        "sell_order_count": 412,
        "average_price": Decimal("4.01"),
        "priced_at": PRICED_AT,
    }
    db_session.add(MarketTypePrice(**values | overrides))
    await db_session.commit()
    db_session.expunge_all()
    return await db_session.get(MarketTypePrice, 34)


async def test_a_price_row_survives_a_round_trip_unchanged(db_session):
    stored = await _store(db_session)
    assert stored.sell_levels == ((Decimal("3.99"), 3_250_000_000), (Decimal("4.05"), 1))
    assert all(isinstance(price, Decimal) for price, _ in stored.sell_levels)
    assert stored.sell_volume == 13_000_000_000
    assert stored.sell_order_count == 412
    assert stored.average_price == Decimal("4.01")
    assert stored.priced_at == PRICED_AT


async def test_level_prices_are_stored_as_text_so_no_float_can_round_them(db_session):
    """This price has more digits than a double holds, so a JSON number would lose some."""
    price = Decimal("123456789012345678.91")
    stored = await _store(db_session, sell_levels=((price, 1),))
    assert stored.sell_levels == ((price, 1),)
    raw = await db_session.scalar(text("SELECT sell_levels::text FROM market_type_prices"))
    assert raw == '[["123456789012345678.91", 1]]'


async def test_a_type_can_have_no_average_price(db_session):
    stored = await _store(db_session, average_price=None)
    assert stored.average_price is None
