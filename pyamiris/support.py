"""
Python port of the AMIRIS v5.1.1 renewable support instruments (single zone).

Java source (amiris-src, tag v5.1.1, src/main/java/agents/):
    policy/PolicyItem.java         eligibility of hours at negative prices (calcEligibleHours)
    policy/Fit.java, Mpfix.java, Mpvar.java, Cfd.java, Cp.java, FinancialCfd.java   policy items
    policy/SupportPolicy.java      calcSupportPerRequest: payout = infeed * rate + capacity * capacity rate
    trader/renewable/bidding/FixedPremium.java, VariablePremium.java, ContractForDifferences.java,
        AtMarginalCost.java, PremiumBased.java        bidding price per support instrument
    trader/renewable/AggregatorTrader.java            assignDispatch (price bins), payout bookkeeping

Not ported: hydrogen policies (agents/policy/hydrogen), forecast errors of the aggregator.

Deviation from AMIRIS v5.1.1 (STX extension): `IsEligibleAtNegativePrices` is read as the maximum number of
consecutive negative-price hours a plant keeps its market premium for (EEG §51 style): 0 = never eligible,
N > 0 = runs of up to N hours are eligible, longer runs lose the premium for the whole run (e.g. 3, 6; 24 for
"no cutoff"). Missing = always eligible. Java reads any value > 0 as "always eligible" and its schema only allows
0 / 1, so scenarios using values other than 0 behave differently in Java. Bidding uses the realised number of
consecutive negative hours just before the delivery hour (calcPreviousNegativeHours, which returns 0 in Java).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from market_clearing import java_double_key, java_stream_sum

BIN_WIDTH = 1e-5  # AggregatorTrader.BIN_WIDTH
INFINITE_NEGATIVE_HOURS = -1  # PolicyItem.INFINITE_NEGATIVE_HOURS

# Carriers whose market value is weighted by the carrier's yield potential (MarketData.calcMarketValue)
YIELD_WEIGHTED_CARRIERS = {"PV", "WindOn", "WindOff"}


# ------------------------------------------------------------------------- PolicyItem.java
def read_max_negative_hours(cfg: dict) -> int:
    """IsEligibleAtNegativePrices = maximum consecutive negative-price hours with premium (0 = never);
    missing -> INFINITE_NEGATIVE_HOURS. (Java: any value > 0 -> infinite; see module docstring.)"""
    if "IsEligibleAtNegativePrices" not in cfg:
        return INFINITE_NEGATIVE_HOURS
    value = cfg["IsEligibleAtNegativePrices"]
    if value < 0 or value != int(value):
        raise ValueError(f"IsEligibleAtNegativePrices must be a whole number of hours >= 0, got {value}")
    return int(value)


def is_eligible(max_negative_hours: int, actual_negative_hours: int) -> bool:
    return max_negative_hours == INFINITE_NEGATIVE_HOURS or actual_negative_hours <= max_negative_hours


def calc_eligible_hours(max_negative_hours: int, prices: list[float]) -> list[bool]:
    """PolicyItem.calcEligibleHours for consecutive hours with the given power prices.
    A run of negative-price hours is eligible if its length is within the allowed maximum; the run
    is decided when the next non-negative hour (or the end of the list) is reached."""
    eligible: list = []
    negative_run = 0
    for price in prices:
        if price < 0:
            negative_run += 1
            eligible.append(None)
        else:
            block_eligible = is_eligible(max_negative_hours, negative_run)
            _update_ending_nulls(block_eligible, eligible)
            eligible.append(True)
            negative_run = 0
    _update_ending_nulls(is_eligible(max_negative_hours, negative_run), eligible)
    return eligible


def _update_ending_nulls(target: bool, eligible: list) -> None:
    i = len(eligible) - 1
    while i >= 0 and eligible[i] is None:
        eligible[i] = target
        i -= 1


class PolicyItem:
    """Common interface. `period_start` is a FAME time in seconds since the epoch; infeed and
    prices are lists in ascending time order (TreeMap order)."""
    instrument = ""
    is_market_premium = False
    max_negative_hours = INFINITE_NEGATIVE_HOURS

    def is_eligible(self, actual_negative_hours: int) -> bool:
        return is_eligible(self.max_negative_hours, actual_negative_hours)

    def _masked_infeed_sum(self, infeed, prices) -> float:
        eligible = calc_eligible_hours(self.max_negative_hours, prices)
        return java_stream_sum([v if ok else 0 for v, ok in zip(infeed, eligible)])  # mapToDouble(..).sum()

    def eligible_infeed(self, times, infeed, prices, installed_mw) -> float:
        raise NotImplementedError

    def infeed_rate(self, period_start: float, market_value: float) -> float:
        raise NotImplementedError

    def eligible_capacity(self, installed_mw: float) -> float:
        return 0.0

    def capacity_rate(self, period_start: float) -> float:
        return 0.0


@dataclass
class Fit(PolicyItem):
    """Fit.java"""
    ts_fit: object
    instrument = "FIT"

    def eligible_infeed(self, times, infeed, prices, installed_mw):
        return java_stream_sum(infeed)

    def infeed_rate(self, period_start, market_value):
        return self.ts_fit.value_earlier_equal(period_start)


class MarketPremiumItem(PolicyItem):
    """Shared by MPVAR, MPFIX and CFD: paid per eligible MWh of infeed (hours in too-long runs of
    negative prices excluded), at the market premium of the accounting period."""
    is_market_premium = True

    def eligible_infeed(self, times, infeed, prices, installed_mw):
        return self._masked_infeed_sum(infeed, prices)

    def calc_market_premium(self, market_value: float, time: float) -> float:
        raise NotImplementedError

    def infeed_rate(self, period_start, market_value):
        return self.calc_market_premium(market_value, period_start)


class CapacityItem(PolicyItem):
    """Shared by CP and FINANCIAL_CFD: paid per installed MW at the `premium` rate of the period."""

    def eligible_capacity(self, installed_mw):
        return installed_mw

    def capacity_rate(self, period_start):
        return self.premium.value_earlier_equal(period_start)


@dataclass
class Mpvar(MarketPremiumItem):
    """Mpvar.java: variable market premium = max(0, LCOE - market value)."""
    lcoe: object
    max_negative_hours: int = INFINITE_NEGATIVE_HOURS
    instrument = "MPVAR"

    def calc_market_premium(self, market_value: float, time: float) -> float:
        return max(0.0, self.lcoe.value_earlier_equal(time) - market_value)


@dataclass
class Mpfix(MarketPremiumItem):
    """Mpfix.java: fixed market premium, independent of the market value."""
    premium: object
    max_negative_hours: int = INFINITE_NEGATIVE_HOURS
    instrument = "MPFIX"

    def get_premium(self, time: float) -> float:
        value = self.premium.value_earlier_equal(time)
        if value < 0:
            raise RuntimeError(f"Fixed market premium was negative at: {time}")
        return value

    def infeed_rate(self, period_start, market_value):  # payout rate: unlike get_premium, no negativity check
        return self.premium.value_earlier_equal(period_start)

    def calc_market_premium(self, market_value: float, time: float) -> float:
        return self.get_premium(time)


@dataclass
class Cfd(MarketPremiumItem):
    """Cfd.java: contract for differences, premium = LCOE - market value (may be negative)."""
    lcoe: object
    max_negative_hours: int = INFINITE_NEGATIVE_HOURS
    instrument = "CFD"

    def calc_market_premium(self, market_value: float, time: float) -> float:
        return self.lcoe.value_earlier_equal(time) - market_value


@dataclass
class Cp(CapacityItem):
    """Cp.java: capacity premium in EUR per installed MW and accounting period."""
    premium: object
    instrument = "CP"

    def eligible_infeed(self, times, infeed, prices, installed_mw):
        return 0.0

    def infeed_rate(self, period_start, market_value):
        return 0.0


@dataclass
class FinancialCfd(CapacityItem):
    """FinancialCfd.java: capacity-based payment minus the market revenue of a reference plant."""
    reference_yield: object
    premium: object
    instrument = "FINANCIAL_CFD"

    def eligible_infeed(self, times, infeed, prices, installed_mw):
        # Not the real infeed but the negative profit total of the reference plant
        reference_profit = 0.0
        for time, price in zip(times, prices):
            if price > 0:
                reference_profit += price * self.reference_yield.value_linear(time)
        return -installed_mw * reference_profit

    def infeed_rate(self, period_start, market_value):
        return 1.0


def build_policy_item(instrument: str, cfg: dict, ts) -> PolicyItem:
    """SupportPolicy.loadSetSupportData / PolicyItem.buildPolicy; `ts` builds a TimeSeries."""
    if instrument == "FIT":
        return Fit(ts(cfg["TsFit"]))
    if instrument == "MPVAR":
        return Mpvar(ts(cfg["Lcoe"]), read_max_negative_hours(cfg))
    if instrument == "MPFIX":
        return Mpfix(ts(cfg["Premium"]), read_max_negative_hours(cfg))
    if instrument == "CFD":
        return Cfd(ts(cfg["Lcoe"]), read_max_negative_hours(cfg))
    if instrument == "CP":
        return Cp(ts(cfg["Premium"]))
    if instrument == "FINANCIAL_CFD":
        return FinancialCfd(ts(cfg["ReferenceYieldProfile"]), ts(cfg["Premium"]))
    raise NotImplementedError(f"support instrument {instrument}")


SUPPORT_INSTRUMENTS = ("FIT", "MPVAR", "MPFIX", "CFD", "CP", "FINANCIAL_CFD")


def calc_support(item: PolicyItem, times, infeed, prices, installed_mw, period_start, market_value):
    """SupportPolicy.calcSupportPerRequest -> (support payout in EUR, market premium in EUR/MWh).
    A negative payout is a refund (CFD)."""
    infeed_mwh = item.eligible_infeed(times, infeed, prices, installed_mw)
    infeed_rate = item.infeed_rate(period_start, market_value)
    market_premium = infeed_rate if item.is_market_premium else 0
    capacity_mw = item.eligible_capacity(installed_mw)
    capacity_rate = item.capacity_rate(period_start)
    return infeed_mwh * infeed_rate + capacity_mw * capacity_rate, market_premium


# -------------------------------------------------------- bidding (trader/renewable/bidding)
class PremiumBased:
    """PremiumBased.java: how the expected market premium is estimated.
    PREVIOUS_MONTH uses the premium of the last accounting period (0 before the first payout),
    FROM_FILE uses the market value forecast of the energy carrier at the delivery time."""

    def __init__(self, method: str = "PREVIOUS_MONTH", forecasts: dict | None = None):
        if method not in ("PREVIOUS_MONTH", "FROM_FILE"):
            raise NotImplementedError(f"market value forecast method {method}")
        self.method = method
        self.forecasts = forecasts or {}  # energy carrier -> TimeSeries

    def expected_premium(self, item, carrier: str, previous_premium, time: float) -> float:
        if self.method == "PREVIOUS_MONTH":
            return 0.0 if previous_premium is None else previous_premium
        forecast = self.forecasts.get(carrier)
        if forecast is None:
            raise RuntimeError(f"market value forecast not specified for energy carrier: {carrier}")
        return item.calc_market_premium(forecast.value_earlier_equal(time), time)


def calc_bidding_price(instrument: str, item: PolicyItem, premium_based: PremiumBased, marginal_cost: float,
                       carrier: str, previous_premium, time: float, previous_negative_hours: int = 0) -> float:
    """BiddingStrategy.calcBiddingPrice of the strategy configured for the support instrument.
    `previous_negative_hours`: consecutive negative-price hours just before `time` (0 in Java v5.1.1)."""
    if instrument in ("CP", "FINANCIAL_CFD"):
        return marginal_cost  # AtMarginalCost
    if instrument == "MPFIX":      # FixedPremium: the premium is known, no forecast needed
        premium = item.get_premium(time)
    elif instrument == "MPVAR":    # VariablePremium: expected premium is never negative
        premium = max(0.0, premium_based.expected_premium(item, carrier, previous_premium, time))
    elif instrument == "CFD":      # ContractForDifferences: expected premium may be negative
        premium = premium_based.expected_premium(item, carrier, previous_premium, time)
    else:
        raise NotImplementedError(f"support instrument {instrument} is not configured for bidding")
    # this hour would be number `previous + 1` of a negative run: bid below cost only while still eligible
    negative_hour_risk = previous_negative_hours + 1
    if item.is_eligible(negative_hour_risk):
        return marginal_cost - premium
    return max(0.0, marginal_cost - premium)


# ------------------------------------------------------- AggregatorTrader.assignDispatch
def assign_dispatch(bids: list[tuple[int, float, float]], awarded_energy: float):
    """AggregatorTrader.assignDispatch: distribute the trader's awarded energy over its clients.
    `bids` = [(producer id, power potential, offer price)] in the order the marginals arrived.
    Dispatch goes to the cheapest offer-price bins first; within a bin (prices within 1e-5)
    every client gets the same share of its potential. Returns ([(producer id, dispatched MWh)] in the
    order Java processes them, total production potential = the TrueGenerationPotentialInMWH output)."""
    ordered = sorted(bids, key=lambda b: java_double_key(b[2]))  # List.sort with comparingDouble: stable
    bins: list[list] = []
    lowest_in_bin = -math.inf
    for bid in ordered:
        if bid[2] - BIN_WIDTH > lowest_in_bin:
            lowest_in_bin = bid[2]
            bins.append([])
        bins[-1].append(bid)
    energy_to_dispatch = awarded_energy
    result = []
    total_potential = 0.0
    for bin_bids in bins:  # HashMap<Integer, ...> with keys 0..n iterates in ascending key order
        potential_in_bin = java_stream_sum([b[1] for b in bin_bids])
        total_potential += potential_in_bin
        share = 0.0
        if potential_in_bin != 0:
            share = min(1.0, energy_to_dispatch / potential_in_bin)
        for producer, potential, _ in bin_bids:
            dispatched = share * potential
            energy_to_dispatch = max(0.0, energy_to_dispatch - dispatched)
            result.append((producer, dispatched))
    return result, total_potential
