# ABOUTME: Turns ESI's market order pages into Jita sell prices, and costs a quantity against them.
# ABOUTME: Pure arithmetic in exact decimals: no database, no HTTP, no clock.
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

# Jita IV - Moon 4 - Caldari Navy Assembly Plant.
JITA_STATION_ID = 60003760

# A contract may need at most one unit in this many of those on sale before its type counts
# as too thinly traded to price (spec §4.2), so no deeper level is ever read.
SUPPLY_SHARE_DIVISOR = 4

# One price and the units on sale at it.
PriceLevel = tuple[Decimal, int]


@dataclass(frozen=True)
class SellPrices:
    """What one type costs to buy at Jita."""

    # The cheapest quarter of the units on sale, cheapest first.
    levels: tuple[PriceLevel, ...]
    # Units and orders in the whole book, not only in `levels`.
    volume: int
    order_count: int


def cost_of_quantity(levels: Sequence[PriceLevel], quantity: int) -> Decimal:
    """What `quantity` units cost, taking the cheapest first.

    Raises ValueError when the levels hold fewer: a total for part of the quantity would
    pass for the price of all of it.
    """
    cost = Decimal(0)
    needed = quantity
    for price, units in levels:
        taken = min(needed, units)
        cost += price * taken
        needed -= taken
        if needed == 0:
            return cost
    raise ValueError(f"{quantity} units asked for, {quantity - needed} on record")


@dataclass
class _TypeOrders:
    """The Jita sell orders of one type, orders at the same price merged."""

    units_by_price: dict[Decimal, int] = field(default_factory=dict)
    order_count: int = 0

    def add(self, price: Decimal, units: int) -> None:
        self.units_by_price[price] = self.units_by_price.get(price, 0) + units
        self.order_count += 1

    def prices(self) -> SellPrices:
        volume = sum(self.units_by_price.values())
        still_to_keep = -(-volume // SUPPLY_SHARE_DIVISOR)  # rounded up to a whole unit
        levels: list[PriceLevel] = []
        for price in sorted(self.units_by_price):
            if still_to_keep == 0:
                break
            units = min(self.units_by_price[price], still_to_keep)
            levels.append((price, units))
            still_to_keep -= units
        return SellPrices(tuple(levels), volume, self.order_count)


class SellOrderBook:
    """Collects a region's orders page by page and keeps those selling at Jita 4-4.

    ESI rebuilds the list every few minutes, so an order can move to a later page while it
    is being read and arrive twice. Order IDs already seen are ignored, and so are orders
    with no units left, which would add a price that nothing can be bought at.
    """

    def __init__(self) -> None:
        self._seen_order_ids: set[int] = set()
        self._orders_by_type: dict[int, _TypeOrders] = {}

    @property
    def orders_kept(self) -> int:
        return len(self._seen_order_ids)

    def add_page(self, orders: Iterable[Mapping[str, Any]]) -> None:
        for order in orders:
            if order["is_buy_order"] or order["location_id"] != JITA_STATION_ID:
                continue
            if order["volume_remain"] < 1:
                continue
            if order["order_id"] in self._seen_order_ids:
                continue
            self._seen_order_ids.add(order["order_id"])
            self._orders_by_type.setdefault(order["type_id"], _TypeOrders()).add(
                Decimal(order["price"]), order["volume_remain"]
            )

    def prices(self) -> dict[int, SellPrices]:
        return {type_id: orders.prices() for type_id, orders in self._orders_by_type.items()}


def levels_for_storage(levels: Iterable[PriceLevel]) -> list[list[Any]]:
    """Levels as JSON holds them. Prices become strings, since a JSON number is read as a float."""
    return [[str(price), units] for price, units in levels]


def levels_from_storage(stored: Iterable[Sequence[Any]]) -> list[PriceLevel]:
    return [(Decimal(price), units) for price, units in stored]
