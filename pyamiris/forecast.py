"""
Python port of the AMIRIS v5.1.1 SensitivityForecaster (as used by GenericFlexibilityTrader).

Java source (amiris-src, tag v5.1.1, src/main/java/):
    agents/forecast/MarketForecaster.java                 forecast market clearing for the next N hours
    agents/forecast/sensitivity/SensitivityForecaster.java  sends merit-order sensitivities + multipliers
    agents/forecast/sensitivity/FlexibilityAssessor.java  dispatch multiplier from past net awards
    agents/forecast/sensitivity/CostSensitive.java        merit-order sensitivity curves
    communications/portable/Sensitivity.java              value / price lookups on those curves
    util/TimedDataMap.java

Times are integer hours since the scenario start ("hour index").
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from market_clearing import MarketClearing, MarketClearingResult, java_double_key, java_hashmap_order


# ------------------------------------------------------------------ CostSensitive.java
@dataclass
class SensitivityCurves:
    """Cumulative power / monetary value steps for added demand and added supply."""
    demand_powers: np.ndarray
    demand_values: np.ndarray
    supply_powers: np.ndarray
    supply_values: np.ndarray

    @classmethod
    def cost_sensitive(cls, result: MarketClearingResult) -> "SensitivityCurves":
        load_items, supply_items = [], []  # (power, price)
        for book, is_supply in ((result.supply_book, True), (result.demand_book, False)):
            for item in book.items:
                if item.block_power <= 0:
                    continue
                not_awarded, awarded = item.not_awarded_power, item.awarded_power
                if is_supply:
                    if not_awarded > 0:
                        load_items.append((not_awarded, item.offer_price))
                    if awarded > 0:
                        supply_items.append((awarded, item.offer_price))
                else:
                    if not_awarded > 0:
                        supply_items.append((not_awarded, item.offer_price))
                    if awarded > 0:
                        load_items.append((awarded, item.offer_price))
        load_items.sort(key=lambda x: java_double_key(x[1]))                  # BY_PRICE (Double.compare, stable)
        supply_items.sort(key=lambda x: java_double_key(x[1]), reverse=True)  # BY_PRICE.reversed() (stable)
        return cls(*cls._cumulate(load_items), *cls._cumulate(supply_items))

    @staticmethod
    def _cumulate(items):
        powers, values = [0.0], [0.0]
        cum_power, offset = 0.0, 0.0
        for power, price in items:
            lower = cum_power
            cum_power += power
            upper_value = offset + power * price
            powers.append(lower + power)  # getCumulatedUpperPower = lower + power
            values.append(upper_value)
            offset = upper_value
        return np.array(powers), np.array(values)


# ------------------------------------------------------------------ Sensitivity.java
CUMULATIVE, DIRECT = "CUMULATIVE", "DIRECT"
EPS = 1e-10


def _lookup(powers, values, x, interpolation):
    """First index >= 1 with powers[index] >= x; NaN beyond the curve (vectorised)."""
    idx = np.searchsorted(powers, x, side="left")
    idx = np.maximum(idx, 1)
    ok = idx < len(powers)
    i = np.where(ok, idx, 1)
    x1, y1, x2, y2 = powers[i - 1], values[i - 1], powers[i], values[i]
    with np.errstate(divide="ignore", invalid="ignore"):
        if interpolation == CUMULATIVE:
            out = y1 + (y2 - y1) / (x2 - x1) * (x - x1)
        else:
            out = (y2 - y1) / (x2 - x1) * x
    return np.where(ok, out, np.nan)


def sensitivity_value(curves: SensitivityCurves, multiplier: float, energy: np.ndarray,
                      interpolation: str) -> np.ndarray:
    """Sensitivity.getValue for an array of external energy deltas."""
    energy = np.asarray(energy, dtype=float)
    modified = multiplier * energy
    out = np.zeros_like(modified)
    pos, neg = modified > 0, modified < 0
    if pos.any():
        out[pos] = _lookup(curves.demand_powers, curves.demand_values, modified[pos], interpolation) / abs(multiplier)
    if neg.any():
        out[neg] = _lookup(curves.supply_powers, curves.supply_values, -modified[neg], interpolation) / abs(multiplier)
    return out


def sensitivity_price(curves: SensitivityCurves, multiplier: float, energy: float) -> float:
    """Sensitivity.getPriceInEURperMWH."""
    modified = multiplier * energy
    if modified > 0:
        p, v, x = curves.demand_powers, curves.demand_values, modified
    else:
        p, v = curves.supply_powers, curves.supply_values
        x = -modified if modified < 0 else EPS
    for index in range(1, len(p)):
        if p[index] >= x:
            return (v[index] - v[index - 1]) / (p[index] - p[index - 1])
    return math.nan


# ------------------------------------------------------------ FlexibilityAssessor.java
class FlexibilityAssessor:
    NUMERICAL_TOLERANCE = 1e-12

    def __init__(self, cut_off_factor=1000.0, initial_estimate_weight=24, decay_interval=-1):
        self.cut_off = cut_off_factor
        self.initial_weight = max(1, initial_estimate_weight)
        self.decay = 1.0 if decay_interval < 0 else (0.0 if decay_interval == 0 else math.exp(-1.0 / decay_interval))
        self.max_energy: dict[int, float] = {}
        self.sum: dict[int, float] = {}
        self.weight: dict[int, float] = {}

    def _fold(self, client, factor):
        if not math.isnan(factor):
            self.sum[client] = self.sum.get(client, 0.0) * self.decay + factor
            self.weight[client] = self.weight.get(client, 0.0) * self.decay + 1.0

    def _process(self, awards: dict[int, float]):
        """processInput for one time: factor = sum of all awards / own award (Java HashMap order)."""
        order = java_hashmap_order(list(awards))
        total = 0.0
        for k in order:
            total += awards[k]
        for k in order:
            installed = self.max_energy.get(k, 0.0)
            a = awards[k]
            factor = math.nan if (installed < self.NUMERICAL_TOLERANCE or abs(a) * self.cut_off < installed) else total / a
            self._fold(k, factor)

    def register(self, clients: dict[int, float]):
        """registerClients: initial estimates (one award map per pseudo-time), then folded."""
        self.max_energy.update(clients)
        for _ in range(self.initial_weight):
            self._process(dict(clients))

    def save_awards(self, awards: dict[int, float]):
        self._process(awards)

    def multiplier(self, client) -> float:
        w = self.weight.get(client, 0.0)
        if w < 1.0:
            return 1.0
        return self.sum[client] / w


# --------------------------------------------------- MarketForecaster + SensitivityForecaster
class SensitivityForecaster:
    def __init__(self, forecast_period_hours: int, clearing: MarketClearing, assessor: FlexibilityAssessor,
                 build_books):
        self.period = forecast_period_hours
        self.clearing = clearing
        self.assessor = assessor
        self.build_books = build_books          # hour -> (SupplyOrderBook, DemandOrderBook) of forecast bids
        self.results: dict[int, MarketClearingResult] = {}
        self.curves: dict[int, SensitivityCurves] = {}

    def request_forecasts(self, hour: int):
        """sendForecastRequests + digestForecastBids: clear forecast markets for missing hours."""
        for t in range(hour, hour + self.period):
            if t not in self.results:
                supply, demand = self.build_books(t)
                self.results[t] = self.clearing.clear(supply, demand)
        for t in [t for t in self.results if t < hour]:  # removeOutdatedForecasts
            del self.results[t]

    def sensitivity(self, hour: int) -> SensitivityCurves:
        if hour not in self.curves:
            self.curves[hour] = SensitivityCurves.cost_sensitive(self.results[hour])
        return self.curves[hour]

    def clear_before(self, hour: int):
        for t in [t for t in self.curves if t < hour]:
            del self.curves[t]

    def forecast_at(self, hour: int) -> tuple[float, float]:
        """saveNextForecast: price and traded energy forecast for the next clearing hour."""
        r = self.results[hour]
        return r.price_eur_per_mwh, r.traded_energy_mwh
