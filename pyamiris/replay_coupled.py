"""
Replay a multi-zone (market-coupled) AMIRIS scenario hour by hour and compare with the Java run.

    python pyamiris/replay_coupled.py [examples/demo/SimpleCoupled] [results/SimpleCoupled]

Supported agent types: DayAheadMarketMultiZone, MarketCoupling, PredefinedPlantBuilder,
ConventionalPlantOperator, ConventionalTrader, FuelsMarket, CarbonMarket, VariableRenewableOperator,
Biogas (FROM_FILE), NoSupportTrader, SystemOperatorTrader, RenewableTrader (MPVAR), SupportPolicy,
DemandTrader, ImportTrader, GenericFlexibilityTrader (STATE_OF_CHARGE, see storage.py) and
SensitivityForecaster (see forecast.py), including the coupled forecast clearings.

Per hour, as in AMIRIS: every zone collects its traders' bids, clears once on its own
(pre-coupling, output only), MarketCoupling shifts demand between zones (DemandBalancer),
then every zone clears its coupled books and sends awards.

Storage in coupled runs (same hour schedule as replay.py, but per zone): each SensitivityForecaster
collects BidsForecast bids of its zone's traders for the missing hours of its horizon, sends them with
the zone's transmission book to MarketCoupling (TransmissionAndBidForecasts, one coupling per forecast
hour, no output), clears the coupled books itself and derives its merit-order sensitivities from that
coupled result. Storage bids go to the zone exchange as ordinary supply+demand bids and are therefore
subject to demand shifting; the awards they receive include the import/export-book energy.
Assumption: bids enter each zone's order books in ascending trader-id order (FAME message order);
this only matters for ties.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pandas as pd

from forecast import FlexibilityAssessor, SensitivityForecaster
from storage import GenericFlexibilityTrader
from bidding import (ConventionalPortfolio, ConventionalTrader, DemandTrader, MarketValueTracker, RenewableOperator,
                     RenewableTrader, SystemOperatorTrader, TimeSeries, epoch)
from coupling import (CouplingData, DayAheadMarketMultiZone, ImportTrader, MarketCoupling, NoSupportTrader,
                      PowerForecastError, TransmissionBook, TransmissionCapacity)
from market_clearing import (JAVA_DOUBLE_MAX, Bid, DemandOrderBook, DistributionMethod, MarketClearing,
                             ShortagePriceMethod, SupplyOrderBook)
from scenario_io import ACCOUNTING_HOURS, attrs, pairs, read_scenario
from support import build_policy_item

SUPPORTED = {"DayAheadMarketMultiZone", "MarketCoupling", "PredefinedPlantBuilder", "ConventionalPlantOperator",
             "ConventionalTrader", "FuelsMarket", "CarbonMarket", "VariableRenewableOperator", "Biogas",
             "NoSupportTrader", "SystemOperatorTrader", "RenewableTrader", "SupportPolicy", "DemandTrader",
             "ImportTrader", "GenericFlexibilityTrader", "SensitivityForecaster"}


class CoupledScenario:
    def __init__(self, scn_dir: Path):
        self.start, self.hours, agents, contracts = read_scenario(scn_dir)
        ts = lambda x: TimeSeries(x, scn_dir)
        unsupported = {a["Type"] for a in agents.values()} - SUPPORTED
        if unsupported:
            raise NotImplementedError(f"agent types not ported: {sorted(unsupported)}")
        links = lambda product: [p for c in contracts if c["ProductName"] == product for p in pairs(c)]
        of_type = lambda t: [a for a in agents.values() if a["Type"] == t]

        # markets and coupling
        self.markets: dict[int, DayAheadMarketMultiZone] = {}
        for m in of_type("DayAheadMarketMultiZone"):
            at = attrs(m)
            cl = at["Clearing"]
            clearing = MarketClearing(DistributionMethod[cl["DistributionMethod"]],
                                      ShortagePriceMethod[cl.get("ShortagePriceMethod", "ValueOfLostLoad")])
            trans = {t["MarketZone"]: ts(t["CapacityInMW"]) for t in at.get("Transmission", [])}
            self.markets[m["Id"]] = DayAheadMarketMultiZone(m["Id"], at.get("MarketZone"), trans, clearing)
        mc = of_type("MarketCoupling")
        self.coupling = None
        self.coupling_order: list[int] = []
        if mc:
            at = attrs(mc[0])
            self.coupling = MarketCoupling(mc[0]["Id"], at.get("MinimumDemandOffsetInMWH", 1.0),
                                           at.get("MaximumShiftedEnergyPerIterationInMWH", JAVA_DOUBLE_MAX))
            self.coupling_order = [s for s, r in links("TransmissionAndBids") if r == mc[0]["Id"]]

        self.bids_to = {s: r for s, r in links("Bids") if r in self.markets}             # trader -> market
        self.award_receivers = {m: [r for s, r in links("Awards") if s == m] for m in self.markets}

        # conventionals
        builder_to_op = dict(links("PowerPlantPortfolio"))
        op_to_trader = {r: s for s, r in links("GateClosureForward") + links("ForecastRequestForward")
                        if r in builder_to_op.values()}
        fuels_markets = {f["Id"]: {x["FuelType"]: (ts(x["Price"]), x["ConversionFactor"])
                                   for x in attrs(f)["FuelPrices"]} for f in of_type("FuelsMarket")}
        carbon = {c["Id"]: ts(attrs(c)["Co2Prices"]) for c in of_type("CarbonMarket")}
        fuel_of_op = {s: r for s, r in links("FuelPriceRequest") + links("FuelPriceForecastRequest")}
        co2_of_op = {s: r for s, r in links("Co2PriceRequest") + links("Co2PriceForecastRequest")}
        self.portfolios = []
        t0 = epoch(self.start)
        for b in of_type("PredefinedPlantBuilder"):
            op = builder_to_op[b["Id"]]
            pf = ConventionalPortfolio.from_builder(b, op, ts, t0)
            series, factor = fuels_markets[fuel_of_op[op]][pf.proto.fuel_type]
            self.portfolios.append((pf, op_to_trader[op], series, factor, carbon[co2_of_op[op]]))
        self.conv_traders = {t["Id"]: ConventionalTrader(t["Id"], attrs(t).get("MinimumMarkup", 0.0),
                                                         attrs(t).get("MaximumMarkup", 0.0))
                             for t in of_type("ConventionalTrader")}

        # renewables and their marketers
        self.res_traders = {}
        for t in of_type("NoSupportTrader"):
            fe = attrs(t).get("ForecastError")
            err = PowerForecastError(fe["Mean"], fe["StandardDeviation"]) if fe else None
            self.res_traders[t["Id"]] = NoSupportTrader(t["Id"], err)
        for t in of_type("SystemOperatorTrader"):
            self.res_traders[t["Id"]] = SystemOperatorTrader(t["Id"])
        self.policy_of_trader = {s: r for s, r in links("SupportInfoRequest")}
        self.policy_sets = {}  # policy agent -> {set: support.Mpvar}
        for p in of_type("SupportPolicy"):
            self.policy_sets[p["Id"]] = {item["PolicySet"]: build_policy_item("MPVAR", item["MPVAR"], ts)
                                         for item in attrs(p).get("SetSupportData", []) if "MPVAR" in item}
        for t in of_type("RenewableTrader"):
            self.res_traders[t["Id"]] = RenewableTrader(
                t["Id"], self.policy_sets.get(self.policy_of_trader.get(t["Id"]), {}))
        self.renewables = []
        for a in agents.values():
            if a["Type"] not in ("VariableRenewableOperator", "Biogas"):
                continue
            at = attrs(a)
            if a["Type"] == "Biogas" and at["OperationMode"] != "FROM_FILE":
                raise NotImplementedError("Biogas OperationMode " + at["OperationMode"])
            prof = at["YieldProfile"] if a["Type"] == "VariableRenewableOperator" else at["DispatchTimeSeries"]
            self.renewables.append(RenewableOperator(a["Id"], at.get("PolicySet"), at["EnergyCarrier"],
                                                     at.get("SupportInstrument"), ts(at["InstalledPowerInMW"]),
                                                     ts(at["OpexVarInEURperMWH"]), ts(prof)))
        self.res_trader_of = {s: r for s, r in links("SetRegistration")}

        # MPVAR market value bookkeeping per support policy (prices from its exchange, yields from its marketers)
        self.policy_exchange = {r: s for s, r in links("Awards") if r in self.policy_sets}
        self.policy_marketers = {p: [s for s, r in links("YieldPotential") if r == p] for p in self.policy_sets}
        self.trackers = {p: MarketValueTracker() for p in self.policy_sets}

        self.demand = {d["Id"]: DemandTrader(d["Id"], [(ts(l["DemandSeries"]), ts(l["ValueOfLostLoad"]))
                                                       for l in attrs(d)["Loads"]]) for d in of_type("DemandTrader")}
        self.imports = {i["Id"]: ImportTrader(i["Id"], [(ts(x["AvailableEnergyForImport"]), ts(x["ImportCostInEURperMWH"]))
                                                       for x in attrs(i)["Imports"]]) for i in of_type("ImportTrader")}


        # storage agents and their sensitivity forecasters (one forecaster per zone)
        self.scn_dir = scn_dir
        self.storage_specs = sorted((a["Id"], attrs(a)) for a in of_type("GenericFlexibilityTrader"))
        self.forecaster_specs = {f["Id"]: attrs(f) for f in of_type("SensitivityForecaster")}
        self.forecaster_of_storage = {s: r for s, r in links("ForecastRegistration")}
        for sid, _ in self.storage_specs:
            if self.forecaster_of_storage.get(sid) not in self.forecaster_specs:
                raise ValueError(f"storage {sid} has no ForecastRegistration contract with a SensitivityForecaster")
        if (self.storage_specs or self.forecaster_specs) and any(isinstance(t, RenewableTrader)
                                                                  for t in self.res_traders.values()) \
                and any(self.policy_sets.values()):
            raise NotImplementedError("storage/forecasts with MPVAR renewables: premium state of forecast bids "
                                      "is not ported for coupled runs")
        coupling_id = mc[0]["Id"] if mc else None
        self.forecast_coupling_order = [s for s, r in links("TransmissionAndBidForecasts") if r == coupling_id]
        has_transmission = {r for s, r in links("TransmissionCapacities") if s in self.markets
                            and self.markets[s].transmission}
        self.forecast_coupled = {f: (f in has_transmission and coupling_id is not None)
                                 for f in self.forecaster_specs}
        self.forecast_market = {}   # forecaster -> market whose transmission capacities it uses
        for s, r in links("TransmissionCapacities") + links("GateClosureInfo"):
            if r in self.forecaster_specs and s in self.markets:
                self.forecast_market.setdefault(r, s)
        self.forecast_traders = {f: sorted(s for s, r in links("BidsForecast") if r == f)
                                 for f in self.forecaster_specs}
        self.storage_of_forecaster = {f: [sid for sid, _ in self.storage_specs if self.forecaster_of_storage[sid] == f]
                                      for f in self.forecaster_specs}


def collect_bids(scn: CoupledScenario, ts: float):
    """Bids of all non-storage traders for delivery time ts: ({trader: (supply, demand)}, yields per trader).
    Used for the actual bids and, with the same state, for forecast bids."""
    bids = {}  # trader -> (supply, demand)
    for pf, tid, series, factor, co2 in scn.portfolios:
        b = scn.conv_traders[tid].bids(pf.marginals(ts, series.value_linear(ts) * factor, co2.value_earlier_equal(ts)))
        bids.setdefault(tid, ([], []))[0].extend(b)
    yields_by_trader = {}
    for op in sorted(scn.renewables, key=lambda o: o.agent_id):
        tid = scn.res_trader_of[op.agent_id]
        mw, cost = op.marginal(ts)
        bids.setdefault(tid, ([], []))[0].append(scn.res_traders[tid].bid(op, mw, cost, ts))
        y = yields_by_trader.setdefault(tid, {})
        y[op.energy_carrier] = y.get(op.energy_carrier, 0.0) + mw
    for tid, d in scn.demand.items():
        bids[tid] = ([], d.bids(ts))
    for tid, imp in scn.imports.items():
        bids[tid] = (imp.bids(ts), [])
    return bids, yields_by_trader


class CoupledForecasting:
    """All SensitivityForecasters of a coupled scenario plus the per-hour forecast coupling."""

    def __init__(self, scn: CoupledScenario, t0: float):
        self.scn, self.t0 = scn, t0
        self.fc: dict[int, SensitivityForecaster] = {}
        for fid, at in sorted(scn.forecaster_specs.items()):
            me = at.get("MultiplierEstimation", {}) or {}
            assessor = FlexibilityAssessor(me.get("IgnoreAwardFactor", 1000.0), me.get("InitialEstimateWeight", 24),
                                           me.get("DecayInterval", -1))
            cl = at["Clearing"]
            clearing = MarketClearing(DistributionMethod[cl["DistributionMethod"]],
                                      ShortagePriceMethod[cl.get("ShortagePriceMethod", "ValueOfLostLoad")])
            self.fc[fid] = SensitivityForecaster(int(at["ForecastPeriodInHours"]), clearing, assessor, None)
        ts_of_hour = lambda hh: t0 + 3600 * hh
        self.storage = {sid: GenericFlexibilityTrader(sid, at, scn.scn_dir, ts_of_hour) for sid, at in scn.storage_specs}
        for fid, f in self.fc.items():  # ForecastRegistration: average of charge and discharge power
            f.assessor.register({sid: self.storage[sid].registration_energy(0) for sid in scn.storage_of_forecaster[fid]})
        self._bid_cache: dict[int, dict] = {}

    def _bids_at(self, hour: int):
        if hour not in self._bid_cache:
            self._bid_cache[hour] = collect_bids(self.scn, self.t0 + 3600 * hour)[0]
        return self._bid_cache[hour]

    def _books(self, fid: int, hour: int):
        bids = self._bids_at(hour)
        supply, demand = SupplyOrderBook(), DemandOrderBook()
        for tid in self.scn.forecast_traders[fid]:  # BidsForecast message order (ascending sender id)
            s, d = bids.get(tid, ([], []))
            supply.add_bids(s or [], tid)
            demand.add_bids(d or [], tid)
        return supply, demand

    def request_forecasts(self, hour: int):
        """sendForecastRequests + digestForecastBids + forecast coupling + clearMarketCoupled."""
        scn = self.scn
        for old in [t for t in self._bid_cache if t < hour]:
            del self._bid_cache[old]
        pending: dict[int, list] = {}  # hour -> [(forecaster, supply, demand)] for coupled forecasters
        for fid, f in self.fc.items():
            for t in range(hour, hour + f.period):
                if t in f.results:
                    continue
                supply, demand = self._books(fid, t)
                if scn.forecast_coupled[fid]:
                    pending.setdefault(t, []).append((fid, supply, demand))
                else:
                    f.results[t] = f.clearing.clear(supply, demand)
        order = {fid: i for i, fid in enumerate(scn.forecast_coupling_order)}
        for t in sorted(pending):  # MarketCoupling.forecastCoupledMarkets: one coupling per clearing time
            ts = self.t0 + 3600 * t
            requests = []
            for fid, supply, demand in sorted(pending[t], key=lambda x: order.get(x[0], len(order))):
                market = scn.markets[scn.forecast_market[fid]]
                book = TransmissionBook(market.zone, [TransmissionCapacity(z, s.value_earlier_equal(ts))
                                                      for z, s in market.transmission.items()])
                requests.append((fid, CouplingData(ts, demand, supply, book)))
            coupled = scn.coupling.clear(requests, write_results=False)
            for fid, _ in requests:
                self.fc[fid].results[t] = self.fc[fid].clearing.clear(coupled[fid].supply, coupled[fid].demand)
        for f in self.fc.values():  # removeOutdatedForecasts
            for t in [t for t in f.results if t < hour]:
                del f.results[t]

    def provide_sensitivities(self, hour: int):
        for sid, tr in self.storage.items():
            f = self.fc[self.scn.forecaster_of_storage[sid]]
            missing = tr.missing_forecast_hours(hour)
            tr.store_forecasts({x: f.sensitivity(x) for x in missing}, f.assessor.multiplier(sid))
        for f in self.fc.values():
            f.clear_before(hour)


def run(scn: CoupledScenario, verbose=True):
    t0 = epoch(scn.start)
    times = pd.date_range(scn.start, periods=scn.hours, freq="h")
    zone_rows, trader_rows, cap_rows, storage_rows, forecast_rows = [], [], [], [], []
    forecasting = CoupledForecasting(scn, t0) if scn.forecaster_specs else None
    storage = forecasting.storage if forecasting else {}
    wall = time.time()
    for h, t in enumerate(times):
        ts = t0 + 3600 * h

        if h > 0 and h % ACCOUNTING_HOURS == 0:  # monthly MPVAR premium update (block just ended)
            block_start = t0 + 3600 * (h - ACCOUNTING_HOURS)
            for op in scn.renewables:
                tr = scn.res_traders.get(scn.res_trader_of.get(op.agent_id))
                if isinstance(tr, RenewableTrader) and op.support_instrument == "MPVAR":
                    tracker = scn.trackers[scn.policy_of_trader[tr.agent_id]]
                    tr.last_premium[op.policy_set] = tr.policies[op.policy_set].calc_market_premium(
                        tracker.market_value(op.energy_carrier), block_start)
            for tr in scn.trackers.values():
                tr.reset()

        if forecasting is not None:
            forecasting.request_forecasts(h)      # T-26 .. T-16: forecast bids, forecast coupling, forecast clearing
            forecasting.provide_sensitivities(h)  # T-21 request, T-15 response
            for fid, f in forecasting.fc.items():
                price, traded = f.forecast_at(h)
                forecast_rows.append({"timestamp": t, "AgentId": fid, "price": price, "traded": traded})

        bids, yields_by_trader = collect_bids(scn, ts)
        offered = {tid: sum(b.energy_mwh for b in s) for tid, (s, d) in bids.items()}
        planned = {}
        for sid, tr in storage.items():           # T+0: storage bids (supply = discharge, demand = charge)
            charge, discharge, price = tr.prepare_bids(h)
            bids[sid] = ([Bid(discharge, price, float("nan"))], [Bid(charge, price, float("nan"))])
            offered[sid] = discharge - charge
            planned[sid] = (charge, discharge, price)

        for mid, market in scn.markets.items():
            market.digest_bids([(tid, *bids[tid]) for tid in sorted(bids) if scn.bids_to.get(tid) == mid])

        if scn.coupling is not None:
            requests = [(mid, scn.markets[mid].provide_transmission_and_bids(ts)) for mid in scn.coupling_order]
            coupled = scn.coupling.clear(requests)
            for c in scn.coupling.last_capacity_report:
                cap_rows.append({"timestamp": t, **c})
        else:
            coupled = {}
            for m in scn.markets.values():
                m.provide_transmission_and_bids(ts)

        all_awards = {}
        for mid, market in scn.markets.items():
            awards = market.clear_market(coupled.get(mid), scn.award_receivers[mid])
            all_awards.update(awards)
            zone_rows.append({"timestamp": t, "AgentId": mid, "zone": market.zone, **market.out,
                              "iterations": scn.coupling.balancer.iterations if scn.coupling else 0})
            for r, a in awards.items():
                trader_rows.append({"timestamp": t, "AgentId": r, "awarded_supply": a.supply_mwh,
                                    "awarded_demand": a.demand_mwh, "offered": offered.get(r, float("nan"))})
            for p, ex in scn.policy_exchange.items():
                if ex == mid:
                    y = {}
                    for tid in scn.policy_marketers[p]:
                        for c, v in yields_by_trader.get(tid, {}).items():
                            y[c] = y.get(c, 0.0) + v
                    scn.trackers[p].add_hour(market.out["price"], y)

        net_awards = {f: {} for f in (forecasting.fc if forecasting else {})}
        for sid, tr in storage.items():           # T+4 awards, T+6 NetAward
            a = all_awards[sid]
            charge, discharge = a.demand_mwh, a.supply_mwh
            tr.digest_award(h, charge, discharge)
            net_awards[scn.forecaster_of_storage[sid]][sid] = discharge - charge
            c, dsc, p = planned[sid]
            storage_rows.append({"timestamp": t, "AgentId": sid, "charge": charge, "discharge": discharge,
                                 "stored": tr.device.energy, "charge_price": p if c > 0 else 0.0,
                                 "discharge_price": p if dsc > 0 else 0.0, "multiplier": tr.multiplier,
                                 "price_prediction": tr.expected_price(h), "offered": dsc - c})
        for fid, awards in net_awards.items():
            forecasting.fc[fid].assessor.save_awards(awards)

        if verbose and h % 1000 == 0:
            print(f"  hour {h:5d}  {t:%Y-%m-%d %H:%M}  ({time.time() - wall:.1f}s)")
    return (pd.DataFrame(zone_rows), pd.DataFrame(trader_rows), pd.DataFrame(cap_rows),
            pd.DataFrame(storage_rows), pd.DataFrame(forecast_rows))


ZONE_COLS = {"price": "ElectricityPriceInEURperMWH", "traded": "AwardedEnergyInMWH", "cost": "DispatchSystemCostInEUR",
             "pre_price": "PreCouplingElectricityPriceInEURperMWH", "pre_traded": "PreCouplingTotalAwardedPowerInMW",
             "pre_cost": "PreCouplingDispatchSystemCostInEUR", "net_import": "AwardedNetEnergyFromImportInMWH",
             "net_export": "AwardedNetEnergyToExportInMWH"}


def compare(zones: pd.DataFrame, traders: pd.DataFrame, res: Path) -> None:
    j = pd.read_csv(res / "DayAheadMarketMultiZone.csv", sep=";", parse_dates=["TimeStep"])
    j = j.rename(columns={"TimeStep": "timestamp"})
    m = zones.merge(j, on=["timestamp", "AgentId"], how="inner")
    print(f"\nZones ({len(m)} zone-hours matched of {len(zones)} python / {len(j)} java)")
    for mid, g in m.groupby("AgentId"):
        print(f"  market {mid} (zone {g['zone'].iloc[0]}):")
        for py_col, jv_col in ZONE_COLS.items():
            d = (g[py_col] - g[jv_col]).abs()
            print(f"    {jv_col:42s} exact {(d < 1e-6).mean():6.1%}  MAE {d.mean():.6g}  max {d.max():.6g}")
        d = (g["price"] - g["ElectricityPriceInEURperMWH"]).abs()
        if (d >= 1e-6).any():
            first = g.loc[d >= 1e-6, "timestamp"].min()
            print(f"    first price divergence at {first}")

    print("\nTraders (awarded energy)")
    for f in ["ConventionalTrader", "DemandTrader", "ImportTrader", "NoSupportTrader", "RenewableTrader",
              "SystemOperatorTrader"]:
        p = res / f"{f}.csv"
        if not p.exists():
            continue
        jt = pd.read_csv(p, sep=";", parse_dates=["TimeStep"]).rename(columns={"TimeStep": "timestamp"})
        mt = traders.merge(jt, on=["timestamp", "AgentId"], how="inner")
        for tid, g in mt.groupby("AgentId"):
            py = g["awarded_demand"] if f == "DemandTrader" else g["awarded_supply"]
            d = (py - g["AwardedEnergyInMWH"]).abs()
            line = f"  {f:20s} {tid:7d}: awarded exact {(d < 1e-6).mean():6.1%}  max |diff| {d.max():.6g}"
            if f != "DemandTrader":
                do = (g["offered"] - g["OfferedEnergyInMWH"]).abs()
                line += f"   offered max |diff| {do.max():.6g}"
            print(line + f"   ({len(g)} h)")


STORAGE_COLS = [("charge", "AwardedChargeEnergyInMWH"), ("discharge", "AwardedDischargeEnergyInMWH"),
                ("stored", "StoredEnergyInMWH"), ("charge_price", "OfferedChargePriceInEURperMWH"),
                ("discharge_price", "OfferedDischargePriceInEURperMWH"), ("multiplier", "DispatchMultiplier"),
                ("price_prediction", "ElectricityPricePredictionInEURperMWH"), ("offered", "OfferedEnergyInMWH")]


def compare_storage(storage: pd.DataFrame, forecasts: pd.DataFrame, res: Path) -> None:
    """Hour-by-hour comparison of storage agents and SensitivityForecasters with the Java output."""
    if len(forecasts) and (res / "SensitivityForecaster.csv").exists():
        jf = pd.read_csv(res / "SensitivityForecaster.csv", sep=";", parse_dates=["TimeStep"]).rename(
            columns={"TimeStep": "timestamp"})
        m = forecasts.merge(jf, on=["timestamp", "AgentId"], how="inner")
        print("\nSensitivityForecasters (forecast clearing of the next hour, coupled)")
        for fid, g in m.groupby("AgentId"):
            for py_col, jv_col in (("price", "ElectricityPriceForecastInEURperMWH"), ("traded", "AwardedEnergyForecastInMWH")):
                d = (g[py_col] - g[jv_col]).abs()
                print(f"  forecaster {fid:4d} {jv_col:38s} exact {(d < 1e-6).mean():6.1%}  max {d.max():.6g}  ({len(g)} h)")
    if not len(storage) or not (res / "GenericFlexibilityTrader.csv").exists():
        return
    jg = pd.read_csv(res / "GenericFlexibilityTrader.csv", sep=";", parse_dates=["TimeStep"]).rename(
        columns={"TimeStep": "timestamp"})
    m = storage.merge(jg, on=["timestamp", "AgentId"], how="inner", suffixes=("", "_j"))
    print("\nStorage agents (GenericFlexibilityTrader): share of hours exact (|diff| < 1e-6, multiplier 1e-9), max |diff|")
    for sid, g in m.groupby("AgentId"):
        parts, first = [], []
        for py_col, jv_col in STORAGE_COLS:
            tol = 1e-9 if py_col == "multiplier" else 1e-6
            d = (g[py_col] - g[jv_col]).abs()
            parts.append(f"{py_col} {(d < tol).mean():6.1%}/{d.max():.3g}")
            if (d >= tol).any():
                first.append((g.loc[d >= tol, "timestamp"].min(), py_col))
        print(f"  {sid:4d} ({len(g)} h): " + "  ".join(parts) + (f"   first diverging: {min(first)}" if first else ""))


if __name__ == "__main__":
    scn_dir = Path(sys.argv[1] if len(sys.argv) > 1 else "examples/demo/SimpleCoupled")
    res_dir = Path(sys.argv[2] if len(sys.argv) > 2 else "results/SimpleCoupled")
    start = time.time()
    scn = CoupledScenario(scn_dir)
    zones, traders, caps, storage, forecasts = run(scn)
    print(f"replayed {scn.hours} h x {len(scn.markets)} zones in {time.time() - start:.1f}s")
    out = Path("results/pyamiris") / scn_dir.name
    out.mkdir(parents=True, exist_ok=True)
    zones.to_csv(out / "zones_hourly.csv", index=False)
    traders.to_csv(out / "traders_hourly.csv", index=False)
    caps.to_csv(out / "transfer_capacity_hourly.csv", index=False)
    if len(storage):
        storage.to_csv(out / "storage_hourly.csv", index=False)
        forecasts.to_csv(out / "forecast_hourly.csv", index=False)
    if (res_dir / "DayAheadMarketMultiZone.csv").exists():
        compare(zones, traders, res_dir)
        compare_storage(storage, forecasts, res_dir)
    print(f"\nWrote {out}")
