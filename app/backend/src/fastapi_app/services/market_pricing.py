# ABOUTME: Reduces ESI's order pages to what each type costs at Jita, and costs a quantity against that.
# ABOUTME: Holds no I/O, so the refresh job and the appraisal rules share one definition of a price.
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

# Jita IV - Moon 4 - Caldari Navy Assembly Plant.
JITA_STATION_ID = 60003760

# A contract may hold at most one unit in this many of those on sale. Beyond that the market is
# too thin to price it from, so deeper price levels would never be read and are not kept.
SUPPLY_DIVISOR = 4

# (price, units on sale at that price)
PriceLevel = tuple[Decimal, int]


@dataclass(frozen=True)
class TypeSupply:
    """What is on sale of one type at Jita.

    `levels` runs from the cheapest and covers the cheapest quarter of `units`, rounded up.
    `units` and `order_count` describe the whole supply.
    """

    levels: tuple[PriceLevel, ...]
    units: int
    order_count: int


class SellOrderBook:
    """The Jita sell orders of any number of order pages.

    ESI rebuilds the book every few minutes, so an order can move to a page that is read later.
    It is counted the first time it is seen.
    """

    def __init__(self) -> None:
        self._seen: set[int] = set()
        self._units_by_price: dict[int, dict[Decimal, int]] = {}
        self._order_counts: dict[int, int] = {}

    @property
    def order_count(self) -> int:
        return len(self._seen)

    def add_page(self, orders: Iterable[Mapping[str, Any]]) -> None:
        for order in orders:
            if order["is_buy_order"] or order["location_id"] != JITA_STATION_ID:
                continue
            if order["volume_remain"] <= 0 or order["order_id"] in self._seen:
                continue
            self._seen.add(order["order_id"])
            type_id = order["type_id"]
            prices = self._units_by_price.setdefault(type_id, {})
            prices[order["price"]] = prices.get(order["price"], 0) + order["volume_remain"]
            self._order_counts[type_id] = self._order_counts.get(type_id, 0) + 1

    def supply(self) -> dict[int, TypeSupply]:
        return {
            type_id: _summarize(prices, self._order_counts[type_id])
            for type_id, prices in self._units_by_price.items()
        }


def _summarize(units_by_price: Mapping[Decimal, int], order_count: int) -> TypeSupply:
    units = sum(units_by_price.values())
    still_to_keep = -(-units // SUPPLY_DIVISOR)
    levels: list[PriceLevel] = []
    for price in sorted(units_by_price):
        if still_to_keep == 0:
            break
        kept = min(units_by_price[price], still_to_keep)
        levels.append((price, kept))
        still_to_keep -= kept
    return TypeSupply(tuple(levels), units, order_count)


def cost_to_buy(levels: Sequence[PriceLevel], quantity: int) -> Decimal | None:
    """What `quantity` units cost from the cheapest level up, or None if the levels run out."""
    cost = Decimal(0)
    for price, units in levels:
        bought = min(units, quantity)
        cost += price * bought
        quantity -= bought
        if quantity == 0:
            return cost
    return None
