"""
Python port of AMIRIS v5.1.1 market coupling (multi-zone day-ahead markets).

Java source (amiris-src, tag v5.1.1, src/main/java/):
    agents/markets/MarketCoupling.java                   coupling agent
    agents/markets/MarketCouplingClient.java             transmission book at clearing time
    agents/markets/DayAheadMarketMultiZone.java          zone market: pre-coupling, final clearing, awards
    agents/markets/AllTransmissionCapacities.java        shared forward/backward line utilisation
    agents/markets/meritOrder/DemandBalancer.java        iterative demand shifting (the coupling algorithm)
    agents/markets/meritOrder/books/TransferOrderBook.java, TransmissionBook.java
    communications/portable/CouplingData.java, communications/message/TransmissionCapacity.java
    agents/trader/renewable/NoSupportTrader.java         renewables bid at marginal cost
    agents/trader/ImportTrader.java                      exogenous imports as supply bids
    agents/forecast/PowerForecastError.java              optional power forecast error

Semantics are kept identical, including Java HashMap iteration order where it can change
results (ties between equally-priced coupling candidates). FAME message serialisation is
replaced by explicit clones exactly where Java clones; objects passed by message in Java are
deep-copied by serialisation, which only matters if they are mutated later - they are not.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field, replace

from market_clearing import (JAVA_DOUBLE_MAX, Bid, ClearingDetails, DemandOrderBook, MarketClearing,
                             MarketClearingResult, MeritOrderClearingError, OrderBookItem, SupplyOrderBook,
                             internal_clearing, java_hashmap_order)


# ------------------------------------------------------------------------ book clones
def clone_bid(bid: Bid) -> Bid:
    return replace(bid)


def clone_supply(book: SupplyOrderBook) -> SupplyOrderBook:
    """SupplyOrderBook.clone: copies sort state and price/power; items get NaN cumulated power."""
    new = SupplyOrderBook()
    new.awarded_cumulative_power = book.awarded_cumulative_power
    new.awarded_price = book.awarded_price
    new.is_sorted = book.is_sorted
    new.items = [OrderBookItem(clone_bid(i.bid), i.trader) for i in book.items]
    return new


def clone_demand(book: DemandOrderBook) -> DemandOrderBook:
    """DemandOrderBook.clone: same, but always marked unsorted."""
    new = DemandOrderBook()
    new.awarded_cumulative_power = book.awarded_cumulative_power
    new.awarded_price = book.awarded_price
    new.is_sorted = False
    new.items = [OrderBookItem(clone_bid(i.bid), i.trader) for i in book.items]
    return new


def cumulated_power_of_items(book) -> float:
    """OrderBook.getCumulatePowerOfItems"""
    return sum(i.block_power for i in book.items)


# --------------------------------------------------------------- transfer / transmission
class TransferOrderBook:
    """Bids (by trader) moved between zones. Backed by a Java HashMap<Long, List<Bid>>."""

    def __init__(self):
        self._bids: dict[int, list[Bid]] = {}
        self._insertion: list[int] = []

    def add_bid(self, bid: Bid, trader: int) -> None:
        self.add_trader_bids(trader, [bid])

    def add_trader_bids(self, trader: int, bids: list[Bid]) -> None:
        if trader not in self._bids:
            self._bids[trader] = []
            self._insertion.append(trader)
        self._bids[trader].extend(bids)

    def traders(self) -> list[int]:
        return java_hashmap_order(self._insertion)

    def bids_of(self, trader: int) -> list[Bid]:
        return self._bids.get(trader)

    def clone(self) -> "TransferOrderBook":
        new = TransferOrderBook()
        for t in self.traders():
            new.add_trader_bids(t, [clone_bid(b) for b in self._bids[t]])
        return new

    def energy_sum_for_trader(self, trader: int) -> float:
        return sum(b.energy_mwh for b in self._bids.get(trader, []))

    def accumulated_energy(self) -> float:
        return sum(sum(b.energy_mwh for b in self._bids[t]) for t in self.traders())


@dataclass
class TransmissionCapacity:
    target: str
    capacity_mw: float


@dataclass
class TransmissionBook:
    origin: str
    capacities: list[TransmissionCapacity] = field(default_factory=list)

    def clone(self) -> "TransmissionBook":
        return TransmissionBook(self.origin, [replace(c) for c in self.capacities])


@dataclass
class CouplingData:
    clearing_time: float
    demand: DemandOrderBook
    supply: SupplyOrderBook
    transmission: TransmissionBook
    imports: TransferOrderBook = field(default_factory=TransferOrderBook)
    exports: TransferOrderBook = field(default_factory=TransferOrderBook)

    @property
    def origin(self) -> str:
        return self.transmission.origin

    def transmission_to(self, target: str) -> float:
        for tc in self.transmission.capacities:
            if tc.target == target:
                return tc.capacity_mw
        return 0.0

    def update_import_book(self, transfer: TransferOrderBook) -> None:
        for t in transfer.traders():
            self.imports.add_trader_bids(t, transfer.bids_of(t))

    def update_export_book(self, transfer: TransferOrderBook) -> None:
        for t in transfer.traders():
            self.exports.add_trader_bids(t, transfer.bids_of(t))

    def clone(self) -> "CouplingData":
        return CouplingData(self.clearing_time, clone_demand(self.demand), clone_supply(self.supply),
                            self.transmission.clone(), self.imports.clone(), self.exports.clone())


class AllTransmissionCapacities:
    """One record per unordered zone pair (keyed low id -> high id). Flow low->high uses the
    forward maximum; flow high->low uses the backward maximum. Utilisation is shared and signed,
    so flow in one direction frees capacity in the other."""

    class _Data:
        def __init__(self):
            self.max_forwards = 0.0
            self.max_backwards = 0.0
            self.utilised = 0.0

    def __init__(self):
        self._caps: dict[int, dict[int, AllTransmissionCapacities._Data]] = {}

    def reset(self):
        for targets in self._caps.values():
            for d in targets.values():
                d.max_forwards = d.max_backwards = d.utilised = 0.0

    def _get(self, origin: int, target: int):
        if origin == target:
            raise RuntimeError("Transmission capacities with same origin and target are disallowed.")
        lo, hi = min(origin, target), max(origin, target)
        d = self._caps.setdefault(lo, {}).setdefault(hi, AllTransmissionCapacities._Data())
        return d, origin < target

    def register(self, origin: int, target: int, capacity_mw: float):
        d, forwards = self._get(origin, target)
        if forwards:
            d.max_forwards = capacity_mw
        else:
            d.max_backwards = capacity_mw

    def remaining(self, origin: int, target: int) -> float:
        d, forwards = self._get(origin, target)
        return d.max_forwards - d.utilised if forwards else d.max_backwards + d.utilised

    def add_transmission(self, origin: int, target: int, mw: float):
        d, forwards = self._get(origin, target)
        d.utilised += mw if forwards else -mw


# --------------------------------------------------------------------- DemandBalancer.java
MIN_SHIFT_AMOUNT_IN_MWH = 0.1
MIN_TRADED_ENERGY_IN_MWH = 1e-6


@dataclass
class _DemandShift:
    expensive: int
    cheap: int
    shifted: float
    new_demand_expensive: DemandOrderBook
    new_demand_cheap: DemandOrderBook
    transfer: TransferOrderBook


class DemandBalancer:
    """Repeatedly moves demand from the most expensive zone to a cheaper connected zone
    (largest price gap first), in steps just big enough to change the expensive zone's price,
    until no further shift lowers a price gap or capacity runs out."""

    def __init__(self, min_effective_demand_offset: float = 1.0, max_shift_per_iteration: float = JAVA_DOUBLE_MAX):
        self.min_offset = min_effective_demand_offset
        self.max_shift = max_shift_per_iteration
        self.capacities = AllTransmissionCapacities()
        self.requests: dict[int, CouplingData] = {}
        self._order: list[int] = []
        self.results: dict[int, ClearingDetails] = {}
        self.iterations = 0

    def balance(self, requests: dict[int, CouplingData], insertion_order: list[int]) -> None:
        self.results = {}
        self.capacities.reset()
        self.requests = requests
        self._order = java_hashmap_order(insertion_order)
        self.iterations = 0
        partners = self._coupling_partners()
        for zid in self._order:  # initialiseClearingResults iterates couplingPartners.keySet()
            self._clearing(zid)
        while True:
            shift = self._next_coupling_pair(partners)
            if shift is None:
                break
            self._apply(shift)
            self.iterations += 1

    def _coupling_partners(self) -> dict[int, list[int]]:
        partners = {}
        for cand in self._order:
            cdata = self.requests[cand]
            lst = []
            for partner in self._order:
                if partner != cand:
                    cap = self.requests[partner].transmission_to(cdata.origin)
                    self.capacities.register(partner, cand, cap)
                    if cap > 0:
                        lst.append(partner)
            partners[cand] = lst
        return partners

    def _clearing(self, zid: int) -> ClearingDetails:
        r = self.results.get(zid)
        if r is None:
            req = self.requests[zid]
            r = internal_clearing(req.supply, req.demand)
            self.results[zid] = r
        return r

    def _price_diff(self, a: int, b: int) -> float:
        return self._clearing(a).price_eur_per_mwh - self._clearing(b).price_eur_per_mwh

    def _next_coupling_pair(self, partners) -> _DemandShift | None:
        best, largest = None, 0.0
        for cand in self._order:
            tmp = self._best_partner(cand, partners[cand])
            if tmp is not None:
                diff = self._price_diff(tmp.expensive, tmp.cheap)
                if diff > largest:
                    best, largest = tmp, diff
        return best

    def _best_partner(self, cand: int, partners: list[int]) -> _DemandShift | None:
        best, largest = None, 0.0
        cand_price = self._clearing(cand).price_eur_per_mwh
        for p in partners:
            p_price = self._clearing(p).price_eur_per_mwh
            tmp = self._min_shift_causing_price_change(cand, p)
            if tmp is not None:
                diff = cand_price - p_price
                if diff > largest:
                    best, largest = tmp, diff
        return best

    def _min_shift_causing_price_change(self, expensive: int, cheap: int) -> _DemandShift | None:
        exp_data, cheap_data = self.requests[expensive], self.requests[cheap]
        cap = self.capacities.remaining(cheap, expensive)
        if cap <= 0:
            return None
        c_exp, c_cheap = self._clearing(expensive), self._clearing(cheap)
        if c_exp.price_eur_per_mwh <= c_cheap.price_eur_per_mwh:  # False for NaN, like Java
            return None
        if c_exp.min_price_setting_demand <= 0:
            return None
        if c_exp.traded_energy_mwh < MIN_TRADED_ENERGY_IN_MWH:
            return None
        to_shift = c_exp.min_price_setting_demand + self.min_offset
        to_shift = min(cap, to_shift)
        supply_cheap = cumulated_power_of_items(cheap_data.supply)
        demand_cheap = cumulated_power_of_items(cheap_data.demand)
        if supply_cheap <= demand_cheap:
            return None
        if supply_cheap < demand_cheap + to_shift:
            to_shift = supply_cheap - demand_cheap
        to_shift = min(self.max_shift, to_shift)
        to_shift = math.floor(to_shift * 10) / 10.0
        if to_shift < MIN_SHIFT_AMOUNT_IN_MWH:
            return None
        shift = self._shift_demand(expensive, cheap, to_shift, c_exp.price_setting_demand_idx,
                                   exp_data.demand, cheap_data.demand)
        try:
            new_exp = internal_clearing(exp_data.supply, shift.new_demand_expensive)
            new_cheap = internal_clearing(cheap_data.supply, shift.new_demand_cheap)
        except MeritOrderClearingError as e:
            raise RuntimeError(f"Could not calculate demand shift between {expensive} and {cheap}") from e
        if new_exp.price_eur_per_mwh < new_cheap.price_eur_per_mwh:
            return None
        return shift

    def _shift_demand(self, expensive, cheap, to_shift, start_idx, book_exp, book_cheap) -> _DemandShift:
        new_exp = DemandOrderBook()
        new_cheap = clone_demand(book_cheap)
        transfer = TransferOrderBook()
        exp_clone = clone_demand(book_exp)
        exp_clone.sort()  # getOrderBookItems() sorts the clone
        items = exp_clone.items
        # shiftDemand_nonAwardedBids: bids beyond the price-setting one stay home
        for i in range(len(items) - 1, start_idx, -1):
            new_exp.add_bid(items[i].bid, items[i].trader)
        # shiftDemand_AwardedBids: walk down from the price-setting bid, moving demand abroad
        current = previous = 0.0
        for i in range(start_idx, -1, -1):
            item = items[i]
            bid = item.bid
            this = bid.energy_mwh
            if this == 0:
                continue
            if current < to_shift:
                previous = current
                current += this
                if current > to_shift:
                    remaining_bid, shifting_bid = _split_bid(bid, to_shift - previous)
                    new_exp.add_bid(remaining_bid, item.trader)
                    new_cheap.add_bid(shifting_bid, item.trader)
                    transfer.add_bid(shifting_bid, item.trader)
                    current = to_shift
                else:
                    new_cheap.add_bid(bid, item.trader)
                    transfer.add_bid(bid, item.trader)
            else:
                new_exp.add_bid(bid, item.trader)
        return _DemandShift(expensive, cheap, to_shift, new_exp, new_cheap, transfer)

    def _apply(self, s: _DemandShift) -> None:
        exp_data, cheap_data = self.requests[s.expensive], self.requests[s.cheap]
        try:
            new_exp = internal_clearing(exp_data.supply, s.new_demand_expensive)
            new_cheap = internal_clearing(cheap_data.supply, s.new_demand_cheap)
        except MeritOrderClearingError as e:
            raise RuntimeError(f"Could not apply demand shift between {s.expensive} and {s.cheap}") from e
        exp_data.demand = s.new_demand_expensive
        exp_data.update_import_book(s.transfer)
        self.results[s.expensive] = new_exp
        cheap_data.demand = s.new_demand_cheap
        self.capacities.add_transmission(s.cheap, s.expensive, s.shifted)
        cheap_data.update_export_book(s.transfer)
        self.results[s.cheap] = new_cheap


def _split_bid(bid: Bid, energy_to_shift: float) -> tuple[Bid, Bid]:
    """DemandBalancer.splitBid: the original bid object keeps the remainder (mutated in place)."""
    remain = bid.energy_mwh - energy_to_shift
    shifting = clone_bid(bid)
    bid.energy_mwh = remain
    shifting.energy_mwh = energy_to_shift
    return bid, shifting


# ---------------------------------------------------------------------- MarketCoupling.java
class MarketCoupling:
    def __init__(self, agent_id: int, min_offset: float = 1.0, max_shift: float = JAVA_DOUBLE_MAX):
        self.agent_id = agent_id
        self.balancer = DemandBalancer(min_offset, max_shift)
        self.last_capacity_report: list[dict] = []

    def clear(self, requests_in_message_order: list[tuple[int, CouplingData]],
              write_results: bool = True) -> dict[int, CouplingData]:
        """write_results=False for forecast couplings (Java writes no output for them)."""
        initial = {zid: req.transmission for zid, req in requests_in_message_order}
        requests = {zid: req.clone() for zid, req in requests_in_message_order}
        order = [zid for zid, _ in requests_in_message_order]
        self.balancer.balance(requests, order)
        if write_results:
            self._write_results(requests, initial, order)
        return requests

    def _write_results(self, requests, initial, order):
        """AvailableTransferCapacityInMWH / UsedTransferCapacityInMWH per (origin, target)."""
        by_zone = {requests[z].origin: z for z in order}
        self.last_capacity_report = []
        for origin in java_hashmap_order(order):
            for tc in initial[origin].capacities:
                target = by_zone[tc.target]
                remaining = self.balancer.capacities.remaining(origin, target)
                self.last_capacity_report.append({"origin": origin, "target": target, "available": tc.capacity_mw,
                                                  "used": tc.capacity_mw - remaining})


# --------------------------------------------------------------- DayAheadMarketMultiZone.java
@dataclass
class Award:
    supply_mwh: float
    demand_mwh: float
    price: float


class DayAheadMarketMultiZone:
    def __init__(self, agent_id: int, zone: str, transmission: dict, clearing: MarketClearing):
        self.agent_id = agent_id
        self.zone = zone
        self.transmission = transmission  # target zone -> TimeSeries (MW)
        self.clearing = clearing
        self.supply = SupplyOrderBook()
        self.demand = DemandOrderBook()
        self.out: dict = {}

    def digest_bids(self, bids_by_trader: list[tuple[int, list[Bid], list[Bid]]]) -> None:
        """MarketClearing.fillOrderBooksWithTraderBids (message order = list order)."""
        self.supply, self.demand = SupplyOrderBook(), DemandOrderBook()
        for trader, supply_bids, demand_bids in bids_by_trader:
            self.supply.add_bids(supply_bids or [], trader)
            self.demand.add_bids(demand_bids or [], trader)

    def provide_transmission_and_bids(self, ts: float) -> CouplingData:
        """Pre-coupling clearing on clones (output only), then hand the books to MarketCoupling."""
        book = TransmissionBook(self.zone, [TransmissionCapacity(t, s.value_earlier_equal(ts))
                                            for t, s in self.transmission.items()])
        pre = self.clearing.clear(clone_supply(self.supply), clone_demand(self.demand))
        self.out = {"pre_price": pre.price_eur_per_mwh, "pre_traded": pre.traded_energy_mwh,
                    "pre_cost": pre.system_cost_eur()}
        return CouplingData(ts, self.demand, self.supply, book)

    def clear_market(self, coupled: CouplingData | None, receivers: list[int]) -> dict[int, Award]:
        if coupled is not None:
            self.demand, self.supply = coupled.demand, coupled.supply
            imports, exports = coupled.imports, coupled.exports
        else:
            imports, exports = TransferOrderBook(), TransferOrderBook()
        res: MarketClearingResult = self.clearing.clear(self.supply, self.demand)
        net_imp, net_exp = imports.accumulated_energy(), exports.accumulated_energy()
        if net_imp > net_exp:
            net_imp, net_exp = net_imp - net_exp, 0.0
        else:
            net_imp, net_exp = 0.0, net_exp - net_imp
        self.out.update({"price": res.price_eur_per_mwh, "traded": res.traded_energy_mwh,
                         "cost": res.system_cost_eur(), "net_import": net_imp, "net_export": net_exp})
        awards = {}
        for r in receivers:  # sendAwardsToTraders
            supply = res.supply_book.traders_sum_of_power(r)
            demand = (res.demand_book.traders_sum_of_power(r) + imports.energy_sum_for_trader(r)
                      - exports.energy_sum_for_trader(r))
            awards[r] = Award(supply, demand, res.price_eur_per_mwh)
        return awards


# ------------------------------------------------------------------- traders new in this port
class PowerForecastError:
    """factor = max(0, 1 + N(mean, sd)). Uses Python's RNG: with sd > 0 values are not
    bit-identical to AMIRIS (Java Random + FAME seed derivation not ported)."""

    def __init__(self, mean: float, sd: float, seed: int = 1):
        self.mean, self.sd = mean, sd
        self.rng = random.Random(seed)

    def apply(self, power: float) -> float:
        g = self.rng.gauss(0.0, 1.0) if self.sd != 0 else 0.0
        return power * max(0.0, 1 + g * self.sd + self.mean)


class NoSupportTrader:
    """Renewables without support: offered at their marginal cost (power with optional error)."""

    def __init__(self, agent_id: int, error: PowerForecastError | None = None, share_of_revenues: float = 0.0):
        self.agent_id = agent_id
        self.error = error
        self.share_of_revenues = share_of_revenues

    def bid(self, op, mw: float, cost: float, ts: float) -> Bid:
        power = self.error.apply(mw) if self.error else mw
        return Bid(power, cost, cost)

    def payout(self, support: float, market_revenue: float) -> float:
        """NoSupportTrader.applyPayoutStrategy: market revenue minus the trader's share (no support)."""
        return market_revenue * (1 - self.share_of_revenues)


@dataclass
class ImportTrader:
    """Exogenous imports: one supply bid per import series at its import cost."""
    agent_id: int
    imports: list = field(default_factory=list)  # (energy TimeSeries, cost TimeSeries)

    def bids(self, ts: float) -> list[Bid]:
        return [Bid(e.value_linear(ts), c.value_linear(ts)) for e, c in self.imports]
