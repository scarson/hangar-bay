# ABOUTME: Values what a contract offers at Jita sell prices and compares its asking price with that.
# ABOUTME: The only place these rules exist. Pure: no database, no clock.
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from ..models import Contract, ContractItem, MarketTypePrice
from .enrichment_version import ENRICHMENT_VERSION
from .market_pricing import SUPPLY_SHARE_DIVISOR, cost_of_quantity, levels_from_storage

# Judgements that fit the contracts sampled for the design, not facts about the market. The
# reasons for each are in docs/superpowers/specs/2026-12-22-market-appraisal-design.md §4.2.
MIN_SELL_ORDERS = 5
MIN_SHARE_OF_AVERAGE = Decimal("0.5")
MAX_SHARE_OF_AVERAGE = Decimal("1.5")
MAX_PRICE_AGE = timedelta(hours=3)

BASIS_JITA_SELL = "jita_sell"

# EVE's own category and group IDs, which never change. A blueprint is a category; a ship's
# rig is a module in one of the groups named "Rig ...".
SHIP_CATEGORY_ID = 6
BLUEPRINT_CATEGORY_ID = 9
RIG_GROUP_IDS = frozenset({
    773,  # Armor
    774,  # Shield
    775,  # Energy Weapon
    776,  # Hybrid Weapon
    777,  # Projectile Weapon
    778,  # Drones
    779,  # Launcher
    781,  # Core
    782,  # Navigation
    786,  # Electronic Systems
    896,  # Security Transponder
    904,  # Mining
    1232,  # Resource Processing
    1233,  # Scanning
    1234,  # Targeting
    1308,  # Anchor
    5140,  # Synchronizer
})


class AppraisalStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    NONE = "none"


class Reason(StrEnum):
    """Why a contract cannot be compared, or why an item has no price or is not counted."""

    ITEMS_REQUESTED = "items_requested"
    AUCTION = "auction"
    NO_ASKING_PRICE = "no_asking_price"
    EXPIRED = "expired"
    NO_LONGER_LISTED = "no_longer_listed"
    ITEMS_INCOMPLETE = "items_incomplete"
    PRICES_STALE = "prices_stale"
    PRICES_MISSING = "prices_missing"

    BLUEPRINT = "blueprint"
    NOT_ON_MARKET = "not_on_market"
    NO_JITA_SELL_ORDERS = "no_jita_sell_orders"
    THIN_MARKET = "thin_market"
    PRICE_DISPUTED = "price_disputed"
    RIG_NOT_COUNTED = "rig_not_counted"


@dataclass(frozen=True)
class ItemPrice:
    """What one offered row's type costs per unit, or why it has no price.

    A rig left out of a ship's value has both a reason and, if it has one, a price.
    """

    unit_price: Decimal | None
    unpriced_reason: Reason | None
    # The rule of the design's §4.2 that refused the type a price, if one did. It differs
    # from the reason shown for a rig that is left out and has no price either.
    rejected_by: Reason | None = None


@dataclass(frozen=True)
class Appraisal:
    """Field meanings are in §7 of the market appraisal design."""

    status: AppraisalStatus
    # Contract reasons first, then those of its items, each once.
    reasons: tuple[Reason, ...]
    prices_as_of: datetime | None
    priced_rows: int
    unpriced_rows: int
    # By record_id, offered rows only.
    items: Mapping[int, ItemPrice]
    basis: str = BASIS_JITA_SELL
    item_value: Decimal | None = None
    priced_subtotal: Decimal | None = None
    ask_to_value: Decimal | None = None
    excluded_rig_rows: int = 0
    excluded_rig_value: Decimal | None = None
    item_value_with_rigs: Decimal | None = None
    ask_to_value_with_rigs: Decimal | None = None
    buyout_to_value: Decimal | None = None
    buyout_to_value_with_rigs: Decimal | None = None


@dataclass(frozen=True)
class _TypeCost:
    """What a contract's whole quantity of one type costs, or why that is unknown.

    The total is kept beside the unit price because the division can round.
    """

    total: Decimal | None = None
    unit: Decimal | None = None
    reason: Reason | None = None


def appraise(
    contract: Contract,
    items: Sequence[ContractItem],
    prices: Mapping[int, MarketTypePrice],
    *,
    prices_as_of: datetime | None,
    still_listed: bool,
    now: datetime,
) -> Appraisal:
    """Value a contract's offered items at Jita, and compare its price where that is fair.

    `prices` needs a row for each of the contract's types that has one. `prices_as_of` is
    the age of the whole price table, None when it is empty, so that a type nobody sells
    can be told from prices never loaded. `still_listed` is `still_listed_by_esi()`
    evaluated for this contract.
    """
    offered = [item for item in items if item.is_included]
    reasons = _contract_reasons(
        contract, items, prices_as_of=prices_as_of, still_listed=still_listed, now=now
    )
    if Reason.ITEMS_INCOMPLETE in reasons:
        unknown = ItemPrice(None, Reason.ITEMS_INCOMPLETE)
        return Appraisal(
            status=AppraisalStatus.NONE,
            reasons=tuple(reasons),
            prices_as_of=prices_as_of,
            priced_rows=0,
            unpriced_rows=len(offered),
            items={item.record_id: unknown for item in offered},
        )

    costs = _cost_by_type(offered, prices, prices_loaded=prices_as_of is not None)
    offers_ship = any(item.category_id == SHIP_CATEGORY_ID for item in offered)
    rigs: list[ContractItem] = []
    counted: list[ContractItem] = []
    for item in offered:
        left_out = offers_ship and item.group_id in RIG_GROUP_IDS
        (rigs if left_out else counted).append(item)

    item_prices = {
        item.record_id: _item_price(costs[item.type_id]) for item in counted
    } | {
        item.record_id: replace(
            _item_price(costs[item.type_id]), unpriced_reason=Reason.RIG_NOT_COUNTED
        )
        for item in rigs
    }
    item_reasons = [costs[item.type_id].reason for item in counted]
    unpriced_rows = sum(reason is not None for reason in item_reasons)
    priced_rows = len(counted) - unpriced_rows
    comparable = not (set(reasons) - {Reason.AUCTION})
    # An item's reason can repeat one of the contract's, as "prices missing" does.
    reasons = list(dict.fromkeys([*reasons, *filter(None, item_reasons)]))

    result = {
        "reasons": tuple(reasons),
        "prices_as_of": prices_as_of,
        "priced_rows": priced_rows,
        "unpriced_rows": unpriced_rows,
        "items": item_prices,
        "excluded_rig_rows": len(rigs),
        "excluded_rig_value": _total_cost(rigs, costs) if rigs else None,
    }
    if priced_rows == 0:
        return Appraisal(status=AppraisalStatus.NONE, **result)
    if unpriced_rows:
        priced = [item for item in counted if costs[item.type_id].reason is None]
        return Appraisal(
            status=AppraisalStatus.PARTIAL, priced_subtotal=_total_cost(priced, costs), **result
        )

    value = _total_cost(counted, costs)
    rig_value = result["excluded_rig_value"]
    value_with_rigs = None if rig_value is None else value + rig_value
    asking_price, buyout = _comparable_prices(contract) if comparable else (None, None)
    return Appraisal(
        status=AppraisalStatus.COMPLETE,
        item_value=value,
        item_value_with_rigs=value_with_rigs,
        ask_to_value=_ratio(asking_price, value),
        ask_to_value_with_rigs=_ratio(asking_price, value_with_rigs),
        buyout_to_value=_ratio(buyout, value),
        buyout_to_value_with_rigs=_ratio(buyout, value_with_rigs),
        **result,
    )


def _contract_reasons(
    contract: Contract,
    items: Iterable[ContractItem],
    *,
    prices_as_of: datetime | None,
    still_listed: bool,
    now: datetime,
) -> list[Reason]:
    """Everything about the contract itself, or the age of prices, that limits a comparison."""
    items_complete = (
        contract.item_processing_status == "COMPLETED"
        and contract.enrichment_version == ENRICHMENT_VERSION
    )
    is_auction = contract.type == "auction"
    applies = {
        Reason.ITEMS_REQUESTED: any(not item.is_included for item in items),
        Reason.AUCTION: is_auction,
        Reason.NO_ASKING_PRICE: not is_auction and contract.price is None,
        Reason.EXPIRED: contract.date_expired <= now,
        Reason.NO_LONGER_LISTED: not still_listed,
        Reason.ITEMS_INCOMPLETE: not items_complete,
        Reason.PRICES_STALE: prices_as_of is not None and now - prices_as_of > MAX_PRICE_AGE,
        Reason.PRICES_MISSING: prices_as_of is None,
    }
    return [reason for reason, holds in applies.items() if holds]


def _comparable_prices(contract: Contract) -> tuple[Decimal | None, Decimal | None]:
    """The asking price and the buyout, each None where it must not be compared.

    An auction's starting bid is not what it will cost, and a buyout of zero is no buyout.
    """
    if contract.type == "auction":
        return None, contract.buyout or None
    return contract.price, None


def _cost_by_type(
    offered: Sequence[ContractItem],
    prices: Mapping[int, MarketTypePrice],
    *,
    prices_loaded: bool,
) -> dict[int, _TypeCost]:
    """The cost of each offered type, for the quantity all of its rows hold together."""
    rows_by_type: dict[int, list[ContractItem]] = defaultdict(list)
    for item in offered:
        rows_by_type[item.type_id].append(item)
    return {
        type_id: _cost_of_type(rows, prices.get(type_id), prices_loaded=prices_loaded)
        for type_id, rows in rows_by_type.items()
    }


def _cost_of_type(
    rows: Sequence[ContractItem], price: MarketTypePrice | None, *, prices_loaded: bool
) -> _TypeCost:
    """Apply the design's §4.2, where the first rule that rejects a type names the reason."""
    if any(row.is_blueprint_copy or row.category_id == BLUEPRINT_CATEGORY_ID for row in rows):
        return _TypeCost(reason=Reason.BLUEPRINT)
    if rows[0].market_group_id is None:
        return _TypeCost(reason=Reason.NOT_ON_MARKET)
    if not prices_loaded:
        return _TypeCost(reason=Reason.PRICES_MISSING)
    if price is None:
        return _TypeCost(reason=Reason.NO_JITA_SELL_ORDERS)
    quantity = sum(row.quantity for row in rows)
    if (
        price.sell_order_count < MIN_SELL_ORDERS
        or quantity * SUPPLY_SHARE_DIVISOR > price.sell_volume
    ):
        return _TypeCost(reason=Reason.THIN_MARKET)
    total = cost_of_quantity(levels_from_storage(price.sell_levels), quantity)
    # Multiplied out rather than divided, so that a price exactly on a limit passes.
    at_average = (price.average_price or Decimal(0)) * quantity
    if at_average <= 0 or not (
        MIN_SHARE_OF_AVERAGE * at_average <= total <= MAX_SHARE_OF_AVERAGE * at_average
    ):
        return _TypeCost(reason=Reason.PRICE_DISPUTED)
    return _TypeCost(total=total, unit=total / quantity)


def _item_price(cost: _TypeCost) -> ItemPrice:
    rejected_by = None if cost.reason is Reason.PRICES_MISSING else cost.reason
    return ItemPrice(cost.unit, cost.reason, rejected_by)


def _total_cost(
    rows: Iterable[ContractItem], costs: Mapping[int, _TypeCost]
) -> Decimal | None:
    """What these rows' types cost together, or None if any of them has no price."""
    totals = [costs[type_id].total for type_id in {row.type_id for row in rows}]
    return None if None in totals else sum(totals, Decimal(0))


def _ratio(amount: Decimal | None, value: Decimal | None) -> Decimal | None:
    return None if amount is None or value is None else amount / value
