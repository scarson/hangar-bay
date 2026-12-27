# ABOUTME: Tests that Jita prices survive a round trip through PostgreSQL unchanged.
# ABOUTME: Prices must not pass through a binary float, and unit counts exceed 32 bits.
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from fastapi_app.models import MarketTypePrice

PRICED_AT = datetime(2026, 12, 27, 13, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_prices_and_64_bit_unit_counts_survive_a_round_trip(db_session):
    db_session.add(
        MarketTypePrice(
            type_id=34,
            sell_levels=[["1234567890123.45", 13_000_000_000], ["1234567890123.46", 1]],
            sell_volume=52_000_000_001,
            sell_order_count=812,
            average_price=Decimal("1234567890123.47"),
            priced_at=PRICED_AT,
        )
    )
    await db_session.commit()
    db_session.expunge_all()

    stored = (await db_session.execute(select(MarketTypePrice))).scalar_one()

    assert stored.sell_levels == [["1234567890123.45", 13_000_000_000], ["1234567890123.46", 1]]
    assert stored.sell_volume == 52_000_000_001
    assert stored.average_price == Decimal("1234567890123.47")
    assert stored.priced_at == PRICED_AT


@pytest.mark.asyncio
async def test_a_type_without_an_average_is_stored_as_unknown(db_session):
    db_session.add(
        MarketTypePrice(
            type_id=587, sell_levels=[["100", 1]], sell_volume=1, sell_order_count=1,
            average_price=None, priced_at=PRICED_AT,
        )
    )
    await db_session.commit()
    stored = (await db_session.execute(select(MarketTypePrice.average_price))).scalar_one()
    assert stored is None
