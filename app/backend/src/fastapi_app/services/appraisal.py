# ABOUTME: Decides what a contract's contents would cost at Jita, and whether that can be held against its price.
# ABOUTME: Pure: the caller supplies the rows, the prices and the time, so every use reaches the same answer.
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Optional

from ..models.contracts import Contract, ContractItem
from ..models.market import MarketTypePrice
from ..schemas.contracts import ContractType
from .market_pricing import SUPPLY_DIVISOR, cost_to_buy

BASIS = "jita_sell"

# EVE static categories.
SHIP_CATEGORY_ID = 6
BLUEPRINT_CATEGORY_ID = 9

# Every group of the Module category (7) whose name starts with "Rig ", read from ESI on
# 2026-12-27. Structure rigs are in another category and are not destroyed with a ship.
RIG_GROUP_IDS = frozenset({
    773,  # Rig Armor
    774,  # Rig Shield
    775,  # Rig Energy Weapon
    776,  # Rig Hybrid Weapon
    777,  # Rig Projectile Weapon
    778,  # Rig Drones
    779,  # Rig Launcher
    781,  # Rig Core
    782,  # Rig Navigation
    786,  # Rig Electronic Systems
    896,  # Rig Security Transponder
    904,  # Rig Mining
    1232,  # Rig Resource Processing
    1233,  # Rig Scanning
    1234,  # Rig Targeting
    1308,  # Rig Anchor
    5140,  # Rig Synchronizer
})

# The limits below are judgements that fit a sample of live contracts (section 4.2 of the
# market appraisal design). The refresh job logs how many item rows each one rejects.
MIN_SELL_ORDERS = 5
# A price outside these multiples of ESI's average is not used. The upper one is tighter
# because a value that is too high makes a poor contract look like a bargain.
LOWEST_SHARE_OF_AVERAGE = Decimal("0.5")
HIGHEST_SHARE_OF_AVERAGE = Decimal("1.5")

MAX_PRICE_AGE = timedelta(hours=3)


class AppraisalStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    NONE = "none"


class ItemReason(StrEnum):
    """Why an item row does not count towards the value."""

    BLUEPRINT = "blueprint"
    NOT_ON_MARKET = "not_on_market"
    NO_JITA_SELL_ORDERS = "no_jita_sell_orders"
    THIN_MARKET = "thin_market"
    PRICE_DISPUTED = "price_disputed"
    RIG_NOT_COUNTED = "rig_not_counted"


class ContractReason(StrEnum):
    """Why a contract as a whole has no value or cannot be compared with one."""

    ITEMS_REQUESTED = "items_requested"
    AUCTION = "auction"
    NO_ASKING_PRICE = "no_asking_price"
    EXPIRED = "expired"
    NO_LONGER_LISTED = "no_longer_listed"
    ITEMS_INCOMPLETE = "items_incomplete"
    PRICES_STALE = "prices_stale"
    PRICES_MISSING = "prices_missing"


# These leave an auction's buyout, or an exchange's asking price, comparable.
_NOT_BLOCKING = frozenset({ContractReason.AUCTION, ContractReason.NO_ASKING_PRICE})


@dataclass(frozen=True)
class ItemAppraisal:
    """One offered row. An excluded rig has a reason, and also a price if it is known."""

    unit_price: Optional[Decimal]
    unpriced_reason: Optional[ItemReason]


@dataclass(frozen=True)
class Appraisal:
    """The result for one contract. Section 7 of the market appraisal design defines each field.

    `items` is keyed by record_id. It is empty when no offered row could be judged, which is
    when the items are incomplete or prices were never loaded.
    """

    status: AppraisalStatus
    reasons: tuple[ItemReason | ContractReason, ...]
    prices_as_of: Optional[datetime]
    priced_rows: int = 0
    unpriced_rows: int = 0
    excluded_rig_rows: int = 0
    item_value: Optional[Decimal] = None
    priced_subtotal: Optional[Decimal] = None
    excluded_rig_value: Optional[Decimal] = None
    item_value_with_rigs: Optional[Decimal] = None
    ask_to_value: Optional[Decimal] = None
    ask_to_value_with_rigs: Optional[Decimal] = None
    buyout_to_value: Optional[Decimal] = None
    buyout_to_value_with_rigs: Optional[Decimal] = None
    items: Mapping[int, ItemAppraisal] = field(default_factory=dict)
    basis: str = BASIS


@dataclass(frozen=True)
class _OfferedType:
    """All offered rows of one type, which are bought together."""

    rows: Sequence[ContractItem]
    quantity: int
    cost: Optional[Decimal]
    reason: Optional[ItemReason]

    @property
    def unit_price(self) -> Optional[Decimal]:
        return None if self.cost is None else self.cost / self.quantity


def appraise(
    contract: Contract,
    items: Iterable[ContractItem],
    prices: Mapping[int, MarketTypePrice],
    prices_as_of: Optional[datetime],
    still_listed: bool,
    now: datetime,
) -> Appraisal:
    """Value a contract's offered items at Jita and compare that with what it asks.

    `items` is every row, requested ones included. `prices` needs the offered types only.
    `prices_as_of` is the newest priced_at in the whole price table, None when it is empty, so
    that "never loaded" differs from "nobody sells this". `still_listed` is the result of
    contract_service.still_listed_by_esi() for this contract.
    """
    items = list(items)
    offered = [item for item in items if item.is_included]
    contract_reasons = _contract_reasons(
        contract, len(offered) != len(items), prices_as_of, still_listed, now
    )
    offers_ship = any(item.category_id == SHIP_CATEGORY_ID for item in offered)
    rig_rows: list[ContractItem] = []
    counted_rows: list[ContractItem] = []
    for item in offered:
        excluded = offers_ship and item.group_id in RIG_GROUP_IDS
        (rig_rows if excluded else counted_rows).append(item)
    if (
        ContractReason.ITEMS_INCOMPLETE in contract_reasons
        or ContractReason.PRICES_MISSING in contract_reasons
    ):
        return Appraisal(
            AppraisalStatus.NONE, contract_reasons, prices_as_of,
            unpriced_rows=len(counted_rows), excluded_rig_rows=len(rig_rows),
        )

    rigs = _by_type(rig_rows, prices)
    counted = _by_type(counted_rows, prices)
    priced = [each for each in counted if each.cost is not None]
    unpriced = [each for each in counted if each.cost is None]
    status = _status(priced, unpriced)
    subtotal = _total(priced)
    item_value = subtotal if status is AppraisalStatus.COMPLETE else None
    excluded_rig_value = _total(rigs)
    value_with_rigs = (
        None if item_value is None or excluded_rig_value is None
        else item_value + excluded_rig_value
    )
    ask, buyout = _comparable_amounts(contract, contract_reasons)
    return Appraisal(
        status=status,
        reasons=(*dict.fromkeys(each.reason for each in unpriced), *contract_reasons),
        prices_as_of=prices_as_of,
        priced_rows=_row_count(priced),
        unpriced_rows=_row_count(unpriced),
        excluded_rig_rows=len(rig_rows),
        item_value=item_value,
        priced_subtotal=subtotal if status is AppraisalStatus.PARTIAL else None,
        excluded_rig_value=excluded_rig_value,
        item_value_with_rigs=value_with_rigs,
        ask_to_value=_ratio(ask, item_value),
        ask_to_value_with_rigs=_ratio(ask, value_with_rigs),
        buyout_to_value=_ratio(buyout, item_value),
        buyout_to_value_with_rigs=_ratio(buyout, value_with_rigs),
        items={
            row.record_id: ItemAppraisal(each.unit_price, each.reason)
            for each in counted
            for row in each.rows
        } | {
            row.record_id: ItemAppraisal(each.unit_price, ItemReason.RIG_NOT_COUNTED)
            for each in rigs
            for row in each.rows
        },
    )


def _contract_reasons(
    contract: Contract,
    requests_items: bool,
    prices_as_of: Optional[datetime],
    still_listed: bool,
    now: datetime,
) -> tuple[ContractReason, ...]:
    is_auction = contract.type == ContractType.auction.value
    checks = {
        ContractReason.ITEMS_REQUESTED: requests_items,
        ContractReason.AUCTION: is_auction,
        ContractReason.NO_ASKING_PRICE: (
            contract.price is None and contract.type == ContractType.item_exchange.value
        ),
        ContractReason.EXPIRED: contract.date_expired <= now,
        ContractReason.NO_LONGER_LISTED: not still_listed,
        ContractReason.ITEMS_INCOMPLETE: contract.item_processing_status != "COMPLETED",
        ContractReason.PRICES_STALE: (
            prices_as_of is not None and now - prices_as_of > MAX_PRICE_AGE
        ),
        ContractReason.PRICES_MISSING: prices_as_of is None,
    }
    return tuple(reason for reason, applies in checks.items() if applies)


def _by_type(
    offered: Iterable[ContractItem], prices: Mapping[int, MarketTypePrice]
) -> list[_OfferedType]:
    rows_by_type: dict[int, list[ContractItem]] = {}
    for item in offered:
        rows_by_type.setdefault(item.type_id, []).append(item)
    result = []
    for type_id, rows in rows_by_type.items():
        quantity = sum(row.quantity for row in rows)
        cost, reason = _price(rows, quantity, prices.get(type_id))
        result.append(_OfferedType(rows, quantity, cost, reason))
    return result


def _price(
    rows: Sequence[ContractItem], quantity: int, on_sale: Optional[MarketTypePrice]
) -> tuple[Optional[Decimal], Optional[ItemReason]]:
    """What the quantity costs, or the first rule that says it has no usable price."""
    if any(row.is_blueprint_copy or row.category_id == BLUEPRINT_CATEGORY_ID for row in rows):
        return None, ItemReason.BLUEPRINT
    if rows[0].market_group_id is None:
        return None, ItemReason.NOT_ON_MARKET
    if on_sale is None:
        return None, ItemReason.NO_JITA_SELL_ORDERS
    # Tested on the whole supply. The price levels cover a quarter of it rounded up to a
    # whole unit, so they can hold one unit more than this allows.
    if (
        on_sale.sell_order_count < MIN_SELL_ORDERS
        or SUPPLY_DIVISOR * quantity > on_sale.sell_volume
    ):
        return None, ItemReason.THIN_MARKET
    cost = cost_to_buy(on_sale.sell_levels, quantity)
    if cost is None or not _is_near_average(cost, quantity, on_sale.average_price):
        return None, ItemReason.PRICE_DISPUTED
    return cost, None


def _is_near_average(cost: Decimal, quantity: int, average: Optional[Decimal]) -> bool:
    if average is None or average <= 0:
        return False
    expected = average * quantity
    return LOWEST_SHARE_OF_AVERAGE * expected <= cost <= HIGHEST_SHARE_OF_AVERAGE * expected


def _status(
    priced: Sequence[_OfferedType], unpriced: Sequence[_OfferedType]
) -> AppraisalStatus:
    if not priced:
        return AppraisalStatus.NONE
    return AppraisalStatus.PARTIAL if unpriced else AppraisalStatus.COMPLETE


def _total(types: Sequence[_OfferedType]) -> Optional[Decimal]:
    """What all of these cost together, or None if there are none or one has no price."""
    if not types or any(each.cost is None for each in types):
        return None
    return sum((each.cost for each in types), Decimal(0))


def _row_count(types: Iterable[_OfferedType]) -> int:
    return sum(len(each.rows) for each in types)


def _comparable_amounts(
    contract: Contract, reasons: Iterable[ContractReason]
) -> tuple[Optional[Decimal], Optional[Decimal]]:
    """The asking price and the buyout, each None unless it may be compared with a value.

    An auction's price is its starting bid, which says nothing about what it will sell for.
    """
    if not _NOT_BLOCKING.issuperset(reasons):
        return None, None
    if contract.type == ContractType.auction.value:
        has_buyout = contract.buyout is not None and contract.buyout > 0
        return None, contract.buyout if has_buyout else None
    if contract.type == ContractType.item_exchange.value:
        return contract.price, None
    return None, None


def _ratio(amount: Optional[Decimal], value: Optional[Decimal]) -> Optional[Decimal]:
    if amount is None or value is None or value <= 0:
        return None
    return Decimal(amount) / value
