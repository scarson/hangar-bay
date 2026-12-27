# ABOUTME: Tests for valuing a contract's contents at Jita and comparing its price with that value.
# ABOUTME: Shapes come from sampled contracts; expected figures are literals, never module constants.
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from fastapi_app.models import Contract, ContractItem, MarketTypePrice
from fastapi_app.services.appraisal import appraise
from fastapi_app.services.enrichment_version import ENRICHMENT_VERSION

NOW = datetime(2026, 12, 27, 15, 0, tzinfo=timezone.utc)
AS_OF = NOW - timedelta(minutes=20)

HULL, OTHER_HULL, MODULE, OTHER_MODULE, RIG, OTHER_RIG, BLUEPRINT, CONTAINER = range(101, 109)
# type -> (category, group). Rig groups are "Rig Armor" and "Rig Shield".
TAXONOMY = {
    HULL: (6, 25), OTHER_HULL: (6, 26), MODULE: (7, 62), OTHER_MODULE: (7, 40),
    RIG: (7, 773), OTHER_RIG: (7, 774), BLUEPRINT: (9, 105), CONTAINER: (2, 12),
}


def item(type_id, quantity=1, *, offered=True, copy=None, on_market=True):
    category_id, group_id = TAXONOMY[type_id]
    item.count += 1
    return ContractItem(
        record_id=item.count, type_id=type_id, quantity=quantity, is_included=offered,
        is_blueprint_copy=copy, category_id=category_id, group_id=group_id,
        market_group_id=1 if on_market else None,
    )


item.count = 0


def price(type_id, *levels, volume=1000, orders=20, average=None):
    """A type on sale at `levels`; ESI's average is the cheapest price unless given."""
    return MarketTypePrice(
        type_id=type_id,
        sell_levels=[[str(isk), units] for isk, units in levels],
        sell_volume=volume,
        sell_order_count=orders,
        average_price=Decimal(str(levels[0][0] if average is None else average)),
        priced_at=AS_OF,
    )


def contract(asking=None, **changes):
    values = {
        "contract_id": 1, "type": "item_exchange", "price": asking, "buyout": None,
        "date_expired": NOW + timedelta(days=3), "item_processing_status": "COMPLETED",
        "enrichment_version": ENRICHMENT_VERSION,
    } | changes
    for field in ("price", "buyout"):
        if values[field] is not None:
            values[field] = Decimal(str(values[field]))
    return Contract(**values)


def result(offer, items, prices=(), *, as_of=AS_OF, still_listed=True):
    return appraise(
        offer, items, {row.type_id: row for row in prices},
        prices_as_of=as_of, still_listed=still_listed, now=NOW,
    )


def assert_no_comparison(appraisal):
    assert appraisal.ask_to_value is None
    assert appraisal.ask_to_value_with_rigs is None
    assert appraisal.buyout_to_value is None
    assert appraisal.buyout_to_value_with_rigs is None


# ---------- values ----------

def test_a_single_hull_is_compared_with_its_jita_price():
    hull = item(HULL)
    appraisal = result(contract(92), [hull], [price(HULL, (100, 50))])
    assert appraisal.status == "complete"
    assert appraisal.reasons == ()
    assert appraisal.basis == "jita_sell"
    assert appraisal.item_value == Decimal(100)
    assert appraisal.ask_to_value == Decimal("0.92")
    assert appraisal.priced_subtotal is None
    assert (appraisal.priced_rows, appraisal.unpriced_rows) == (1, 0)
    assert appraisal.prices_as_of == AS_OF
    assert appraisal.items[hull.record_id].unit_price == Decimal(100)
    assert appraisal.items[hull.record_id].unpriced_reason is None


def test_several_units_cost_what_filling_the_quantity_costs():
    hulls = item(HULL, 4)
    appraisal = result(contract(500), [hulls], [price(HULL, (100, 1), (120, 200))])
    assert appraisal.item_value == Decimal(460)
    assert appraisal.items[hulls.record_id].unit_price == Decimal(115)


def test_rows_of_one_type_share_one_unit_price():
    first, second = item(HULL, 1), item(HULL, 3)
    appraisal = result(contract(500), [first, second], [price(HULL, (100, 1), (120, 200))])
    assert appraisal.item_value == Decimal(460)
    assert appraisal.items[first.record_id].unit_price == Decimal(115)
    assert appraisal.items[second.record_id].unit_price == Decimal(115)
    assert appraisal.priced_rows == 2


def test_the_value_is_exact_even_when_the_unit_price_is_not():
    """100 + 100 + 101 over 3 units has no finite decimal form."""
    appraisal = result(contract(301), [item(HULL, 3)], [price(HULL, (100, 2), (101, 200))])
    assert appraisal.item_value == Decimal(301)
    assert appraisal.ask_to_value == 1


def test_requested_items_are_not_part_of_the_value_or_its_rows():
    appraisal = result(
        contract(1), [item(HULL), item(MODULE, 494, offered=False)],
        [price(HULL, (100, 50)), price(MODULE, (5, 5000))],
    )
    assert appraisal.status == "complete"
    assert appraisal.item_value == Decimal(100)
    assert appraisal.priced_rows == 1
    assert appraisal.reasons == ("items_requested",)
    assert len(appraisal.items) == 1
    assert_no_comparison(appraisal)


def test_a_contract_that_only_requests_items_has_no_value():
    appraisal = result(contract(100), [item(HULL, offered=False)], [price(HULL, (100, 50))])
    assert appraisal.status == "none"
    assert appraisal.reasons == ("items_requested",)
    assert appraisal.item_value is None
    assert appraisal.priced_subtotal is None
    assert appraisal.items == {}


# ---------- rigs ----------

def test_rigs_on_a_ship_are_left_out_and_shown_separately():
    rig = item(RIG, 3)
    appraisal = result(
        contract(130), [item(HULL), item(MODULE), rig],
        [price(HULL, (100, 50)), price(MODULE, (25, 50)), price(RIG, (25, 50))],
    )
    assert appraisal.status == "complete"
    assert appraisal.item_value == Decimal(125)
    assert appraisal.ask_to_value == Decimal("1.04")
    assert appraisal.excluded_rig_rows == 1
    assert appraisal.excluded_rig_value == Decimal(75)
    assert appraisal.item_value_with_rigs == Decimal(200)
    assert appraisal.ask_to_value_with_rigs == Decimal("0.65")
    assert (appraisal.priced_rows, appraisal.unpriced_rows) == (2, 0)
    assert appraisal.items[rig.record_id].unit_price == Decimal(25)
    assert appraisal.items[rig.record_id].unpriced_reason == "rig_not_counted"
    assert appraisal.reasons == ()


@pytest.mark.parametrize(
    "group_id",
    [773, 774, 775, 776, 777, 778, 779, 781, 782, 786, 896, 904, 1232, 1233, 1234, 1308, 5140],
)
def test_every_group_esi_names_rig_is_left_out(group_id):
    """All 17 groups named "Rig ..." in ESI's Module category on 2026-12-27."""
    rig = item(RIG)
    rig.group_id = group_id
    appraisal = result(
        contract(90), [item(HULL), rig], [price(HULL, (100, 50)), price(RIG, (25, 50))]
    )
    assert appraisal.item_value == Decimal(100)
    assert appraisal.excluded_rig_rows == 1


def test_rigs_without_a_ship_are_priced_like_anything_else():
    appraisal = result(contract(40), [item(RIG, 2)], [price(RIG, (25, 50))])
    assert appraisal.status == "complete"
    assert appraisal.item_value == Decimal(50)
    assert appraisal.excluded_rig_rows == 0
    assert appraisal.excluded_rig_value is None
    assert appraisal.item_value_with_rigs is None
    assert appraisal.ask_to_value_with_rigs is None


def test_a_requested_ship_does_not_make_offered_rigs_uncounted():
    appraisal = result(
        contract(40), [item(RIG, 2), item(HULL, offered=False)], [price(RIG, (25, 50))]
    )
    assert appraisal.excluded_rig_rows == 0
    assert appraisal.item_value == Decimal(50)


def test_the_blueprint_of_a_ship_does_not_make_rigs_uncounted():
    appraisal = result(contract(40), [item(RIG, 2), item(BLUEPRINT)], [price(RIG, (25, 50))])
    assert appraisal.excluded_rig_rows == 0
    assert appraisal.priced_subtotal == Decimal(50)


def test_one_unpriced_rig_leaves_no_figure_with_rigs():
    unpriced = item(OTHER_RIG)
    appraisal = result(
        contract(90), [item(HULL), item(RIG), unpriced],
        [price(HULL, (100, 50)), price(RIG, (25, 50))],
    )
    assert appraisal.status == "complete"
    assert appraisal.ask_to_value == Decimal("0.9")
    assert appraisal.excluded_rig_rows == 2
    assert appraisal.excluded_rig_value is None
    assert appraisal.item_value_with_rigs is None
    assert appraisal.ask_to_value_with_rigs is None
    assert appraisal.items[unpriced.record_id].unit_price is None
    assert appraisal.items[unpriced.record_id].unpriced_reason == "rig_not_counted"
    assert appraisal.items[unpriced.record_id].rejected_by == "no_jita_sell_orders"


def test_a_partial_ship_has_no_figure_with_rigs_either():
    abyssal = item(OTHER_MODULE, on_market=False)
    appraisal = result(
        contract(90), [item(HULL), item(RIG), abyssal],
        [price(HULL, (100, 50)), price(RIG, (25, 50))],
    )
    assert appraisal.status == "partial"
    assert appraisal.reasons == ("not_on_market",)
    assert appraisal.priced_subtotal == Decimal(100)
    assert appraisal.item_value is None
    assert appraisal.item_value_with_rigs is None
    assert_no_comparison(appraisal)


def test_priced_rigs_do_not_stand_in_for_an_unpriced_hull():
    appraisal = result(contract(90), [item(HULL), item(RIG)], [price(RIG, (25, 50))])
    assert appraisal.status == "none"
    assert appraisal.reasons == ("no_jita_sell_orders",)
    assert (appraisal.priced_rows, appraisal.unpriced_rows) == (0, 1)
    assert_no_comparison(appraisal)


# ---------- items without a usable price ----------

def test_a_blueprint_set_with_one_container_has_only_a_subtotal():
    blueprints = [item(BLUEPRINT, copy=True), item(BLUEPRINT)]
    appraisal = result(
        contract(48_000_000), [*blueprints, item(CONTAINER)],
        [price(CONTAINER, (9576, 50)), price(BLUEPRINT, (100, 50))],
    )
    assert appraisal.status == "partial"
    assert appraisal.priced_subtotal == Decimal(9576)
    assert appraisal.item_value is None
    assert appraisal.reasons == ("blueprint",)
    assert (appraisal.priced_rows, appraisal.unpriced_rows) == (1, 2)
    assert {appraisal.items[b.record_id].unpriced_reason for b in blueprints} == {"blueprint"}
    assert_no_comparison(appraisal)


def test_a_copy_is_a_blueprint_even_without_its_category():
    copy = item(BLUEPRINT, copy=True)
    copy.category_id = copy.group_id = None
    appraisal = result(contract(1), [copy], [price(BLUEPRINT, (100, 50))])
    assert appraisal.reasons == ("blueprint",)


def test_capitals_are_priced_when_jita_sells_them_and_not_otherwise():
    rhea = result(contract(6), [item(HULL)], [price(HULL, (6, 40))])
    naglfar = result(contract(6), [item(OTHER_HULL)], [price(HULL, (6, 40))])
    assert rhea.status == "complete"
    assert naglfar.status == "none"
    assert naglfar.reasons == ("no_jita_sell_orders",)


def _reason_for(type_price, quantity=1):
    offered = item(HULL, quantity)
    appraisal = result(contract(1), [offered], [type_price])
    outcome = appraisal.items[offered.record_id]
    assert (outcome.unit_price is None) == (outcome.unpriced_reason is not None)
    return outcome.unpriced_reason


@pytest.mark.parametrize(
    "quantity, on_sale, reason",
    [(60, 90, "thin_market"), (2, 5, "thin_market"), (1, 5, None), (25, 100, None),
     (26, 100, "thin_market"), (1, 3, "thin_market")],
)
def test_a_contract_may_need_at_most_a_quarter_of_the_units_on_sale(quantity, on_sale, reason):
    assert _reason_for(price(HULL, (100, on_sale), volume=on_sale), quantity) == reason


def test_the_supply_limit_covers_all_rows_of_a_type_together():
    rows = [item(HULL, 15), item(HULL, 15)]
    type_price = price(HULL, (100, 25), volume=100)
    assert result(contract(1), rows[:1], [type_price]).status == "complete"
    appraisal = result(contract(1), rows, [type_price])
    assert appraisal.status == "none"
    assert appraisal.reasons == ("thin_market",)


@pytest.mark.parametrize("orders, reason", [(4, "thin_market"), (5, None)])
def test_a_type_needs_five_sell_orders(orders, reason):
    assert _reason_for(price(HULL, (100, 50), orders=orders)) == reason


@pytest.mark.parametrize(
    "unit_price, reason",
    [("50", None), ("49.99", "price_disputed"), ("150", None), ("150.01", "price_disputed")],
)
def test_a_price_must_be_near_esis_average(unit_price, reason):
    assert _reason_for(price(HULL, (unit_price, 50), average=100)) == reason


def test_a_missing_or_zero_average_disputes_the_price():
    without = price(HULL, (100, 50))
    without.average_price = None
    assert _reason_for(without) == "price_disputed"
    assert _reason_for(price(HULL, (100, 50), average=0)) == "price_disputed"


def test_the_average_is_checked_against_the_filled_quantity_not_the_cheapest_unit():
    """1 at 100M and 9 at 170M average 163M. The cheapest unit alone would pass."""
    thin = price(HULL, (100_000_000, 1), (170_000_000, 9), volume=40, orders=5)
    assert _reason_for(thin, 10) == "price_disputed"
    assert _reason_for(thin, 1) is None


def test_reasons_are_listed_once_each():
    appraisal = result(
        contract(1),
        [item(BLUEPRINT), item(BLUEPRINT), item(OTHER_HULL), item(MODULE)],
        [price(MODULE, (5, 50))],
    )
    assert appraisal.reasons == ("blueprint", "no_jita_sell_orders")


# ---------- when a comparison is allowed ----------

def test_a_missing_price_is_not_a_price_of_zero():
    missing = result(contract(None), [item(HULL)], [price(HULL, (100, 50))])
    assert missing.item_value == Decimal(100)
    assert missing.reasons == ("no_asking_price",)
    assert_no_comparison(missing)
    free = result(contract(0), [item(HULL)], [price(HULL, (100, 50))])
    assert free.ask_to_value == 0
    assert free.ask_to_value is not None
    assert free.reasons == ()


@pytest.mark.parametrize(
    "starting_bid, buyout, ratio",
    [(10, 80, Decimal("0.8")), (None, 80, Decimal("0.8")), (10, None, None), (10, 0, None)],
)
def test_an_auction_is_compared_by_its_buyout_alone(starting_bid, buyout, ratio):
    auction = contract(starting_bid, type="auction", buyout=buyout)
    appraisal = result(auction, [item(HULL)], [price(HULL, (100, 50))])
    assert appraisal.item_value == Decimal(100)
    assert appraisal.buyout_to_value == ratio
    assert appraisal.ask_to_value is None
    assert appraisal.reasons == ("auction",)


def test_an_auctioned_ship_with_rigs_has_both_buyout_ratios():
    auction = contract(10, type="auction", buyout=150)
    appraisal = result(
        auction, [item(HULL), item(RIG)], [price(HULL, (100, 50)), price(RIG, (25, 50))]
    )
    assert appraisal.buyout_to_value == Decimal("1.5")
    assert appraisal.buyout_to_value_with_rigs == Decimal("1.2")
    assert appraisal.ask_to_value is None
    assert appraisal.ask_to_value_with_rigs is None


def test_an_auction_that_requests_items_has_no_ratio():
    auction = contract(10, type="auction", buyout=80)
    appraisal = result(
        auction, [item(HULL), item(MODULE, offered=False)], [price(HULL, (100, 50))]
    )
    assert appraisal.reasons == ("items_requested", "auction")
    assert_no_comparison(appraisal)


@pytest.mark.parametrize("age, fresh", [(timedelta(hours=3), True),
                                        (timedelta(hours=3, seconds=1), False)])
def test_prices_over_three_hours_old_are_shown_but_not_compared(age, fresh):
    offered = item(HULL)
    appraisal = result(contract(90), [offered], [price(HULL, (100, 50))], as_of=NOW - age)
    assert appraisal.item_value == Decimal(100)
    assert appraisal.items[offered.record_id].unit_price == Decimal(100)
    assert appraisal.reasons == (() if fresh else ("prices_stale",))
    assert appraisal.ask_to_value == (Decimal("0.9") if fresh else None)


def test_prices_never_loaded_differ_from_nobody_selling():
    unloaded = item(HULL)
    missing = result(contract(90), [unloaded], as_of=None)
    assert missing.status == "none"
    assert missing.reasons == ("prices_missing",)
    assert missing.prices_as_of is None
    assert missing.items[unloaded.record_id].unpriced_reason == "prices_missing"
    assert missing.items[unloaded.record_id].rejected_by is None
    abyssal = item(MODULE, on_market=False)
    assert result(contract(90), [abyssal], as_of=None).items[
        abyssal.record_id
    ].unpriced_reason == "not_on_market"
    unsold = result(contract(90), [item(HULL)], [price(MODULE, (5, 50))])
    assert unsold.reasons == ("no_jita_sell_orders",)


def test_an_expired_contract_keeps_its_value_and_loses_the_comparison():
    ended = contract(90, date_expired=NOW)
    appraisal = result(ended, [item(HULL)], [price(HULL, (100, 50))])
    assert appraisal.item_value == Decimal(100)
    assert appraisal.reasons == ("expired",)
    assert_no_comparison(appraisal)


def test_a_contract_esi_no_longer_lists_is_not_compared():
    appraisal = result(
        contract(90), [item(HULL)], [price(HULL, (100, 50))], still_listed=False
    )
    assert appraisal.item_value == Decimal(100)
    assert appraisal.reasons == ("no_longer_listed",)
    assert_no_comparison(appraisal)


@pytest.mark.parametrize(
    "unfinished",
    [
        {"item_processing_status": "ENRICHMENT_INCOMPLETE"},
        {"item_processing_status": "PENDING_ITEMS"},
        {"enrichment_version": ENRICHMENT_VERSION - 1},
    ],
)
def test_items_that_may_be_incomplete_have_no_value(unfinished):
    """Items an earlier enrichment version read may be wrong in the way the bump repairs."""
    offered = item(HULL)
    appraisal = result(contract(90, **unfinished), [offered], [price(HULL, (100, 50))])
    assert appraisal.status == "none"
    assert appraisal.reasons == ("items_incomplete",)
    assert appraisal.item_value is None
    assert (appraisal.priced_rows, appraisal.unpriced_rows) == (0, 1)
    assert appraisal.items[offered.record_id].unit_price is None
    assert appraisal.items[offered.record_id].unpriced_reason == "items_incomplete"
    assert_no_comparison(appraisal)


def test_every_reason_that_applies_is_given():
    ended = contract(None, date_expired=NOW - timedelta(days=1))
    appraisal = result(
        ended, [item(HULL), item(BLUEPRINT), item(MODULE, offered=False)],
        [price(HULL, (100, 50))], as_of=NOW - timedelta(hours=4), still_listed=False,
    )
    assert appraisal.reasons == (
        "items_requested", "no_asking_price", "expired", "no_longer_listed", "prices_stale",
        "blueprint",
    )
