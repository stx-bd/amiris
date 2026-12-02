"""
Replay an AMIRIS single-zone scenario hour by hour in Python and compare with the Java run.

    python pyamiris/replay.py [scenarios/Germany2025] [results/Germany2025]

Everything is computed from the scenario inputs, including storage dispatch planning
(GenericFlexibilityTrader + SensitivityForecaster, see storage.py / forecast.py).
run(scn, storage="exogenous") instead reads storage bids from the AMIRIS output
(awarded charge/discharge volume at the offered price), as in the first version of the port.

To experiment, load, edit, run:
    scn = load_scenario(Path("scenarios/Germany2025"), Path("results/Germany2025"))
    scn.conv_traders[1001].min_markup = -20          # lignite markups
    for p in scn.renewable_traders[0].policies.values():  # premium kept for negative runs of <= 3 h
        p.max_negative_hours = 3                           # (0 = never, -1 = always)
    out = run(scn)
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd

from bidding import (ConventionalPortfolio, ConventionalTrader, DemandTrader, IndividualPlant,
                     IndividualPortfolio, MarketValueTracker, Prototype, RenewableOperator,
                     RenewableTrader, SystemOperatorTrader, TimeSeries, epoch)
from coupling import NoSupportTrader, PowerForecastError
from forecast import FlexibilityAssessor, SensitivityForecaster
from market_clearing import (Bid, DemandOrderBook, DistributionMethod, MarketClearing,
                             SupplyOrderBook, java_hashmap_order, java_stream_sum)
from scenario_io import ACCOUNTING_HOURS, attrs, fame_time, pairs, read_scenario
from storage import GenericFlexibilityTrader
from support import SUPPORT_INSTRUMENTS, assign_dispatch, build_policy_item, calc_support

# ACCOUNTING_HOURS (730): FAME "1 month" = 2,628,000 s; verified against AMIRIS support payouts.
# The premium of accounting block k is paid out at the end of the block, so bids made afterwards see it,
# i.e. bids for delivery hours >= (k + 1) * 730. With a forecaster (ForecastPeriodInHours = F) the bid for
# hour h is prepared when the forecaster first asks for it, at hour h - F + 1, and reused for the real bid
# (AggregatorTrader.submitHourlyBids), so the premium only reaches delivery hours >= (k + 1) * 730 + F - 1.
# For Germany2025 (F = 730) that is hour (k + 2) * 730 - 1, i.e. "block k + 2" up to the last hour; the 7
# hours in Aug/Sep in which an MPVAR bid sets the price fit this (and none fits k + 1). Verified hour by
# hour for F = 240 with TestSupportFc. The payout amounts use block k's market value either way.

REGISTRATION_OFFSET_S = -37  # SetRegistration contract FirstDeliveryTime: installed power is read at start - 37 s


# ---------------------------------------------------------------- scenario loading
@dataclass
class Scenario:
    start: datetime
    hours: int
    portfolios: list[ConventionalPortfolio]
    conv_traders: dict[int, ConventionalTrader]
    trader_of_operator: dict[int, int]
    fuel_prices: dict[str, tuple[TimeSeries, float]]
    co2_price: TimeSeries
    renewables: list[RenewableOperator]
    res_trader_of: dict[int, object]
    demand: DemandTrader
    distribution: DistributionMethod
    storage_bids: pd.DataFrame | None  # exogenous, from the AMIRIS output
    scn_dir: Path = None
    storage_agents: list = None        # [(id, attributes)] of GenericFlexibilityTrader
    forecaster: dict = None            # SensitivityForecaster attributes
    renewable_traders: list = None     # all RenewableTrader agents
    aggregators: dict = None           # id -> RenewableTrader / SystemOperatorTrader (clients' marketers)
    policy_items: dict = None          # (policy set, instrument) -> support.PolicyItem
    carrier_of_set: dict = None        # policy set -> energy carrier (SetPolicies.register)
    # run state, reset by run(): [(key start hour, {policy set: premium})] filled at payouts, and the
    # order in which plant yields are summed per carrier
    premium_history: list = field(default_factory=list)
    yield_order: list = field(default_factory=list)
    negative_run: int = 0  # consecutive negative clearing prices up to the last cleared hour


def _build_individual_portfolio(b, builder_to_op, ts, start):
    """agents/conventionals/IndividualPlantBuilder.java: plants with their own efficiency, capacity,
    activation / deactivation time and optional overrides of the prototype's time series."""
    at = b["Attributes"]
    proto = Prototype.from_attrs(at["Prototype"], ts)
    plants = []
    for i, p in enumerate(at["Plants"], start=1):
        ov = p.get("Override", {}) or {}
        plant = IndividualPlant(
            efficiency=p["Efficiency"], capacity_mw=p["NetCapacityInMW"],
            outage=ts(ov["OutageFactor"]) if "OutageFactor" in ov else proto.outage,
            opex_var=ts(ov["OpexVarInEURperMWH"]) if "OpexVarInEURperMWH" in ov else proto.opex_var,
            must_run=ts(ov["MustRunFactor"]) if "MustRunFactor" in ov else proto.must_run,
            plant_id=p.get("Id", f"Auto_{i}"))
        if "ActivationTime" in p:
            plant.construction_s = fame_time(p["ActivationTime"])
        if "DeactivationTime" in p:
            plant.tear_down_s = fame_time(p["DeactivationTime"])
        plants.append(plant)
    return IndividualPortfolio(b["Id"], builder_to_op[b["Id"]], proto, plants, start_s=epoch(start))


def load_scenario(scn_dir: Path, amiris_results: Path | None = None) -> Scenario:
    start, hours, agents, contracts = read_scenario(scn_dir)  # hours: 8,760 for "1 year" (FAME year = 365 days)

    def ts(x):
        return TimeSeries(x, scn_dir)

    by_type = lambda t: [a for a in agents.values() if a["Type"] == t]
    links = lambda product: [p for c in contracts if c["ProductName"] == product for p in pairs(c)]
    builder_to_op = dict(links("PowerPlantPortfolio"))
    # operator -> its conventional trader: the trader that forwards the gate closure / forecast requests
    op_to_trader = {r: s for s, r in links("GateClosureForward") + links("ForecastRequestForward")
                    if r in builder_to_op.values()}

    portfolios = [ConventionalPortfolio.from_builder(b, builder_to_op[b["Id"]], ts, epoch(start))
                  for b in by_type("PredefinedPlantBuilder")]
    for b in by_type("IndividualPlantBuilder"):
        portfolios.append(_build_individual_portfolio(b, builder_to_op, ts, start))

    conv_traders = {t["Id"]: ConventionalTrader(t["Id"], attrs(t).get("MinimumMarkup", 0.0),
                                                attrs(t).get("MaximumMarkup", 0.0))
                    for t in by_type("ConventionalTrader")}

    fm = by_type("FuelsMarket")[0]["Attributes"]["FuelPrices"]
    fuel_prices = {f["FuelType"]: (ts(f["Price"]), f["ConversionFactor"]) for f in fm}
    co2 = ts(by_type("CarbonMarket")[0]["Attributes"]["Co2Prices"])

    # ---- renewable operators (set, carrier, instrument per operator)
    renewables = []
    logging_offset = {c["SenderId"]: c["FirstDeliveryTime"] % 3600 for c in contracts
                      if c["ProductName"] == "PotentialLogging" and isinstance(c["SenderId"], int)}
    for a in agents.values():
        if a["Type"] not in ("VariableRenewableOperator", "VariableRenewableOperatorPpa", "Biogas"):
            continue
        at = a["Attributes"]
        if a["Type"] == "Biogas":
            kw = dict(biogas_mode=at["OperationMode"])
            if at["OperationMode"] == "FROM_FILE":
                kw["profile"] = ts(at["DispatchTimeSeries"])
            else:
                kw["full_load_hours"] = at["FullLoadHoursPerYear"]
        else:
            kw = dict(profile=ts(at["YieldProfile"]))
        if a["Type"] == "VariableRenewableOperatorPpa":
            kw["ppa_price"] = ts(at["PpaPriceInEURperMWH"])
            kw["potential_logging_offset_s"] = logging_offset.get(a["Id"])
        renewables.append(RenewableOperator(a["Id"], at.get("PolicySet"), at["EnergyCarrier"],
                                            at.get("SupportInstrument"), ts(at["InstalledPowerInMW"]),
                                            ts(at["OpexVarInEURperMWH"]), **kw))

    # ---- SupportPolicy: policy item per (set, instrument); the energy carrier of a set comes from
    # the registered clients (SetPolicies.register: last registration wins)
    policy_items = {}
    for entry in by_type("SupportPolicy")[0]["Attributes"]["SetSupportData"]:
        for instrument in SUPPORT_INSTRUMENTS:
            if instrument in entry:
                policy_items[(entry["PolicySet"], instrument)] = build_policy_item(instrument, entry[instrument], ts)
    carrier_of_set = {op.policy_set: op.energy_carrier for op in renewables}
    policies_for = lambda ops: {op.policy_set: policy_items[(op.policy_set, op.support_instrument)]
                                for op in ops if (op.policy_set, op.support_instrument) in policy_items}

    # ---- marketers of the renewable operators (AggregatorTrader subclasses)
    reg = dict(links("SetRegistration"))
    traders = {}
    renewable_traders = []
    for t in by_type("RenewableTrader"):
        at = attrs(t)
        forecasts = {f["EnergyCarrier"]: ts(f["Forecast"]) for f in at.get("MarketValueForecasts", [])}
        rt = RenewableTrader(t["Id"], policies_for([o for o in renewables if reg.get(o.agent_id) == t["Id"]]),
                             at.get("ShareOfRevenues", 0.0), at.get("MarketValueForecastMethod", "PREVIOUS_MONTH"),
                             forecasts)
        renewable_traders.append(rt)
        traders[rt.agent_id] = rt
    for t in by_type("SystemOperatorTrader"):
        traders[t["Id"]] = SystemOperatorTrader(t["Id"])
    for t in by_type("NoSupportTrader"):  # unsupported plants: bid at marginal cost, keep market revenue
        fe = attrs(t).get("ForecastError")
        err = PowerForecastError(fe["Mean"], fe["StandardDeviation"]) if fe else None
        traders[t["Id"]] = NoSupportTrader(t["Id"], err, attrs(t)["ShareOfRevenues"])
    res_trader_of = {s: traders[r] for s, r in reg.items()}

    d = by_type("DemandTrader")[0]
    demand = DemandTrader(d["Id"], [(ts(l["DemandSeries"]), ts(l["ValueOfLostLoad"])) for l in d["Attributes"]["Loads"]])
    mkt = by_type("DayAheadMarketSingleZone")[0]["Attributes"]["Clearing"]

    storage = None
    if amiris_results is not None and (amiris_results / "GenericFlexibilityTrader.csv").exists():
        storage = pd.read_csv(amiris_results / "GenericFlexibilityTrader.csv", sep=";")
        storage["TimeStep"] = pd.to_datetime(storage["TimeStep"])

    storage_agents = [(a["Id"], a["Attributes"]) for a in by_type("GenericFlexibilityTrader")]
    fc = by_type("SensitivityForecaster")
    return Scenario(start, hours, portfolios, conv_traders, op_to_trader, fuel_prices, co2, renewables,
                    res_trader_of, demand, DistributionMethod[mkt["DistributionMethod"]], storage,
                    scn_dir, storage_agents, fc[0]["Attributes"] if fc else None,
                    renewable_traders, traders, policy_items, carrier_of_set)


# ------------------------------------------------------------------------ hourly loop
def _set_premium_for(scn: Scenario, target_hour: int) -> None:
    """ClientData.getMarketPremiaInEURperMWH().floorKey(target): latest premium whose key period
    starts at or before the delivery hour (keys known so far)."""
    best = None
    for key_start, premia in scn.premium_history:
        if key_start <= target_hour:
            best = premia
    for trader in scn.renewable_traders or []:
        trader.last_premium = dict(best) if best else {}
        trader.previous_negative_hours = scn.negative_run  # realised state "now" (also for forecast bids)


def _yield_order(aggregator_ops: dict[int, list]) -> list[int]:
    """Order of YieldPotential messages: aggregators by ascending id, each iterating its
    HashMap<Long, ClientData> of plant operators (registered in ascending id order)."""
    return [i for tid in sorted(aggregator_ops) for i in java_hashmap_order([op.agent_id for op in aggregator_ops[tid]])]


def _build_entries(scn: Scenario, h: int, t0: float):
    """Bids of conventional, renewable and demand traders for hour index h as
    (trader id, sub id, bid) entries; also used as forecast bids (premium state of 'now')."""
    ts = t0 + 3600 * h
    _set_premium_for(scn, h)
    s_entries, d_entries = [], []
    co2 = scn.co2_price.value_earlier_equal(ts)
    conv_offered = {}
    for pf in scn.portfolios:
        series, factor = scn.fuel_prices[pf.proto.fuel_type]
        trader = scn.conv_traders[scn.trader_of_operator[pf.operator_id]]
        bids = trader.bids(pf.marginals(ts, series.value_linear(ts) * factor, co2))
        s_entries += [(trader.agent_id, pf.operator_id, b) for b in bids]
        conv_offered[trader.agent_id] = sum(b.energy_mwh for b in bids)
    potentials = {}
    for op in scn.renewables:
        mw, cost = op.marginal(ts)
        trader = scn.res_trader_of[op.agent_id]
        s_entries.append((trader.agent_id, op.agent_id, trader.bid(op, mw, cost, ts)))
        potentials[op.agent_id] = (op.energy_carrier, mw)
    yields = {}  # MarketData.addYieldValue: summed per carrier in YieldPotential message order
    if not scn.yield_order:  # set by run(); computed here when called on its own
        scn.yield_order = _yield_order(_aggregator_ops(scn))
    for op_id in scn.yield_order:
        carrier, mw = potentials[op_id]
        yields[carrier] = yields.get(carrier, 0.0) + mw
    d_entries += [(scn.demand.agent_id, 0, b) for b in scn.demand.bids(ts)]
    return s_entries, d_entries, conv_offered, yields


def _books(s_entries, d_entries):
    """Order books with bids entered by ascending trader id, and within a renewable aggregator by ascending
    plant-operator id (assumed FAME message order; it only affects ties, i.e. the last bits of cumulative sums).
    The sort is stable, so the bids of one sender keep their order."""
    supply, demand = SupplyOrderBook(), DemandOrderBook()
    key = lambda e: (e[0], e[1])
    for tid, _, bid in sorted(s_entries, key=key):
        supply.add_bid(bid, tid)
    for tid, _, bid in sorted(d_entries, key=key):
        demand.add_bid(bid, tid)
    return supply, demand


class ClientBook:
    """ClientData of one plant operator at its aggregator: dispatch and market revenue per hour
    of the current accounting period."""

    def __init__(self):
        self.hours, self.dispatch, self.revenue = [], [], []

    def clear(self):
        self.hours.clear()
        self.dispatch.clear()
        self.revenue.clear()


def _aggregator_ops(scn: Scenario) -> dict[int, list]:
    """trader id -> its plant operators (ascending id; ClientData registers in that order)."""
    ops = {}
    for op in sorted(scn.renewables, key=lambda o: o.agent_id):
        ops.setdefault(scn.res_trader_of[op.agent_id].agent_id, []).append(op)
    return ops


def _settle_accounting_period(scn: Scenario, k: int, tracker: MarketValueTracker, clients: dict,
                              aggregator_ops: dict, row: dict) -> dict:
    """End of accounting block k: SupportPolicy.calcSupportPayout for every client (requests come in the
    aggregator's HashMap order), AggregatorTrader.digestSupportPayout / payoutClients. Fills the output
    row and returns the market premium per policy set (ClientData.appendMarketPremium)."""
    t0 = epoch(scn.start)
    period_start = t0 + 3600 * ACCOUNTING_HOURS * k          # SupportRequestData.accountingPeriod start = block start
    block_start = ACCOUNTING_HOURS * k
    premia = {}
    for tid, ops in sorted(aggregator_ops.items()):
        trader = scn.aggregators[tid]
        by_id = {op.agent_id: op for op in ops}
        support = {}
        received = refunded = 0.0
        for op_id in java_hashmap_order(list(by_id)):
            op, book = by_id[op_id], clients[op_id]
            if isinstance(trader, NoSupportTrader):  # no SupportPayoutRequest contract -> no support
                support[op_id] = 0.0
                continue
            item = scn.policy_items[(op.policy_set, op.support_instrument)]
            market_value = tracker.market_value(scn.carrier_of_set[op.policy_set])
            prices = [tracker.prices[hh - block_start] for hh in book.hours]
            payment, premium = calc_support(item, [t0 + 3600 * hh for hh in book.hours], book.dispatch, prices,
                                            op.installed_mw.value_linear(t0 + REGISTRATION_OFFSET_S), period_start,
                                            market_value)
            support[op_id] = payment
            received += max(0.0, payment)
            refunded -= min(0.0, payment)
            if item.is_market_premium:
                premia[op.policy_set] = premium
        market_revenues = 0.0
        for op in ops:                                           # Payout contracts: receivers in id order
            revenue = 0.0
            for r in clients[op.agent_id].revenue:               # TreeMap order = hour order
                revenue += r
            market_revenues += revenue
            row[f"op{op.agent_id}_support"] = support[op.agent_id]
            row[f"op{op.agent_id}_money"] = trader.payout(support[op.agent_id], revenue)
        row[f"res{tid}_recv_support"], row[f"res{tid}_refund"], row[f"res{tid}_recv_rev"] = received, refunded, market_revenues
    return premia


def _dispatch_renewables(scn: Scenario, h: int, t0: float, s_entries, supply, price: float, clients: dict,
                         aggregator_ops: dict, row: dict) -> None:
    """AggregatorTrader.assignDispatch for every renewable marketer: split the awarded energy over the
    clients, log dispatch and market revenue (ClientData.appendStepDispatchAndRevenue) and fill the
    per-operator / per-trader output columns (offered, awarded, potential)."""
    ts = t0 + 3600 * h
    for tid, ops in aggregator_ops.items():
        offers = sorted(((op_id, bid) for t, op_id, bid in s_entries if t == tid), key=lambda e: e[0])
        # AggregatorTrader.storeOfferedEnergy: DoubleStream.sum over the producer bids
        row[f"res{tid}_offered"] = java_stream_sum([bid.energy_mwh for _, bid in offers])
        awarded = supply.traders_sum_of_power(tid)
        dispatch, potential = assign_dispatch([(i, bid.energy_mwh, bid.price_eur_per_mwh) for i, bid in offers], awarded)
        row[f"res{tid}_awarded"], row[f"res{tid}_potential"] = awarded, potential
        for op_id, energy in dispatch:
            book = clients[op_id]
            book.hours.append(h)
            book.dispatch.append(energy)
            book.revenue.append(price * energy)
            row[f"op{op_id}_awarded"] = energy
        for op in ops:
            row[f"op{op.agent_id}_offered"] = op.available_power(ts) + op.logged_potential(ts)


def run(scn: Scenario, verbose=True, storage: str = "endogenous", hours: int | None = None) -> pd.DataFrame:
    """storage="endogenous": GenericFlexibilityTrader + SensitivityForecaster ported (default);
    storage="exogenous": storage bids read from the AMIRIS output."""
    clearing = MarketClearing(scn.distribution)
    tracker = MarketValueTracker()
    t0_wall = time.time()
    t0 = epoch(scn.start)
    n_hours = hours or scn.hours
    times = pd.date_range(scn.start, periods=n_hours, freq="h")

    storage_by_hour = {}
    if storage == "exogenous" and scn.storage_bids is not None:
        for t, g in scn.storage_bids.groupby("TimeStep"):
            storage_by_hour[t] = g

    scn.premium_history = []
    scn.negative_run = 0
    clients = {op.agent_id: ClientBook() for op in scn.renewables}
    aggregator_ops = _aggregator_ops(scn)
    scn.yield_order = _yield_order(aggregator_ops)
    premium_lag_hours = int(scn.forecaster["ForecastPeriodInHours"]) - 1 if scn.forecaster else 0
    traders, forecaster = [], None
    if storage == "endogenous" and scn.storage_agents:
        ts_of_hour = lambda hh: t0 + 3600 * hh
        traders = [GenericFlexibilityTrader(i, a, scn.scn_dir, ts_of_hour) for i, a in sorted(scn.storage_agents)]
        fa = scn.forecaster
        me = fa.get("MultiplierEstimation", {}) or {}
        assessor = FlexibilityAssessor(me.get("IgnoreAwardFactor", 1000.0), me.get("InitialEstimateWeight", 24),
                                       me.get("DecayInterval", -1))
        # ForecastRegistration at start - 30 s: amount = average of charge and discharge power
        assessor.register({tr.agent_id: tr.registration_energy(0) for tr in traders})
        fc_clearing = MarketClearing(DistributionMethod[fa["Clearing"]["DistributionMethod"]])
        forecaster = SensitivityForecaster(int(fa["ForecastPeriodInHours"]), fc_clearing, assessor,
                                           lambda hh: _books(*_build_entries(scn, hh, t0)[:2]))

    rows = []
    for h, t in enumerate(times):
        row = {"timestamp": t}
        # accounting period end: support payouts (SupportPolicy.calcSupportPayout, AggregatorTrader.payoutClients)
        # and, for market premia (MPVAR, CFD), the premium that PREVIOUS_MONTH bids use later.
        if h > 0 and h % ACCOUNTING_HOURS == 0:
            k = h // ACCOUNTING_HOURS - 1                      # block just paid out
            premia = _settle_accounting_period(scn, k, tracker, clients, aggregator_ops, row)
            scn.premium_history.append(((k + 1) * ACCOUNTING_HOURS + premium_lag_hours, premia))
            tracker.reset()
            for c in clients.values():
                c.clear()

        if forecaster is not None:
            forecaster.request_forecasts(h)                         # T-26 .. T-21
            for tr in traders:                                       # T-21 request, T-19 response
                missing = tr.missing_forecast_hours(h)
                mult = forecaster.assessor.multiplier(tr.agent_id)
                tr.store_forecasts({x: forecaster.sensitivity(x) for x in missing}, mult)
            forecaster.clear_before(h)
            row["forecast_price"], row["forecast_traded"] = forecaster.forecast_at(h)

        s_entries, d_entries, conv_offered, yields = _build_entries(scn, h, t0)

        g = storage_by_hour.get(t)
        if g is not None:
            for r in g.itertuples():
                if r.AwardedDischargeEnergyInMWH > 0:
                    s_entries.append((r.AgentId, 0, Bid(r.AwardedDischargeEnergyInMWH, r.OfferedDischargePriceInEURperMWH)))
                if r.AwardedChargeEnergyInMWH > 0:
                    d_entries.append((r.AgentId, 0, Bid(r.AwardedChargeEnergyInMWH, r.OfferedChargePriceInEURperMWH)))
        offers = {}
        for tr in traders:                                           # T+0: bids
            charge, discharge, price = tr.prepare_bids(h)
            s_entries.append((tr.agent_id, 0, Bid(discharge, price, float("nan"))))
            d_entries.append((tr.agent_id, 0, Bid(charge, price, float("nan"))))
            offers[tr.agent_id] = (charge, discharge, price)
        supply, demand = _books(s_entries, d_entries)

        res = clearing.clear(supply, demand)
        scn.negative_run = scn.negative_run + 1 if res.price_eur_per_mwh < 0 else 0
        tracker.add_hour(res.price_eur_per_mwh, yields)
        _dispatch_renewables(scn, h, t0, s_entries, supply, res.price_eur_per_mwh, clients, aggregator_ops, row)

        net_awards = {}
        for tr in traders:                                           # T+4 awards, T+6 NetAward
            charge = demand.traders_sum_of_power(tr.agent_id)
            discharge = supply.traders_sum_of_power(tr.agent_id)
            tr.digest_award(h, charge, discharge)
            net_awards[tr.agent_id] = discharge - charge
            c, dsc, p = offers[tr.agent_id]
            a = tr.agent_id
            row[f"s{a}_charge"], row[f"s{a}_discharge"], row[f"s{a}_stored"] = charge, discharge, tr.device.energy
            row[f"s{a}_charge_price"] = p if c > 0 else 0.0
            row[f"s{a}_discharge_price"] = p if dsc > 0 else 0.0
            row[f"s{a}_multiplier"] = tr.multiplier
            row[f"s{a}_price_prediction"] = tr.expected_price(h)
        if forecaster is not None:
            forecaster.assessor.save_awards(net_awards)

        row.update({"price": res.price_eur_per_mwh, "traded_mwh": res.traded_energy_mwh})
        for tid in scn.conv_traders:
            row[f"offered_{tid}"] = conv_offered.get(tid, 0.0)
            row[f"awarded_{tid}"] = supply.traders_sum_of_power(tid)
        rows.append(row)
        if verbose and h % 500 == 0:
            print(f"  hour {h:5d}  {t:%Y-%m-%d %H:%M}  price {res.price_eur_per_mwh:8.2f}  ({time.time() - t0_wall:.0f}s)",
                  flush=True)
    return pd.DataFrame(rows).set_index("timestamp")


# -------------------------------------------------------------------- validation
def compare(py: pd.DataFrame, amiris_results: Path) -> None:
    m = pd.read_csv(amiris_results / "DayAheadMarketSingleZone.csv", sep=";", parse_dates=["TimeStep"])
    m = m.set_index("TimeStep")
    d = py["price"] - m["ElectricityPriceInEURperMWH"].reindex(py.index)
    print(f"\nPrice vs AMIRIS ({len(d)} h): exact(<1e-6) {(d.abs() < 1e-6).mean():.1%}  "
          f"within 0.01 {(d.abs() < 0.01).mean():.1%}  MAE {d.abs().mean():.4f}  max |diff| {d.abs().max():.3f}")
    print(f"  mean price  python {py['price'].mean():.2f}  amiris {m['ElectricityPriceInEURperMWH'].mean():.2f}")

    ct = pd.read_csv(amiris_results / "ConventionalTrader.csv", sep=";", parse_dates=["TimeStep"])
    print("\nConventional traders: |python - amiris| mean MWh/h (offered, awarded); annual TWh awarded")
    for tid, g in ct.groupby("AgentId"):
        g = g.set_index("TimeStep").reindex(py.index)
        do = (py[f"offered_{tid}"] - g["OfferedEnergyInMWH"]).abs().mean()
        da = (py[f"awarded_{tid}"] - g["AwardedEnergyInMWH"]).abs().mean()
        print(f"  {tid}: offered {do:9.4f}   awarded {da:9.2f}   "
              f"TWh py {py[f'awarded_{tid}'].sum() / 1e6:6.2f} / amiris {g['AwardedEnergyInMWH'].sum() / 1e6:6.2f}")


if __name__ == "__main__":
    scn_dir = Path(sys.argv[1] if len(sys.argv) > 1 else "scenarios/Germany2025")
    res_dir = Path(sys.argv[2] if len(sys.argv) > 2 else "results/Germany2025")
    scn = load_scenario(scn_dir, res_dir)
    out = run(scn)
    out_dir = Path("results/pyamiris") / scn_dir.name
    out_dir.mkdir(parents=True, exist_ok=True)
    out.to_csv(out_dir / "replay_hourly.csv")
    compare(out, res_dir)
    print(f"\nWrote {out_dir / 'replay_hourly.csv'}")
