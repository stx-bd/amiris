"""
Python port of AMIRIS v5.1.1 bid formation (the agents used by the Germany backtests).

Java source (amiris-src, tag v5.1.1, src/main/java/):
    util/Util.java                                     linear_interpolation
    agents/conventionals/PredefinedPlantBuilder.java   blocks + efficiency spread
    agents/conventionals/PowerPlant(Prototype).java    marginal cost, availability, must-run
    agents/plantOperator/ConventionalPlantOperator.java  marginals per portfolio (+ must-run marginal)
    agents/trader/ConventionalTrader.java              markups -> supply bids
    agents/plantOperator/RenewablePlantOperator.java,
      renewable/VariableRenewableOperator.java, renewable/Biogas.java   renewable potentials
    agents/trader/renewable/SystemOperatorTrader.java  FIT: bid at -500
    agents/trader/renewable/RenewableTrader.java,
      bidding/VariablePremium.java, bidding/PremiumBased.java          MPVAR: bid = cost - premium
    agents/policy/Mpvar.java, PolicyItem.java, MarketData.java, SupportPolicy.java   premium from market value
    agents/markets/FuelsMarket.java, CarbonMarket.java fuel (linear) and CO2 (step) prices
    agents/trader/DemandTrader.java                    demand bids at value of lost load

    agents/conventionals/IndividualPlantBuilder.java, Portfolio.java, util/SortedLinkedList.java   individual plants
    agents/plantOperator/renewable/Biogas.java (CONTINUOUS, DAY_NIGHT, FROM_FILE), VariableRenewableOperatorPpa.java
    agents/trader/renewable/bidding/*.java, agents/policy/*.java   MPFIX, CFD, CP, FINANCIAL_CFD (see support.py)

Not ported: FAME messaging/scheduling (replaced by a plain hourly loop in replay.py),
renewable forecast errors (unused in the backtests), storage dispatch planning.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from market_clearing import MINIMAL_PRICE_IN_EUR_PER_MWH, Bid
from support import YIELD_WEIGHTED_CARRIERS, PremiumBased, calc_bidding_price

MUST_RUN_COST = -math.inf  # ConventionalPlantOperator.MUST_RUN_COST


# ------------------------------------------------------------------ FAME time series
class TimeSeries:
    """FAME TimeSeries: a constant, or a CSV of `YYYY-MM-DD_HH:MM:SS;value` rows.
    value_linear = getValueLinear (linear between points, flat beyond the ends);
    value_earlier_equal = getValueEarlierEqual (step function)."""

    def __init__(self, spec, base_dir: Path):
        if isinstance(spec, (int, float)):
            self.t = np.array([0.0])
            self.v = np.array([float(spec)])
        else:
            df = pd.read_csv(base_dir / spec, sep=";", header=None, names=["t", "v"])
            t = pd.to_datetime(df["t"], format="%Y-%m-%d_%H:%M:%S")
            self.t = (t - pd.Timestamp("1970-01-01")).dt.total_seconds().to_numpy()
            self.v = df["v"].to_numpy(float)

    def value_linear(self, ts: float) -> float:
        return float(np.interp(ts, self.t, self.v))

    def value_earlier_equal(self, ts: float) -> float:
        i = np.searchsorted(self.t, ts, side="right") - 1
        return float(self.v[max(i, 0)])


def epoch(dt: datetime) -> float:
    return (dt - datetime(1970, 1, 1)).total_seconds()


# --------------------------------------------------------------------------- Util.java
def linear_interpolation(min_value: float, max_value: float, steps: int) -> list[float]:
    """Util.linearInterpolation: `steps` evenly spaced values from min to max (1 step -> mean)."""
    if min_value > max_value:
        raise ValueError("min > max")
    if steps < 0:
        raise ValueError("steps must be >= 0")
    if steps == 1:
        return [(min_value + max_value) / 2.0]
    values, current = [], min_value
    width = (max_value - min_value) / (steps - 1) if steps > 1 else 0.0
    for _ in range(steps):
        values.append(current)
        current += width  # Java accumulates the same way (float rounding identical)
    return values


# ------------------------------------------------------- conventional plants and bids
@dataclass
class Prototype:
    fuel_type: str
    co2_t_per_mwh_th: float
    outage: TimeSeries
    opex_var: TimeSeries
    must_run: TimeSeries | None

    @classmethod
    def from_attrs(cls, pr: dict, ts) -> Prototype:
        """The `Prototype` block of a plant builder; `ts` builds a TimeSeries. MustRunFactor is optional."""
        return cls(pr["FuelType"], pr["SpecificCo2EmissionsInTperMWH"], ts(pr["OutageFactor"]),
                   ts(pr["OpexVarInEURperMWH"]), ts(pr["MustRunFactor"]) if "MustRunFactor" in pr else None)


@dataclass
class _Block:
    mw: float
    efficiency: float


@dataclass
class ConventionalPortfolio:
    """PredefinedPlantBuilder + ConventionalPlantOperator for one technology group.
    Blocks are stored sorted by efficiency ascending (Portfolio's SortedLinkedList)."""
    builder_id: int
    operator_id: int
    proto: Prototype
    block_mw: np.ndarray
    efficiency: np.ndarray

    @classmethod
    def build(cls, builder_id, operator_id, proto, installed_mw, eff_min, eff_max, block_size):
        n = math.ceil(installed_mw / block_size)
        eff = linear_interpolation(eff_min, eff_max, n)
        blocks, remaining = [], installed_mw
        for _ in eff:
            p = min(remaining, block_size)
            blocks.append(p)
            remaining -= p
        # Portfolio.addPlant -> SortedLinkedList.add: for equal efficiencies Java puts later plants first
        plants = []
        for p, e in zip(blocks, eff):
            sorted_linked_list_add(plants, _Block(p, e))
        return cls(builder_id, operator_id, proto, np.array([b.mw for b in plants]),
                   np.array([b.efficiency for b in plants]))

    @classmethod
    def from_builder(cls, builder: dict, operator_id: int, ts, t0: float) -> ConventionalPortfolio:
        """PredefinedPlantBuilder agent -> portfolio. Capacity and efficiency range are read once, at the
        simulation start t0 (epoch seconds), and stay fixed for the run."""
        at = builder["Attributes"]
        return cls.build(builder["Id"], operator_id, Prototype.from_attrs(at["Prototype"], ts),
                         ts(at["InstalledPowerInMW"]).value_linear(t0),
                         ts(at["Efficiency"]["Minimal"]).value_linear(t0),
                         ts(at["Efficiency"]["Maximal"]).value_linear(t0), at["BlockSizeInMW"])

    def marginal_costs(self, ts, fuel_price, co2_price) -> np.ndarray:
        # PowerPlant.calcMarginalCost
        thermal = fuel_price + co2_price * self.proto.co2_t_per_mwh_th
        return thermal / self.efficiency + self.proto.opex_var.value_linear(ts)

    def availability(self, ts) -> float:
        return 1.0 - self.proto.outage.value_linear(ts)

    def must_run_factor(self, ts) -> float:
        return self.proto.must_run.value_linear(ts) if self.proto.must_run else 0.0

    def marginals(self, ts, fuel_price, co2_price) -> list[tuple[float, float]]:
        """ConventionalPlantOperator.calcSupplyMarginals -> [(MW, EUR/MWh)], must-run last."""
        avail = self.availability(ts)
        available = self.block_mw * avail
        must_run = self.block_mw * min(self.must_run_factor(ts), avail)
        flexible = np.maximum(0.0, available - must_run)
        mc = self.marginal_costs(ts, fuel_price, co2_price)
        out = [(float(p), float(c)) for p, c in zip(flexible, mc) if p > 0]
        total_must_run = 0.0
        for p in must_run:  # sequential like Java (numpy .sum() is pairwise -> different last bits)
            total_must_run += float(p)
        out.append((total_must_run, MUST_RUN_COST))
        return out


@dataclass
class IndividualPlant:
    """One plant of an IndividualPlantBuilder (PowerPlant.java with per-plant overrides)."""
    efficiency: float
    capacity_mw: float
    outage: TimeSeries
    opex_var: TimeSeries
    must_run: TimeSeries | None
    construction_s: float = -math.inf   # ActivationTime (epoch seconds); default Long.MIN_VALUE
    tear_down_s: float = math.inf       # DeactivationTime
    plant_id: str = ""

    def is_active(self, ts: float) -> bool:       # PowerPlant.isActive
        return self.construction_s <= ts < self.tear_down_s

    def is_active_any_time_between(self, start: float, end: float) -> bool:
        return not (self.tear_down_s <= start or self.construction_s >= end)


def sorted_linked_list_add(plants: list, plant: IndividualPlant) -> None:
    """util/SortedLinkedList.add (ordering by efficiency): a new plant goes in front of the first
    plant with equal-or-higher efficiency, but behind an equal last element (see the Java checks)."""
    if not plants:
        plants.append(plant)
    elif plants[0].efficiency >= plant.efficiency:
        plants.insert(0, plant)
    elif plants[-1].efficiency <= plant.efficiency:
        plants.append(plant)
    else:
        i = 0
        while plants[i].efficiency < plant.efficiency:
            i += 1
        plants.insert(i, plant)


YEAR_S = 365 * 86400  # FAME year, delivery interval of the PowerPlantPortfolio contract in the scenarios


@dataclass
class IndividualPortfolio:
    """IndividualPlantBuilder + ConventionalPlantOperator: portfolio built from a list of plants.
    Same interface as ConventionalPortfolio (marginals, proto.fuel_type). The builder hands over
    plants that are active any time in [target, target + 2 intervals); plants whose tear-down time
    has passed leave the portfolio (PlantBuildingManager.updateAndSendPortfolio). Only the
    ordering of equally efficient plants and zero-power entries depend on the update times."""
    builder_id: int
    operator_id: int
    proto: Prototype
    pending: list
    start_s: float = 0.0                   # simulation start (epoch seconds); first portfolio update
    delivery_interval_s: float = YEAR_S
    plants: list = field(default_factory=list)
    updates_done: int = 0

    def __post_init__(self):
        self.update(self.start_s)

    def update(self, target_s: float) -> None:
        """IndividualPlantBuilder.updatePortfolio at the given target time."""
        self.plants[:] = [p for p in self.plants if not target_s >= p.tear_down_s]   # tearDownPlants
        end = target_s + 2 * self.delivery_interval_s
        remaining = []
        for plant in self.pending:
            if plant.is_active_any_time_between(target_s, end):
                sorted_linked_list_add(self.plants, plant)
            else:
                remaining.append(plant)
        self.pending[:] = remaining
        self.updates_done += 1

    def refresh(self, ts: float) -> None:
        """Run the yearly portfolio updates that are due before the bids for time `ts`."""
        while ts >= self.start_s + self.updates_done * self.delivery_interval_s:
            self.update(self.start_s + self.updates_done * self.delivery_interval_s)

    def marginals(self, ts, fuel_price, co2_price) -> list[tuple[float, float]]:
        """ConventionalPlantOperator.calcSupplyMarginals -> [(MW, EUR/MWh)], must-run last."""
        self.refresh(ts)
        out, total_must_run = [], 0.0
        thermal = fuel_price + co2_price * self.proto.co2_t_per_mwh_th
        for plant in self.plants:
            active = plant.is_active(ts)
            availability = 1.0 - plant.outage.value_linear(ts)
            installed = plant.capacity_mw if active else 0.0
            available = plant.capacity_mw * availability if active else 0.0
            must_run_factor = plant.must_run.value_linear(ts) if plant.must_run else 0.0
            must_run = installed * min(must_run_factor, availability)        # getMustRunPowerInMW
            flexible = max(0.0, available - must_run)
            mc = thermal / plant.efficiency + plant.opex_var.value_linear(ts)   # calcMarginalCost
            if flexible > 0:
                out.append((flexible, mc))
            total_must_run += must_run
        out.append((total_must_run, MUST_RUN_COST))
        return out


@dataclass
class ConventionalTrader:
    agent_id: int
    min_markup: float = 0.0
    max_markup: float = 0.0

    def bids(self, marginals: list[tuple[float, float]]) -> list[Bid]:
        """ConventionalTrader.prepareBids: sort by cost, spread markups min->max across the
        flexible blocks (cheapest gets min), must-run offered at the -500 price floor."""
        ordered = sorted(marginals, key=lambda m: m[1])  # stable, like Java List.sort
        markups = linear_interpolation(self.min_markup, self.max_markup, len(ordered) - 1)
        bids, k = [], 0
        for mw, cost in ordered:
            if cost == MUST_RUN_COST:
                bids.append(Bid(mw, MINIMAL_PRICE_IN_EUR_PER_MWH, 0.0))
            else:
                bids.append(Bid(mw, cost + markups[k], cost))
                k += 1
        return bids


# --------------------------------------------------------------------- renewables
HOURS_PER_NORM_YEAR = 8760  # fame.time.Constants


def hour_of_day(ts: float) -> int:
    """TimeOfDay.calcHourOfDay(step): (step mod 86400) / 3600. The FAME epoch (2000-01-01) starts at
    midnight, so this equals the clock hour of the Unix timestamp."""
    return int(ts % 86400) // 3600


@dataclass
class RenewableOperator:
    """VariableRenewableOperator (YieldProfile), VariableRenewableOperatorPpa, or Biogas
    (FROM_FILE: DispatchTimeSeries; CONTINUOUS / DAY_NIGHT: FullLoadHoursPerYear)."""
    agent_id: int
    policy_set: str
    energy_carrier: str
    support_instrument: str
    installed_mw: TimeSeries
    opex_var: TimeSeries
    profile: TimeSeries | None = None
    biogas_mode: str | None = None          # CONTINUOUS | DAY_NIGHT | FROM_FILE (None: not biogas)
    full_load_hours: float | None = None
    ppa_price: TimeSeries | None = None     # VariableRenewableOperatorPpa: PpaPriceInEURperMWH
    potential_logging_offset_s: float | None = None  # PotentialLogging contract (PPA operators)

    @property
    def load_factor(self) -> float:         # Biogas: FullLoadHoursPerYear / HOURS_PER_NORM_YEAR
        return self.full_load_hours / HOURS_PER_NORM_YEAR

    def available_power(self, ts) -> float:
        """VariableRenewableOperator: installed * yield; Biogas.calcAvailablePowerAtTime."""
        installed = self.installed_mw.value_linear(ts)
        if self.biogas_mode is None or self.biogas_mode == "FROM_FILE":
            return installed * self.profile.value_linear(ts)
        if self.biogas_mode == "CONTINUOUS":
            return installed * self.load_factor
        if self.biogas_mode == "DAY_NIGHT":  # Biogas.calcLoadFactorDayNight: night (<7h, >18h) half, day 1.5x
            hour = hour_of_day(ts)
            factor = 0.5 * self.load_factor if (hour < 7 or hour > 18) else 1.5 * self.load_factor
            return installed * factor
        raise NotImplementedError(f"Biogas OperationMode {self.biogas_mode}")

    def marginal(self, ts) -> tuple[float, float]:
        return self.available_power(ts), self.opex_var.value_earlier_equal(ts)

    def logged_potential(self, ts) -> float:
        """VariableRenewableOperatorPpa.logProductionPotential: extra OfferedEnergyInMWH stored in the
        output (the output sums it with the marginal's potential). Evaluated at the contract's
        delivery offset after the hour (e.g. 7 s), where linear interpolation applies."""
        if self.potential_logging_offset_s is None:
            return 0.0
        t = ts + self.potential_logging_offset_s
        return self.installed_mw.value_linear(t) * self.profile.value_linear(t)


class SystemOperatorTrader:
    """FIT plants: always offered at the price floor (SystemOperatorTrader.java)."""

    def __init__(self, agent_id):
        self.agent_id = agent_id

    def bid(self, op: RenewableOperator, mw: float, cost: float, ts: float) -> Bid:
        return Bid(mw, MINIMAL_PRICE_IN_EUR_PER_MWH, cost)

    def payout(self, support: float, market_revenue: float) -> float:
        """SystemOperatorTrader.applyPayoutStrategy: operators get the support only."""
        return support


class RenewableTrader:
    """Direct marketer (RenewableTrader.java) with a bidding strategy per support instrument:
    MPVAR, MPFIX, CFD (premium based) and CP / FINANCIAL_CFD (bid at marginal cost).
    `policies`: policy set -> policy item (support.py) of the instrument the set's clients use.
    forecast_method PREVIOUS_MONTH uses the premium of the last accounting period (`last_premium`,
    updated by the replay loop; empty before the first payout), FROM_FILE the market value
    forecasts `forecasts` (energy carrier -> TimeSeries)."""

    def __init__(self, agent_id, policies: dict, share_of_revenues: float = 0.0,
                 forecast_method: str = "PREVIOUS_MONTH", forecasts: dict | None = None):
        self.agent_id = agent_id
        self.policies = policies
        self.share_of_revenues = share_of_revenues
        self.premium_based = PremiumBased(forecast_method, forecasts)
        self.last_premium: dict[str, float] = {}  # policy set -> EUR/MWh (empty before 1st payout)
        self.previous_negative_hours = 0  # realised consecutive negative-price hours, set by the replay loop

    def bid(self, op: RenewableOperator, mw: float, cost: float, ts: float) -> Bid:
        item = self.policies[op.policy_set]
        if op.support_instrument not in ("MPVAR", "MPFIX", "CFD", "CP", "FINANCIAL_CFD"):
            raise NotImplementedError(f"support instrument {op.support_instrument} not ported")
        price = calc_bidding_price(op.support_instrument, item, self.premium_based, cost, op.energy_carrier,
                                   self.last_premium.get(op.policy_set), ts, self.previous_negative_hours)
        return Bid(mw, price, cost)

    def payout(self, support: float, market_revenue: float) -> float:
        """RenewableTrader.applyPayoutStrategy: support plus market revenues minus the trader's share."""
        return support + market_revenue * (1 - self.share_of_revenues)


class MarketValueTracker:
    """MarketData + SupportPolicy: per-carrier market value over an accounting period."""

    def __init__(self):
        self.prices: list[float] = []
        self.yields: dict[str, list[float]] = {}

    def add_hour(self, price: float, yields_by_carrier: dict[str, float]):
        self.prices.append(price)
        for c, y in yields_by_carrier.items():
            self.yields.setdefault(c, []).append(y)

    def market_value(self, carrier: str) -> float:
        numerator = denominator = 0.0  # sequential sums as in MarketData.calcMarketValue
        if carrier in YIELD_WEIGHTED_CARRIERS:
            for y, p in zip(self.yields[carrier], self.prices):
                denominator += y
                numerator += y * p
        else:
            for p in self.prices:
                denominator += 1
                numerator += p
        return numerator / denominator

    def reset(self):
        self.prices.clear()
        self.yields.clear()


# ------------------------------------------------------------------------ demand
@dataclass
class DemandTrader:
    agent_id: int
    loads: list[tuple[TimeSeries, TimeSeries]] = field(default_factory=list)  # (demand MWh, VoLL)

    def bids(self, ts) -> list[Bid]:
        return [Bid(d.value_linear(ts), v.value_linear(ts)) for d, v in self.loads]
