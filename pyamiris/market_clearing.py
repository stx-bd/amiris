"""
Line-by-line Python port of the AMIRIS v5.1.1 day-ahead market clearing.

Java source (amiris-src, tag v5.1.1):
    src/main/java/agents/markets/meritOrder/Bid.java
    src/main/java/agents/markets/meritOrder/books/OrderBookItem.java
    src/main/java/agents/markets/meritOrder/books/OrderBook.java
    src/main/java/agents/markets/meritOrder/books/SupplyOrderBook.java
    src/main/java/agents/markets/meritOrder/books/DemandOrderBook.java
    src/main/java/agents/markets/meritOrder/MeritOrderKernel.java
    src/main/java/agents/markets/meritOrder/MarketClearing.java
    src/main/java/agents/markets/meritOrder/MarketClearingResult.java

Behaviour is kept identical (same sort stability, same virtual end bids, same tie
rules). FAME serialisation (Portable) and logging are dropped. Original AMIRIS is
Apache-2.0, (c) German Aerospace Center (DLR).
"""

from __future__ import annotations

import math
import random
import sys
from dataclasses import dataclass, field
from enum import Enum

# Constants.java
MINIMAL_PRICE_IN_EUR_PER_MWH = -500.0
SCARCITY_PRICE_IN_EUR_PER_MWH = 4000.0

JAVA_DOUBLE_MAX = sys.float_info.max  # Double.MAX_VALUE, used for the virtual end bids

# Java's DoubleStream.sum() is Kahan-compensated; JDK-8214761 changed how the compensation is
# applied in the final step (summands[0] - summands[1] instead of +). JAVA_SUM_FIX selects it.
JAVA_SUM_FIX = True


def java_double_key(x: float):
    """Sort key matching Double.compare: -0.0 sorts before 0.0 (Python treats them as equal)."""
    return (x, math.copysign(1.0, x))


def java_stream_sum(values) -> float:
    """java.util.stream.DoubleStream.sum() (Collectors.sumWithCompensation / computeFinalSum)."""
    s, c, simple = 0.0, 0.0, 0.0
    for v in values:
        tmp = v - c
        velvel = s + tmp
        c = (velvel - s) - tmp
        s = velvel
        simple += v
    total = (s - c) if JAVA_SUM_FIX else (s + c)
    if total != total and simple in (float("inf"), float("-inf")):
        return simple
    return total


def _java_long_hash(v: int) -> int:
    h = (v ^ (v >> 32)) & 0xFFFFFFFF          # Long.hashCode
    return h ^ (h >> 16)                       # HashMap.hash spreading


def java_hashmap_order(keys: list[int]) -> list[int]:
    """Iteration order of a java.util.HashMap<Long, ?> filled with `keys` in this order (default capacity 16,
    load factor 0.75; same-bucket keys keep insertion order). Needed wherever AMIRIS iterates such a map:
    floating-point summation order, and ties between equally-priced coupling candidates."""
    cap, threshold = 16, 12
    for size in range(1, len(keys) + 1):
        if size > threshold:
            cap, threshold = cap * 2, threshold * 2
    pos = {k: i for i, k in enumerate(keys)}
    return sorted(keys, key=lambda k: (_java_long_hash(k) & (cap - 1), pos[k]))


VIRTUAL_TRADER = -(2**63)             # Long.MIN_VALUE, trader id of the virtual end bids


# --------------------------------------------------------------------------- Bid.java
@dataclass
class Bid:
    energy_mwh: float
    price_eur_per_mwh: float
    marginal_cost: float = float("nan")

    def matches(self, other: "Bid") -> bool:
        # Java compares with ==, so NaN marginal costs never match (same here)
        return (self.price_eur_per_mwh == other.price_eur_per_mwh
                and self.energy_mwh == other.energy_mwh
                and self.marginal_cost == other.marginal_cost)


# ------------------------------------------------------------------- OrderBookItem.java
@dataclass
class OrderBookItem:
    bid: Bid
    trader: int
    cumulated_power_upper: float = float("nan")  # merit-order MW up to and including this bid
    awarded_power: float = float("nan")

    def __post_init__(self):
        if self.bid.energy_mwh < 0:
            raise ValueError(f"OrderBookItems with negative power received from Trader: {self.trader}")

    @property
    def block_power(self) -> float:
        return self.bid.energy_mwh

    @property
    def offer_price(self) -> float:
        return self.bid.price_eur_per_mwh

    @property
    def cumulated_power_lower(self) -> float:
        return self.cumulated_power_upper - self.block_power

    @property
    def not_awarded_power(self) -> float:
        return self.block_power - self.awarded_power


# ----------------------------------------------------------------------- OrderBook.java
class DistributionMethod(Enum):
    FIRST_COME_FIRST_SERVE = "FIRST_COME_FIRST_SERVE"  # in sorted (= insertion, for ties) order
    RANDOMIZE = "RANDOMIZE"                            # ties shuffled
    SAME_SHARES = "SAME_SHARES"                        # ties pro rata


class OrderBook:
    last_bid_value: float       # price of the zero-MW virtual bid appended at the end
    descending: bool            # sort direction by price

    def __init__(self):
        self.items: list[OrderBookItem] = []
        self.is_sorted = False
        self.awarded_price = float("nan")
        self.awarded_cumulative_power = float("nan")

    def add_bid(self, bid: Bid, trader: int) -> None:
        if self.is_sorted:
            raise RuntimeError("OrderBook is already sorted - cannot add further items.")
        self.items.append(OrderBookItem(bid, trader))

    def add_bids(self, bids, trader: int) -> None:
        for bid in bids:
            self.add_bid(bid, trader)

    def sort(self) -> None:
        """Close the book: add the virtual end bid, sort by price, cumulate MW."""
        if self.is_sorted:
            return
        self._add_virtual_last_bid()
        # Java List.sort is stable; Python's sort is stable for reverse=True as well,
        # so equal-price bids keep insertion order exactly as in AMIRIS.
        self.items.sort(key=lambda i: java_double_key(i.offer_price), reverse=self.descending)
        total = 0.0
        for item in self.items:
            total += item.block_power
            item.cumulated_power_upper = total
        self.is_sorted = True

    def _add_virtual_last_bid(self) -> None:
        last = Bid(0.0, self.last_bid_value, 0.0)
        if any(i.bid.matches(last) for i in self.items):
            return
        self.items.append(OrderBookItem(last, VIRTUAL_TRADER))

    def has_valid_bids(self) -> bool:
        return any(i.block_power > 0 for i in self.items)

    # --- awarding after clearing (OrderBook.updateAwardedPowerInBids) ---------
    def update_awarded_power(self, total_awarded: float, price: float, method: DistributionMethod) -> None:
        if not self.is_sorted:
            raise RuntimeError("OrderBook needs to be sorted before this operation can be executed!")
        self.awarded_price = price
        self.awarded_cumulative_power = total_awarded

        # Bids not at the clearing price: all-or-nothing by merit-order position
        for i in self.items:
            if i.offer_price != price:
                i.awarded_power = i.block_power if i.cumulated_power_upper <= total_awarded else 0.0

        # Bids exactly at the clearing price share the remainder
        price_setting = [i for i in self.items if i.offer_price == price]
        for i in price_setting:
            if i.block_power <= 0:
                i.awarded_power = 0.0
        price_setting = [i for i in price_setting if i.block_power > 0]
        if not price_setting:
            return

        available = total_awarded - min(i.cumulated_power_lower for i in price_setting)
        if method is DistributionMethod.FIRST_COME_FIRST_SERVE:
            self._award_in_order(available, price_setting)
        elif method is DistributionMethod.SAME_SHARES:
            share = available / java_stream_sum(i.block_power for i in price_setting)
            for i in price_setting:
                i.awarded_power = i.block_power * share
        elif method is DistributionMethod.RANDOMIZE:
            random.shuffle(price_setting)
            self._award_in_order(available, price_setting)
        else:
            raise RuntimeError(f"Power awarding method {method} not implemented!")

    @staticmethod
    def _award_in_order(available: float, items: list[OrderBookItem]) -> None:
        for i in items:
            awarded = min(i.block_power, available)
            i.awarded_power = awarded
            available -= awarded

    def traders_sum_of_power(self, trader: int) -> float:
        return sum(i.awarded_power for i in self.items if i.trader == trader)

    def __repr__(self):
        return "[" + ",".join(f"[{i.cumulated_power_upper},{i.offer_price}]" for i in self.items) + "]"


class SupplyOrderBook(OrderBook):
    last_bid_value = JAVA_DOUBLE_MAX   # cheapest first, virtual bid at +inf
    descending = False

    def highest_item(self) -> OrderBookItem:
        """Most expensive real (>0 MW) supply bid."""
        if not self.is_sorted:
            raise RuntimeError("Bids have not yet been sorted - most expensive bid is not yet known!")
        for i in reversed(self.items):
            if i.block_power > 0:
                return i
        raise RuntimeError("Could not find valid bid with blockPower > 0!")


class DemandOrderBook(OrderBook):
    last_bid_value = -JAVA_DOUBLE_MAX  # highest willingness-to-pay first, virtual bid at -inf
    descending = True

    def amount_of_power_shortage(self, highest_supply: OrderBookItem) -> float:
        """Demand bid above the most expensive supply offer that still went unserved."""
        if not self.is_sorted:
            raise RuntimeError("Bids have not yet been sorted - most expensive bid is not yet known!")
        p = highest_supply.offer_price
        return sum(i.not_awarded_power for i in self.items if i.offer_price > p and i.not_awarded_power > 0)


# ------------------------------------------------------------------ ClearingDetails.java
@dataclass
class ClearingDetails:
    traded_energy_mwh: float
    price_eur_per_mwh: float
    price_setting_demand_idx: int | None = None
    price_setting_supply_idx: int | None = None
    min_price_setting_demand: float = float("nan")  # MW demand can drop before the price changes


EMPTY_MARKET_RESULT = ClearingDetails(0.0, float("nan"))


class MeritOrderClearingError(Exception):
    pass


ERR_NON_POSITIVE_ORDER_BOOK = "MarketClearing failed: Demand or Supply order book not strictly positive."


# ----------------------------------------------------------------- MeritOrderKernel.java
def clear_market_simple(supply: SupplyOrderBook, demand: DemandOrderBook) -> ClearingDetails:
    """Walk the sorted supply (price ascending) and demand (price descending) step curves
    together, always advancing whichever has less cumulative MW, until demand price drops
    below supply price. The type of crossing decides the price (see branches below)."""
    supply.sort()
    demand.sort()
    s_bids, d_bids = supply.items, demand.items
    for book in (s_bids, d_bids):
        if book[-1].cumulated_power_upper <= 0:
            raise MeritOrderClearingError(ERR_NON_POSITIVE_ORDER_BOOK)

    last_supply_price = last_supply_power = 0.0
    last_demand_price = last_demand_power = 0.0
    s_idx = d_idx = 0

    while True:
        s, d = s_bids[s_idx], d_bids[d_idx]
        supply_price, demand_price = s.offer_price, d.offer_price
        supply_power, demand_power = s.cumulated_power_upper, d.cumulated_power_upper

        if demand_price < supply_price:  # curves have crossed
            if last_supply_power < last_demand_power:
                # Vertical demand step falls inside supply bid s -> supply bid s sets the price
                ps_demand = d_bids[d_idx - 1]
                return ClearingDetails(last_demand_power, supply_price, d_idx - 1, s_idx,
                                       ps_demand.cumulated_power_upper - s.cumulated_power_lower)
            if last_supply_power == last_demand_power:
                # Both curves step at the same MW -> midpoint of the price gap
                price = (max(last_supply_price, demand_price) + min(last_demand_price, supply_price)) / 2.0
                return ClearingDetails(last_supply_power, price, d_idx, s_idx,
                                       d.cumulated_power_upper - s.cumulated_power_lower)
            # Vertical supply step falls inside demand bid d -> demand bid d sets the price
            return ClearingDetails(last_supply_power, demand_price, d_idx, s_idx,
                                   d.cumulated_power_upper - s.cumulated_power_lower)

        if demand_price == supply_price:  # horizontal overlap at a common price
            return ClearingDetails(min(supply_power, demand_power), demand_price, d_idx, s_idx,
                                   d.cumulated_power_upper - s.cumulated_power_lower)

        # No cut yet: advance the side(s) with the smaller cumulative power
        if supply_power >= demand_power:
            last_demand_price, last_demand_power = demand_price, demand_power
            d_idx += 1
        if supply_power <= demand_power:
            last_supply_price, last_supply_power = supply_price, supply_power
            s_idx += 1


# ------------------------------------------------------------------- MarketClearing.java
class ShortagePriceMethod(Enum):
    ValueOfLostLoad = "ValueOfLostLoad"   # keep the cleared (demand-set) price
    LastSupplyPrice = "LastSupplyPrice"   # price = most expensive supply bid


@dataclass
class MarketClearingResult:
    traded_energy_mwh: float
    price_eur_per_mwh: float
    supply_book: SupplyOrderBook
    demand_book: DemandOrderBook
    details: ClearingDetails = field(repr=False, default=None)

    def system_cost_eur(self) -> float:
        return sum(i.awarded_power * i.bid.marginal_cost for i in self.supply_book.items
                   if math.isfinite(i.awarded_power) and math.isfinite(i.bid.marginal_cost))


def internal_clearing(supply: SupplyOrderBook, demand: DemandOrderBook) -> ClearingDetails:
    """Sort both books and find price and volume (no awards yet); an empty side gives EMPTY_MARKET_RESULT."""
    supply.sort()
    demand.sort()
    if not supply.has_valid_bids() or not demand.has_valid_bids():
        return EMPTY_MARKET_RESULT
    return clear_market_simple(supply, demand)


class MarketClearing:
    def __init__(self, distribution_method: DistributionMethod = DistributionMethod.FIRST_COME_FIRST_SERVE,
                 shortage_price_method: ShortagePriceMethod = ShortagePriceMethod.ValueOfLostLoad):
        self.distribution_method = distribution_method
        self.shortage_price_method = shortage_price_method

    def clear(self, supply: SupplyOrderBook, demand: DemandOrderBook) -> MarketClearingResult:
        details = internal_clearing(supply, demand)
        result = MarketClearingResult(details.traded_energy_mwh, details.price_eur_per_mwh, supply, demand, details)
        supply.update_awarded_power(result.traded_energy_mwh, result.price_eur_per_mwh, self.distribution_method)
        demand.update_awarded_power(result.traded_energy_mwh, result.price_eur_per_mwh, self.distribution_method)
        if demand.amount_of_power_shortage(supply.highest_item()) > 0:
            if self.shortage_price_method is ShortagePriceMethod.LastSupplyPrice:
                result.price_eur_per_mwh = supply.highest_item().offer_price
        return result
