# ABOUTME: Tests for the rules that turn a contract's items and Jita prices into a value and a comparison.
# ABOUTME: Contract shapes are ones seen in the design's sample of live contracts; no database is involved.
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import count

import pytest

from fastapi_app.models import Contract, ContractItem, MarketTypePrice
from fastapi_app.services.appraisal import Appraisal, _ratio, appraise
from fastapi_app.services.market_pricing import SellOrderBook

NOW = datetime(2026, 12, 27, 13, 0, tzinfo=timezone.utc)
M = 1_000_000

SHIP, MODULE, BLUEPRINT, CARGO = 6, 7, 9, 2
RIG_ARMOR = 773

HULL, RIG, RIG_2, GUN, BOX, SCROLL, ABYSSAL = 587, 31000, 31001, 2873, 3467, 691, 47408

_record_ids = count(1)


def _item(type_id, quantity=1, *, category=MODULE, group=1, offered=True, market_group=1, copy=None):
    return ContractItem(
        record_id=next(_record_ids),
        type_id=type_id,
        quantity=quantity,
        is_included=offered,
        is_blueprint_copy=copy,
        category_id=category,
        group_id=group,
        market_group_id=market_group,
    )


def _hull(quantity=1, type_id=HULL):
    return _item(type_id, quantity, category=SHIP, group=25)


def _rig(type_id=RIG, quantity=1, group=RIG_ARMOR):
    return _item(type_id, quantity, group=group)


def _blueprint(copy=True):
    return _item(SCROLL, category=BLUEPRINT, group=105, copy=copy)


def _abyssal():
    return _item(ABYSSAL, group=60, market_group=None)


def _contract(**overrides):
    fields = {
        "contract_id": 1,
        "type": "item_exchange",
        "price": Decimal(90 * M),
        "buyout": None,
        "date_expired": NOW + timedelta(days=1),
        "item_processing_status": "COMPLETED",
    }
    return Contract(**fields | overrides)


def _on_sale(type_id, *orders, average):
    """The stored price of a type, reduced from (price, units) orders as the refresh does it."""
    book = SellOrderBook()
    book.add_page(
        {
            "order_id": number,
            "type_id": type_id,
            "location_id": 60003760,
            "is_buy_order": False,
            "price": Decimal(price),
            "volume_remain": units,
        }
        for number, (price, units) in enumerate(orders)
    )
    supply = book.supply()[type_id]
    return MarketTypePrice(
        type_id=type_id,
        sell_levels=supply.levels,
        sell_volume=supply.units,
        sell_order_count=supply.order_count,
        average_price=None if average is None else Decimal(average),
    )


def _plenty(type_id, price):
    """A type with a deep market at one price, which is also its average."""
    return _on_sale(type_id, *[(price, 100)] * 5, average=price)


MARKET = (_plenty(HULL, 100 * M), _plenty(RIG, 10 * M), _plenty(RIG_2, 15 * M), _plenty(GUN, 5 * M),
          _plenty(BOX, 9_576))


def _appraise(items, *, market=MARKET, still_listed=True, prices_as_of=NOW, **contract) -> Appraisal:
    return appraise(
        contract=_contract(**contract),
        items=items,
        prices={price.type_id: price for price in market},
        prices_as_of=prices_as_of,
        still_listed=still_listed,
        now=NOW,
    )


def _comparisons(result: Appraisal) -> tuple:
    return (
        result.ask_to_value,
        result.ask_to_value_with_rigs,
        result.buyout_to_value,
        result.buyout_to_value_with_rigs,
    )


NO_COMPARISON = (None, None, None, None)


# --- whole contracts --------------------------------------------------------------


def test_a_single_hull_is_compared_with_its_jita_price():
    hull = _hull()
    result = _appraise([hull])
    assert (result.status, result.reasons, result.basis) == ("complete", (), "jita_sell")
    assert result.item_value == 100 * M
    assert result.priced_subtotal is None
    assert result.ask_to_value == Decimal("0.9")
    assert (result.priced_rows, result.unpriced_rows) == (1, 0)
    assert result.prices_as_of == NOW
    assert result.items[hull.record_id].unit_price == 100 * M
    assert result.items[hull.record_id].unpriced_reason is None


def test_a_hull_with_rigs_and_modules_is_valued_with_and_without_the_rigs():
    rig = _rig()
    result = _appraise([_hull(), rig, _rig(RIG_2), _item(GUN, 2)], price=Decimal(108 * M))
    assert (result.status, result.reasons) == ("complete", ())
    assert result.item_value == 110 * M
    assert (result.excluded_rig_rows, result.excluded_rig_value) == (2, 25 * M)
    assert result.item_value_with_rigs == 135 * M
    assert _comparisons(result) == (Decimal(108) / 110, Decimal("0.8"), None, None)
    assert (result.priced_rows, result.unpriced_rows) == (2, 0)
    assert result.items[rig.record_id].unit_price == 10 * M
    assert result.items[rig.record_id].unpriced_reason == "rig_not_counted"


def test_rigs_sold_without_a_ship_are_priced_like_anything_else():
    result = _appraise([_rig(quantity=2)], price=Decimal(20 * M))
    assert (result.status, result.item_value, result.ask_to_value) == ("complete", 20 * M, 1)
    assert (result.excluded_rig_rows, result.excluded_rig_value) == (0, None)
    assert result.item_value_with_rigs is None


def test_a_requested_ship_does_not_make_rigs_part_of_a_fit():
    wanted = _item(HULL, category=SHIP, group=25, offered=False)
    result = _appraise([_rig(), wanted])
    assert (result.item_value, result.excluded_rig_rows) == (10 * M, 0)


@pytest.mark.parametrize(
    "group",
    [773, 774, 775, 776, 777, 778, 779, 781, 782, 786, 896, 904, 1232, 1233, 1234, 1308, 5140],
)
def test_every_rig_group_is_recognised(group):
    assert _appraise([_hull(), _rig(group=group)]).excluded_rig_rows == 1


def test_a_rig_without_a_price_only_costs_the_figures_with_rigs():
    unsold = _rig(type_id=31999)
    result = _appraise([_hull(), _rig(), unsold])
    assert (result.status, result.item_value) == ("complete", 100 * M)
    assert result.excluded_rig_rows == 2
    assert result.excluded_rig_value is None
    assert result.item_value_with_rigs is None
    assert _comparisons(result) == (Decimal("0.9"), None, None, None)
    assert result.items[unsold.record_id].unit_price is None
    assert result.items[unsold.record_id].unpriced_reason == "rig_not_counted"
    assert result.reasons == ()


def test_an_abyssal_module_leaves_only_a_subtotal():
    abyssal = _abyssal()
    result = _appraise([_hull(), _rig(), abyssal])
    assert (result.status, result.reasons) == ("partial", ("not_on_market",))
    assert (result.item_value, result.priced_subtotal) == (None, 100 * M)
    assert result.excluded_rig_value == 10 * M
    assert result.item_value_with_rigs is None
    assert _comparisons(result) == NO_COMPARISON
    assert (result.priced_rows, result.unpriced_rows) == (1, 1)
    assert result.items[abyssal.record_id].unpriced_reason == "not_on_market"


def test_a_ship_priced_only_through_its_rigs_has_no_value():
    result = _appraise([_hull(type_id=23773), _rig()])
    assert (result.status, result.reasons) == ("none", ("no_jita_sell_orders",))
    assert (result.item_value, result.priced_subtotal) == (None, None)
    assert (result.priced_rows, result.unpriced_rows, result.excluded_rig_rows) == (0, 1, 1)


def test_an_orca_for_one_isk_and_494_plex_is_not_a_bargain():
    result = _appraise([_hull(), _item(44992, 494, offered=False)], price=Decimal(1))
    assert (result.status, result.item_value) == ("complete", 100 * M)
    assert result.reasons == ("items_requested",)
    assert _comparisons(result) == NO_COMPARISON
    assert (result.priced_rows, result.unpriced_rows) == (1, 0)


def test_a_blueprint_set_with_one_container_is_not_worth_the_container():
    result = _appraise([_blueprint(), _blueprint(), _item(BOX)], price=Decimal(48 * M))
    assert (result.status, result.reasons) == ("partial", ("blueprint",))
    assert (result.item_value, result.priced_subtotal) == (None, 9_576)
    assert _comparisons(result) == NO_COMPARISON
    assert (result.priced_rows, result.unpriced_rows) == (1, 2)


def test_a_contract_that_only_asks_for_items_has_no_value():
    result = _appraise([_item(HULL, offered=False)])
    assert (result.status, result.reasons) == ("none", ("items_requested",))
    assert result.item_value is None
    assert result.items == {}


def test_items_that_were_not_all_looked_up_are_not_valued():
    """An unknown category could be a blueprint, so no price is safe to show."""
    result = _appraise([_hull()], item_processing_status="ENRICHMENT_INCOMPLETE")
    assert (result.status, result.reasons) == ("none", ("items_incomplete",))
    assert (result.item_value, result.items) == (None, {})
    assert _comparisons(result) == NO_COMPARISON


# --- the price of a type ----------------------------------------------------------


def test_a_quantity_across_price_levels_costs_its_average():
    market = [_on_sale(HULL, (100, 2), (130, 2), (200, 6), (200, 6), (200, 6), average=110)]
    hull = _hull(3)
    result = _appraise([hull], market=market, price=Decimal(330))
    assert result.item_value == 330
    assert result.items[hull.record_id].unit_price == 110
    assert result.ask_to_value == 1


def test_a_total_is_exact_when_its_unit_price_is_not():
    market = [_on_sale(HULL, (33, 2), (34, 2), *[(50, 100)] * 3, average=33)]
    assert _appraise([_hull(3)], market=market).item_value == 100


def test_rows_of_one_type_are_bought_together():
    market = [_on_sale(HULL, (100, 1), (120, 1), *[(200, 100)] * 3, average=110)]
    first, second = _hull(), _hull()
    result = _appraise([first, second], market=market)
    assert result.item_value == 220
    assert {result.items[row.record_id].unit_price for row in (first, second)} == {110}


@pytest.mark.parametrize("copy", [True, None])
def test_no_blueprint_has_a_price(copy):
    row = _blueprint(copy)
    result = _appraise([row], market=[_plenty(SCROLL, 2 * M)])
    assert (result.status, result.items[row.record_id].unpriced_reason) == ("none", "blueprint")


def test_nobody_selling_a_capital_is_not_the_same_as_having_no_prices():
    rhea, naglfar = _hull(type_id=28844), _hull(type_id=19722)
    result = _appraise([rhea, naglfar], market=[_plenty(28844, 9_000 * M)])
    assert result.items[rhea.record_id].unit_price == 9_000 * M
    assert result.items[naglfar.record_id].unpriced_reason == "no_jita_sell_orders"
    assert result.reasons == ("no_jita_sell_orders",)


def _five_orders(units, price=100):
    """`units` on sale in five orders, all at one price."""
    return _on_sale(HULL, *[(price, 1)] * 4, (price, units - 4), average=price)


@pytest.mark.parametrize(
    "rows, on_sale, reason",
    [
        ([60], 90, "thin_market"),
        ([20], 80, None),
        ([21], 80, "thin_market"),
        ([15, 15], 80, "thin_market"),
        ([15], 80, None),
        ([2], 5, "thin_market"),
        ([1], 5, None),
    ],
)
def test_a_contract_may_hold_a_quarter_of_the_units_on_sale(rows, on_sale, reason):
    """Two units against five on sale fail, although the kept price levels cover two."""
    items = [_hull(quantity) for quantity in rows]
    result = _appraise(items, market=[_five_orders(on_sale)])
    assert {result.items[row.record_id].unpriced_reason for row in items} == {reason}


@pytest.mark.parametrize("orders, reason", [(4, "thin_market"), (5, None)])
def test_a_price_needs_five_sell_orders(orders, reason):
    row = _hull()
    market = [_on_sale(HULL, *[(100, 50)] * orders, average=100)]
    assert _appraise([row], market=market).items[row.record_id].unpriced_reason == reason


@pytest.mark.parametrize(
    "price, average, reason",
    [
        ("50", 100, None),
        ("150", 100, None),
        ("49.99", 100, "price_disputed"),
        ("150.01", 100, "price_disputed"),
        ("100", None, "price_disputed"),
        ("100", 0, "price_disputed"),
    ],
)
def test_a_price_far_from_the_average_is_not_used(price, average, reason):
    row = _hull()
    market = [_on_sale(HULL, *[(price, 50)] * 5, average=average)]
    result = _appraise([row], market=market)
    assert result.items[row.record_id].unpriced_reason == reason
    assert (result.items[row.record_id].unit_price is None) is (reason is not None)


def test_the_limit_applies_to_the_whole_quantity_not_its_cheapest_unit():
    """One unit at 100M and nine at 170M average 163M, over 1.5 times the 100M average."""
    dear = [(170 * M, units) for units in (9, 10, 10, 10)]
    row = _hull(10)
    result = _appraise([row], market=[_on_sale(HULL, (100 * M, 1), *dear, average=100 * M)])
    assert result.items[row.record_id].unpriced_reason == "price_disputed"


# --- what can be compared ---------------------------------------------------------


def test_a_missing_asking_price_is_not_a_price_of_zero():
    missing, free = _appraise([_hull()], price=None), _appraise([_hull()], price=Decimal(0))
    assert (missing.ask_to_value, missing.reasons) == (None, ("no_asking_price",))
    assert (free.ask_to_value, free.reasons) == (0, ())
    assert missing.item_value == free.item_value == 100 * M


@pytest.mark.parametrize(
    "price, buyout, ratio",
    [(1 * M, 120 * M, "1.2"), (None, 120 * M, "1.2"), (1 * M, None, None), (1 * M, 0, None),
     (1 * M, -1, None)],
    ids=["buyout", "no starting bid", "no buyout", "zero buyout", "negative buyout"],
)
def test_an_auction_is_compared_by_its_buyout_only(price, buyout, ratio):
    result = _appraise([_hull()], type="auction", price=price, buyout=buyout)
    assert result.ask_to_value is None
    assert result.buyout_to_value == (None if ratio is None else Decimal(ratio))
    assert result.reasons == ("auction",)
    assert (result.status, result.item_value) == ("complete", 100 * M)


@pytest.mark.parametrize(
    "amount, value, ratio", [(0, 5, 0), (5, 10, "0.5"), (5, 0, None), (5, -5, None), (5, None, None)]
)
def test_a_comparison_needs_a_value_above_zero(amount, value, ratio):
    result = _ratio(Decimal(amount), None if value is None else Decimal(value))
    assert result == (None if ratio is None else Decimal(ratio))


def test_an_auction_with_rigs_has_both_buyout_comparisons():
    result = _appraise([_hull(), _rig()], type="auction", buyout=Decimal(110 * M))
    assert _comparisons(result) == (None, None, Decimal("1.1"), 1)


@pytest.mark.parametrize("kind", ["courier", "loan", "unknown"])
def test_only_exchanges_and_auctions_are_compared(kind):
    result = _appraise([_hull(), _rig()], type=kind, buyout=Decimal(50 * M))
    assert _comparisons(result) == NO_COMPARISON


def test_a_buyout_on_an_item_exchange_means_nothing():
    assert _appraise([_hull()], buyout=Decimal(50 * M)).buyout_to_value is None


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"date_expired": NOW}, "expired"),
        ({"still_listed": False}, "no_longer_listed"),
        ({"prices_as_of": NOW - timedelta(hours=3, seconds=1)}, "prices_stale"),
    ],
)
@pytest.mark.parametrize("kind", ["item_exchange", "auction"])
def test_an_offer_that_cannot_be_judged_today_keeps_its_value_but_no_comparison(
    overrides, reason, kind
):
    result = _appraise([_hull(), _rig()], type=kind, buyout=Decimal(120 * M), **overrides)
    assert (result.status, result.item_value) == ("complete", 100 * M)
    assert result.item_value_with_rigs == 110 * M
    assert reason in result.reasons
    assert _comparisons(result) == NO_COMPARISON


def test_an_auction_that_also_wants_items_has_no_comparison():
    result = _appraise(
        [_hull(), _item(GUN, offered=False)], type="auction", buyout=Decimal(120 * M)
    )
    assert _comparisons(result) == NO_COMPARISON
    assert set(result.reasons) == {"auction", "items_requested"}


def test_prices_exactly_three_hours_old_are_still_used():
    assert _appraise([_hull()], prices_as_of=NOW - timedelta(hours=3)).ask_to_value is not None


def test_prices_that_were_never_loaded_blame_no_item():
    result = _appraise([_hull(), _blueprint()], market=[], prices_as_of=None)
    assert (result.status, result.reasons) == ("none", ("prices_missing",))
    assert (result.prices_as_of, result.items) == (None, {})
    assert (result.priced_rows, result.unpriced_rows) == (0, 2)


@pytest.mark.parametrize(
    "overrides", [{"prices_as_of": None}, {"item_processing_status": "ENRICHMENT_INCOMPLETE"}]
)
def test_rigs_are_counted_apart_even_when_nothing_can_be_priced(overrides):
    result = _appraise([_hull(), _rig(), _rig(RIG_2), _item(GUN)], **overrides)
    assert (result.priced_rows, result.unpriced_rows, result.excluded_rig_rows) == (0, 2, 2)
    assert result.excluded_rig_value is None


def test_a_copy_is_a_blueprint_whatever_its_category():
    row = _item(SCROLL, copy=True)
    result = _appraise([row], market=[_plenty(SCROLL, 2 * M)])
    assert result.items[row.record_id].unpriced_reason == "blueprint"


def test_prices_loaded_without_any_of_the_types_blame_the_market():
    result = _appraise([_hull(type_id=19722)])
    assert (result.status, result.reasons) == ("none", ("no_jita_sell_orders",))
