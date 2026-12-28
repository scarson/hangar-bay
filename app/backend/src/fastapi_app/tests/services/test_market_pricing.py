# ABOUTME: Tests for reducing ESI order pages to price levels, and for costing a quantity against them.
# ABOUTME: Expected values are written out, so a changed limit or rounding rule fails here.
from decimal import Decimal

import pytest

from fastapi_app.services.market_pricing import SellOrderBook, TypeSupply, cost_to_buy

JITA = 60003760
AMARR = 60008494
ROKH = 24688
TRITANIUM = 34

M = 1_000_000


def _order(order_id, price, units, *, type_id=ROKH, station=JITA, is_buy=False):
    """The fields of an ESI market order that the book reads."""
    return {
        "order_id": order_id,
        "type_id": type_id,
        "location_id": station,
        "is_buy_order": is_buy,
        "price": Decimal(price),
        "volume_remain": units,
    }


def _supply(*orders) -> dict[int, TypeSupply]:
    book = SellOrderBook()
    book.add_page(list(orders))
    return book.supply()


def test_only_sell_orders_at_jita_are_kept():
    assert _supply(
        _order(1, 100, 8),
        _order(2, 1, 8, station=AMARR),
        _order(3, 999, 8, is_buy=True),
    ) == {ROKH: TypeSupply(levels=((Decimal(100), 2),), units=8, order_count=1)}


def test_an_order_seen_on_two_pages_counts_once():
    book = SellOrderBook()
    book.add_page([_order(1, 100, 4), _order(2, 200, 4)])
    book.add_page([_order(2, 200, 4), _order(3, 300, 4)])
    assert book.supply()[ROKH] == TypeSupply(
        levels=((Decimal(100), 3),), units=12, order_count=3
    )


def test_orders_at_one_price_share_a_level_but_count_separately():
    assert _supply(_order(1, 100, 4), _order(2, 100, 4), _order(3, 200, 8))[ROKH] == TypeSupply(
        levels=((Decimal(100), 4),), units=16, order_count=3
    )


def test_levels_run_from_the_cheapest_and_the_last_is_cut_at_a_quarter_of_supply():
    supply = _supply(_order(1, 300, 25), _order(2, 100, 10), _order(3, 200, 65))
    assert supply[ROKH].levels == ((Decimal(100), 10), (Decimal(200), 15))


@pytest.mark.parametrize("on_sale, kept", [(1, 1), (4, 1), (5, 2), (8, 2), (9, 3)])
def test_the_kept_quarter_rounds_up_to_a_whole_unit(on_sale, kept):
    assert _supply(_order(1, 100, on_sale))[ROKH].levels == ((Decimal(100), kept),)


def test_each_type_has_its_own_supply():
    supply = _supply(_order(1, 100, 4), _order(2, 5, 13_000_000_000, type_id=TRITANIUM))
    assert supply[ROKH].units == 4
    assert supply[TRITANIUM] == TypeSupply(
        levels=((Decimal(5), 3_250_000_000),), units=13_000_000_000, order_count=1
    )


def test_an_order_with_nothing_left_is_not_on_sale():
    assert _supply(_order(1, 100, 0), _order(2, 5, 4, type_id=TRITANIUM)).keys() == {TRITANIUM}
    assert _supply(_order(1, 100, 0), _order(2, 200, 4))[ROKH].order_count == 1


def test_an_empty_book_has_no_types():
    assert SellOrderBook().supply() == {}


def test_prices_stay_exact():
    supply = _supply(_order(1, "0.1", 4), _order(2, "0.2", 4))
    assert cost_to_buy(supply[ROKH].levels, 2) == Decimal("0.2")
    assert supply[ROKH].levels == ((Decimal("0.1"), 2),)


# --- costing a quantity --------------------------------------------------------

LEVELS = ((Decimal(100), 10), (Decimal(200), 15))


@pytest.mark.parametrize(
    "quantity, cost",
    [
        (1, 100),
        (10, 1000),
        (11, 1200),
        (25, 4000),
    ],
)
def test_a_quantity_is_bought_from_the_cheapest_level_up(quantity, cost):
    assert cost_to_buy(LEVELS, quantity) == Decimal(cost)


def test_a_quantity_deeper_than_the_levels_has_no_cost():
    assert cost_to_buy(LEVELS, 26) is None


def test_overpriced_supply_does_not_change_the_cost_of_one_unit():
    """100 units at 100M under 9,900 at 190M: the cheapest 5% of supply averages 172M."""
    supply = _supply(_order(1, 100 * M, 100), _order(2, 190 * M, 9_900))
    assert cost_to_buy(supply[ROKH].levels, 1) == Decimal(100 * M)
