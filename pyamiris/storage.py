"""
Python port of the AMIRIS v5.1.1 GenericFlexibilityTrader (storage) with the variants the
Germany backtests use: STATE_OF_CHARGE states, MIN_SYSTEM_COST / MAX_PROFIT assessment,
ENSURE_DISPATCH / STORAGE_CONTENT_VALUE bidding, no water values, no shift-time limits.

Java source (amiris-src, tag v5.1.1, src/main/java/agents/):
    trader/GenericFlexibilityTrader.java
    flexibility/GenericDevice.java, GenericDeviceCache.java, BidSchedule.java
    flexibility/dynamicProgramming/Optimiser.java
    flexibility/dynamicProgramming/states/EnergyStateManager.java, StateDiscretiser.java,
        TransitionEvaluator.java, StateEvaluations.java
    flexibility/dynamicProgramming/assessment/MinSystemCost.java, MaxProfit.java,
        SensitivityBasedAssessment.java
    flexibility/dynamicProgramming/bidding/EnsureDispatch.java, StorageContentValue.java

The backward DP is vectorised over states with numpy; each element is computed with the same
floating-point operations as the Java loops, and ties resolve to the lowest final state as in Java.
"""

from __future__ import annotations

import math

import numpy as np

from bidding import TimeSeries
from forecast import CUMULATIVE, DIRECT, SensitivityCurves, sensitivity_price, sensitivity_value
from market_clearing import JAVA_DOUBLE_MAX, MINIMAL_PRICE_IN_EUR_PER_MWH, SCARCITY_PRICE_IN_EUR_PER_MWH

STATE_INFEASIBLE = -(2**31)
STATE_OVERFLOW = STATE_INFEASIBLE + 1
STATE_UNDERFLOW = STATE_INFEASIBLE + 2
DISCRETISER_GUARD = 1e-5      # StateDiscretiser.PRECISION_GUARD
EVALUATION_GUARD = 1e-6       # StateEvaluations.PRECISION_GUARD
DEVICE_TOLERANCE = 1e-3       # GenericDevice.TOLERANCE
SCHEDULE_TOLERANCE = 1e-3     # BidSchedule.MAX_ABSOLUTE_ENERGY_DEVIATION_IN_MWH
BID_TOLERANCE_HOURS = 1.0     # OPERATION_PERIOD = 1 hour -> durations in hours are 1.0


def java_round(x):
    """Math.round: floor(x + 0.5) (works on numpy arrays too)."""
    return np.floor(np.asarray(x) + 0.5).astype(np.int64)


# ------------------------------------------------------------------------ GenericDevice
class GenericDevice:
    DEFAULTS = {"ChargingEfficiency": 1.0, "DischargingEfficiency": 1.0, "EnergyContentLowerLimitInMWH": 0.0,
                "SelfDischargeRatePerHour": 0.0, "NetInflowPowerInMW": 0.0, "InitialEnergyContentInMWH": 0.0,
                "VariableCostInEURperMWH": 0.0, "MaximumShiftTimeInHours": -1, "OnOverflow": "ERROR",
                "OnUnderflow": "ERROR"}

    def __init__(self, attrs: dict, base_dir, ts_of_hour):
        a = {**self.DEFAULTS, **attrs}
        s = lambda k: TimeSeries(a[k], base_dir)
        self.ts = ts_of_hour
        self.charge_power = s("GrossChargingPowerInMW")
        self.discharge_power = s("NetDischargingPowerInMW")
        self.eff_c = s("ChargingEfficiency")
        self.eff_d = s("DischargingEfficiency")
        self.upper = s("EnergyContentUpperLimitInMWH")
        self.lower = s("EnergyContentLowerLimitInMWH")
        self.self_discharge = s("SelfDischargeRatePerHour")
        self.inflow = s("NetInflowPowerInMW")
        self.var_cost = s("VariableCostInEURperMWH")
        self.energy = float(a["InitialEnergyContentInMWH"])
        if float(a["MaximumShiftTimeInHours"]) > 0:
            raise NotImplementedError("MaximumShiftTimeInHours > 0 (shift-time states) not ported")
        self.can_cut_overflow = a["OnOverflow"] == "CUT"
        self.can_cut_underflow = a["OnUnderflow"] == "CUT"

    def at(self, series: TimeSeries, hour: int) -> float:
        return series.value_linear(self.ts(hour))

    def transition(self, hour: int, external_delta: float) -> None:
        """GenericDevice.transition for one 1-hour period."""
        power = external_delta / BID_TOLERANCE_HOURS
        ch, dis = self.at(self.charge_power, hour), self.at(self.discharge_power, hour)
        if power > ch + DEVICE_TOLERANCE:
            power = ch
        elif power < -dis - DEVICE_TOLERANCE:
            power = -dis
        internal = power * self.at(self.eff_c, hour) if power > 0 else power / self.at(self.eff_d, hour)
        net_charging = (internal + self.at(self.inflow, hour)) * BID_TOLERANCE_HOURS
        rate = 1.0 - math.pow(1 - self.at(self.self_discharge, hour), BID_TOLERANCE_HOURS)
        if self.energy < -DEVICE_TOLERANCE and rate > 0:
            rate = 0.0
        loss = self.energy * rate
        final = self.energy + net_charging - loss
        up, lo = self.at(self.upper, hour), self.at(self.lower, hour)
        if final > up + DEVICE_TOLERANCE:
            final = up
        elif final < lo - DEVICE_TOLERANCE:
            final = lo
        self.energy = final


class DeviceCache:
    """GenericDeviceCache.prepareFor(time) for a 1-hour period."""

    def __init__(self, device: GenericDevice, hour: int):
        d = device
        self.eff_c, self.eff_d = d.at(d.eff_c, hour), d.at(d.eff_d, hour)
        self.upper, self.lower = d.at(d.upper, hour), d.at(d.lower, hour)
        self.eff_self_discharge = 1.0 - math.pow(1 - d.at(d.self_discharge, hour), 1.0)
        inflow = d.at(d.inflow, hour)
        ext_ch, ext_dis = d.at(d.charge_power, hour), d.at(d.discharge_power, hour)
        self.max_net_charging = (inflow + ext_ch * self.eff_c) * 1.0
        self.max_net_discharging = (inflow - ext_dis / self.eff_d) * 1.0
        self.net_inflow = inflow * 1.0
        self.var_cost = d.at(d.var_cost, hour)
        self.max_ext_charging = ext_ch * 1.0
        self.max_ext_discharging = ext_dis * 1.0
        self.can_hold = True
        if self.net_inflow < -1e-9:
            self.can_hold = d.can_cut_underflow
        elif self.net_inflow > 1e-9:
            self.can_hold = d.can_cut_overflow

    def simulate_transition(self, initial, target):
        """Vectorised simulateTransition (initial/target scalars or arrays)."""
        initial = np.asarray(initial, dtype=float)
        target = np.asarray(target, dtype=float)
        self_dis = initial * self.eff_self_discharge
        internal = target - initial - self.net_inflow + self_dis
        external = np.where(internal > 0, internal / self.eff_c, internal * self.eff_d)
        return np.minimum(self.max_ext_charging, np.maximum(-self.max_ext_discharging, external))


# --------------------------------------------------------------------------- assessment
class Assessment:
    """MinSystemCost (CUMULATIVE, minimise) or MaxProfit (DIRECT, maximise)."""

    def __init__(self, kind: str):
        if kind not in ("MIN_SYSTEM_COST", "MAX_PROFIT"):
            raise NotImplementedError(f"Assessment {kind} not ported")
        self.kind = kind
        self.maximise = kind == "MAX_PROFIT"
        self.interpolation = DIRECT if self.maximise else CUMULATIVE

    def assess(self, curves: SensitivityCurves, multiplier: float, external_delta: np.ndarray,
               var_cost: float) -> np.ndarray:
        value = sensitivity_value(curves, multiplier, external_delta, self.interpolation)
        if self.maximise:
            return -np.sign(external_delta) * value - np.abs(external_delta) * var_cost
        return np.sign(external_delta) * value + np.abs(external_delta) * var_cost


# -------------------------------------------------------------------------- BidSchedule
class BidSchedule:
    def __init__(self, first_hour, requested, prices, initial_energies, expected_prices):
        self.first = first_hour
        self.requested, self.prices = requested, prices
        self.initial_energies, self.expected_prices = initial_energies, expected_prices

    def is_applicable(self, hour, energy) -> bool:
        k = hour - self.first
        return 0 <= k < len(self.requested) and abs(self.initial_energies[k] - energy) < SCHEDULE_TOLERANCE

    def element(self, hour):
        return hour - self.first


# ---------------------------------------------------------------- GenericFlexibilityTrader
class GenericFlexibilityTrader:
    def __init__(self, agent_id: int, attrs: dict, base_dir, ts_of_hour):
        self.agent_id = agent_id
        self.device = GenericDevice(attrs["Device"], base_dir, ts_of_hour)
        self.assessment = Assessment(attrs["Assessment"]["Type"])
        states = attrs["StateDiscretisation"]
        if states["Type"] != "STATE_OF_CHARGE":
            raise NotImplementedError("StateDiscretisation " + states["Type"])
        if states.get("WaterValues"):
            raise NotImplementedError("WaterValues not ported")
        self.planning_steps = int(float(states["PlanningHorizonInHours"]))
        self.res = float(states["EnergyResolutionInMWH"])
        self.bid_type = attrs["Bidding"]["Type"]
        if self.bid_type not in ("ENSURE_DISPATCH", "STORAGE_CONTENT_VALUE"):
            raise NotImplementedError("Bidding " + self.bid_type)
        self.schedule_steps = int(float(attrs["Bidding"]["SchedulingHorizonInHours"]))
        self.curves: dict[int, SensitivityCurves] = {}
        self.multiplier = 1.0
        self.schedule: BidSchedule | None = None
        self.replans = 0

    # --- registration / forecasts -------------------------------------------------------
    def registration_energy(self, hour) -> float:
        d = self.device
        return (d.at(d.charge_power, hour) + d.at(d.discharge_power, hour)) / 2.0 * 3600 / 3600

    def missing_forecast_hours(self, hour) -> list[int]:
        return [t for t in range(hour, hour + self.planning_steps) if t not in self.curves]

    def store_forecasts(self, curves_by_hour: dict[int, SensitivityCurves], multiplier: float):
        if curves_by_hour:
            self.curves.update(curves_by_hour)
            self.multiplier = multiplier  # updateMultiplier on all stored sensitivities

    # --- bidding ----------------------------------------------------------------------------
    def prepare_bids(self, hour) -> tuple[float, float, float]:
        """Returns (charge MWh, discharge MWh, bid price)."""
        if self.schedule is None or not self.schedule.is_applicable(hour, self.device.energy):
            for t in [t for t in self.curves if t < hour]:  # assessmentFunction.clearBefore(now)
                del self.curves[t]
            self.schedule = self._create_schedule(hour)
            self.replans += 1
        k = self.schedule.element(hour)
        req = self.schedule.requested[k]
        return (req if req > 0 else 0.0, -req if req < 0 else 0.0, self.schedule.prices[k])

    def expected_price(self, hour) -> float:
        return self.schedule.expected_prices[self.schedule.element(hour)]

    def digest_award(self, hour, charge, discharge):
        self.device.transition(hour, charge - discharge)

    # --- StateDiscretiser helpers ------------------------------------------------------------
    def _ceil_index(self, energy, lowest_level):
        disc = np.ceil(np.asarray(energy) / self.res - DISCRETISER_GUARD) * self.res
        return java_round((disc - lowest_level) / self.res)

    def _floor_index(self, energy, lowest_level):
        disc = np.floor(np.asarray(energy) / self.res + DISCRETISER_GUARD) * self.res
        return java_round((disc - lowest_level) / self.res)

    # --- Optimiser.createSchedule -----------------------------------------------------------
    def _create_schedule(self, h0: int) -> BidSchedule:
        d, res, N = self.device, self.res, self.planning_steps
        maximise = self.assessment.maximise
        worst = -JAVA_DOUBLE_MAX if maximise else JAVA_DOUBLE_MAX

        # EnergyStateManager.initialise
        lows = [d.at(d.lower, t) for t in range(h0 - 1, h0 + N)]
        ups = [d.at(d.upper, t) for t in range(h0 - 1, h0 + N)]
        min_lower, max_upper = min(lows), max(ups)
        if min_lower > max_upper:
            raise RuntimeError("inverted energy limits")
        offset = -int(self._ceil_index(min_lower, 0.0))
        highest = int(self._floor_index(max_upper, 0.0))
        lowest_level = -offset * res
        n_states = highest + offset + 1
        best_value = np.zeros((N, n_states))
        best_next = np.full((N, n_states), STATE_INFEASIBLE, dtype=np.int64)
        water = np.zeros(n_states)
        state_energy = (np.arange(n_states) - offset) * res  # getEnergyOfStateInMWH

        for step in range(N - 1, -1, -1):
            t = h0 + step
            cache = DeviceCache(d, t)
            curves = self.curves[t]
            var_cost = d.at(d.var_cost, t)
            # TransitionEvaluator.cacheTransitionValuesNoSelfDischarge
            if cache.eff_self_discharge > 0:
                raise NotImplementedError("self discharge not ported")
            max_ch = int(math.floor(cache.max_net_charging / res + DISCRETISER_GUARD)) \
                if cache.max_net_charging >= 0 else -1
            neg_dis = -cache.max_net_discharging
            max_dis = int(math.floor(neg_dis / res + DISCRETISER_GUARD)) if neg_dis >= 0 else -1
            e0 = 0 * res + lowest_level
            const_ext = cache.simulate_transition(e0, e0)
            const_val = float(self.assessment.assess(curves, self.multiplier, np.array([const_ext]), var_cost)[0])
            if math.isnan(const_val) and cache.can_hold:
                const_val = 0.0
            ch_val = np.empty(max(max_ch, 0))
            if max_ch > 0:
                targets = np.arange(1, max_ch + 1) * res + lowest_level
                ch_val = self.assessment.assess(curves, self.multiplier, cache.simulate_transition(e0, targets), var_cost)
            dis_val = np.empty(max(max_dis, 0))
            if max_dis > 0:
                targets = -np.arange(1, max_dis + 1) * res + lowest_level
                dis_val = self.assessment.assess(curves, self.multiplier, cache.simulate_transition(e0, targets), var_cost)
            # delta d -> value; deltas ordered ascending (= final state ascending for one initial state)
            deltas = np.arange(-max(max_dis, 0), max(max_ch, 0) + 1)
            trans = np.concatenate([dis_val[::-1], [const_val], ch_val])

            next_vals = best_value[step + 1] if step + 1 < N else water
            # EnergyStateManager.getInitialStates: limits at the previous period
            prev = DeviceCache(d, t - 1)
            i_lo = int(self._ceil_index(prev.lower, lowest_level))
            i_hi = int(self._floor_index(prev.upper, lowest_level))
            init = np.arange(i_lo, i_hi + 1)
            e = state_energy[init]
            low_nl = e * (1 - cache.eff_self_discharge) + cache.max_net_discharging
            high_nl = e * (1 - cache.eff_self_discharge) + cache.max_net_charging
            overflow = low_nl > cache.upper
            underflow = (~overflow) & (high_nl < cache.lower)
            if (overflow & d.can_cut_overflow).any() or (underflow & d.can_cut_underflow).any():
                raise NotImplementedError("CUT overflow/underflow not ported")
            lo = self._ceil_index(np.maximum(low_nl, cache.lower), lowest_level)
            hi = self._floor_index(np.minimum(high_nl, cache.upper), lowest_level)
            normal = ~(overflow | underflow)
            if normal.any() and ((hi - init)[normal].max(initial=-10**9) > max(max_ch, 0)
                                 or (init - lo)[normal].max(initial=-10**9) > max(max_dis, 0)):
                raise RuntimeError("final state outside cached transitions (Java would throw)")

            finals = init[None, :] + deltas[:, None]                       # [delta, initial]
            valid = normal[None, :] & (finals >= lo[None, :]) & (finals <= hi[None, :])
            safe = np.clip(finals, 0, n_states - 1)
            vals = trans[:, None] + next_vals[safe]
            bad = ~valid | np.isnan(vals)
            fill = -np.inf if maximise else np.inf
            vals = np.where(bad, fill, vals)
            k = np.argmax(vals, axis=0) if maximise else np.argmin(vals, axis=0)
            best = vals[k, np.arange(len(init))]
            feasible = (best > worst) if maximise else (best < worst)
            chosen = finals[k, np.arange(len(init))]
            best_value[step, init] = np.where(feasible, best, worst)
            nxt = np.where(feasible, chosen, STATE_INFEASIBLE)
            nxt = np.where(overflow, STATE_OVERFLOW, np.where(underflow, STATE_UNDERFLOW, nxt))
            best_next[step, init] = nxt
            if not (nxt >= 0).any():
                raise RuntimeError(f"Dispatch planning failed for {self.agent_id} at hour {t}")

        self.last_plan = (h0, best_value, best_next)  # kept for inspection / debugging

        # StateEvaluations.buildDispatchSchedule
        S = self.schedule_steps
        energy = d.energy
        ext, init_e, specific, prices = np.zeros(S), np.zeros(S), np.zeros(S), np.zeros(S)
        for i in range(S):
            t = h0 + i
            cache = DeviceCache(d, t)
            init_e[i] = energy
            level = int(java_round(energy / res)) + offset
            level = max(0, min(level, n_states - 1))
            state = level
            nxt = int(best_next[i, state])
            if nxt < 0:
                raise RuntimeError(f"Cannot plan valid dispatch for {self.agent_id} at hour {t}")
            planned = (nxt - state) * res
            planned_next = energy + planned
            if cache.lower <= energy <= cache.upper:
                next_energy = max(cache.lower, min(cache.upper, planned_next))
            else:
                next_energy = planned_next
            ext[i] = float(cache.simulate_transition(energy, next_energy))
            energy = next_energy
            v_next = best_value[i + 1] if i + 1 < N else water
            value_delta = v_next[nxt] - v_next[state]
            specific[i] = value_delta / planned if abs(planned) > EVALUATION_GUARD else 0.0
            prices[i] = sensitivity_price(self.curves[t], self.multiplier, ext[i])

        if self.bid_type == "ENSURE_DISPATCH":
            bids = np.where(ext > 0, SCARCITY_PRICE_IN_EUR_PER_MWH,
                            np.where(ext < 0, MINIMAL_PRICE_IN_EUR_PER_MWH, 0.0))
        else:  # STORAGE_CONTENT_VALUE
            bids = np.sign(ext) * specific
        return BidSchedule(h0, ext, bids, init_e, prices)
