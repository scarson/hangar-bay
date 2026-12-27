# ABOUTME: Tests for turning ESI's order pages into Jita sell price levels, and for costing a quantity.
# ABOUTME: Expected figures are written out, never computed from the module's own constants.
import json
from decimal import Decimal

import pytest

from fastapi_app.services.market_pricing import SellOrderBook, cost_of_quantity

JITA = 60003760
AMARR = 60008494
TRITANIUM = 34
RIFTER = 587


def order(order_id, price, units, *, type_id=RIFTER, location_id=JITA, is_buy_order=False):
    return {
        "order_id": order_id,
        "type_id": type_id,
        "location_id": location_id,
        "is_buy_order": is_buy_order,
        "price": Decimal(price),
        "volume_remain": units,
        "volume_total": units,
    }


def book_of(*orders):
    book = SellOrderBook()
    book.add_page(orders)
    return book.prices()


def test_an_empty_book_prices_nothing():
    assert SellOrderBook().prices() == {}


def test_a_single_order_is_one_level_of_a_quarter_of_its_units():
    prices = book_of(order(1, "450000.50", 8))
    assert prices[RIFTER].levels == ((Decimal("450000.50"), 2),)
    assert prices[RIFTER].volume == 8
    assert prices[RIFTER].order_count == 1


def test_a_single_unit_on_sale_is_kept():
    assert book_of(order(1, "100", 1))[RIFTER].levels == ((Decimal("100"), 1),)


def test_only_sell_orders_at_jita_4_4_count():
    prices = book_of(
        order(1, "100", 4),
        order(2, "1", 4000, is_buy_order=True),
        order(3, "50", 4000, location_id=AMARR),
        order(4, "50", 4000, type_id=TRITANIUM, location_id=AMARR),
    )
    assert set(prices) == {RIFTER}
    assert prices[RIFTER].levels == ((Decimal("100"), 1),)
    assert prices[RIFTER].volume == 4


def test_an_order_seen_on_two_pages_counts_once():
    book = SellOrderBook()
    book.add_page([order(1, "100", 40), order(2, "110", 40)])
    book.add_page([order(2, "110", 40), order(3, "120", 40)])
    price = book.prices()[RIFTER]
    assert price.volume == 120
    assert price.order_count == 3
    assert book.orders_kept == 3


def test_orders_at_one_price_merge_into_a_level_but_count_separately():
    price = book_of(order(1, "100", 10), order(2, "100.00", 10), order(3, "200", 60))[RIFTER]
    assert price.levels == ((Decimal("100"), 20),)
    assert price.order_count == 3


def test_levels_run_cheapest_first_and_the_last_is_cut_at_a_quarter_of_the_units():
    price = book_of(order(1, "300", 60), order(2, "100", 5), order(3, "200", 35))[RIFTER]
    assert price.levels == ((Decimal("100"), 5), (Decimal("200"), 20))
    assert price.volume == 100


def test_the_retained_depth_rounds_up_to_a_whole_unit():
    assert book_of(order(1, "100", 5))[RIFTER].levels == ((Decimal("100"), 2),)


def test_an_order_with_nothing_left_to_buy_is_ignored():
    """It would give its type a price that no unit can be bought at, or no price level at all."""
    prices = book_of(order(1, "1", 0), order(2, "100", 4), order(3, "5", 0, type_id=TRITANIUM))
    assert set(prices) == {RIFTER}
    assert prices[RIFTER].levels == ((Decimal("100"), 1),)
    assert prices[RIFTER].order_count == 1


def test_types_are_kept_apart():
    prices = book_of(order(1, "100", 4), order(2, "5", 8, type_id=TRITANIUM))
    assert prices[RIFTER].levels == ((Decimal("100"), 1),)
    assert prices[TRITANIUM].levels == ((Decimal("5"), 2),)


def test_a_price_parsed_as_a_whole_number_is_still_an_exact_decimal():
    page = json.loads(
        '[{"order_id": 1, "type_id": 587, "location_id": 60003760, "is_buy_order": false,'
        ' "price": 100, "volume_remain": 4}]',
        parse_float=Decimal,
    )
    price = book_of(*page)[RIFTER].levels[0][0]
    assert isinstance(price, Decimal)
    assert price == 100


def test_a_quantity_inside_the_first_level_costs_that_price():
    assert cost_of_quantity(((Decimal("100"), 5), (Decimal("200"), 20)), 3) == Decimal("300")


def test_a_quantity_spanning_levels_takes_only_what_it_needs_from_the_last():
    levels = ((Decimal("100.10"), 5), (Decimal("200.20"), 20), (Decimal("300"), 9))
    assert cost_of_quantity(levels, 7) == Decimal("900.90")


def test_one_unit_costs_the_cheapest_order_whatever_the_rest_of_the_book_asks():
    price = book_of(order(1, "100000000", 100), order(2, "190000000", 9900))[RIFTER]
    assert cost_of_quantity(price.levels, 1) == Decimal("100000000")


def test_more_than_the_levels_hold_is_refused_rather_than_underpriced():
    with pytest.raises(ValueError):
        cost_of_quantity(((Decimal("100"), 5),), 6)
