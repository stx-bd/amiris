"""
Builds small synthetic AMIRIS scenarios (single zone) that exercise features not covered by the DLR
examples. All inputs are generated here from seeded random numbers (no licensed price data).

    python pyamiris/make_test_scenarios.py          # writes scenarios/Test*/

Scenarios
    TestSupport      renewable support instruments MPVAR/MPFIX/CFD/CP/FINANCIAL_CFD, two RenewableTraders
                     (PREVIOUS_MONTH and FROM_FILE market value forecasts) and a FIT system-operator trader
    TestSupportFc    same with a SensitivityForecaster (ForecastPeriodInHours 240): premium visibility lag
    TestIndividual   IndividualPlantBuilder fleets (activation/deactivation, overrides, equal efficiencies)
    TestBiogasPpa    Biogas CONTINUOUS / DAY_NIGHT / FROM_FILE and a VariableRenewableOperatorPpa
"""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "examples" / "demo" / "Simple" / "schema.yaml"
START = pd.Timestamp("2025-01-01")
FMT = "%Y-%m-%d_%H:%M:%S"


def hourly_index(hours):
    return pd.date_range(START, periods=hours, freq="h")


def write_series(path: Path, idx, values):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for t, v in zip(idx, values):
            f.write(f"{t.strftime(FMT)};{float(v):.6f}\n")


def write_steps(path: Path, points):
    """points: [(day offset, value)] -> series with one row per point."""
    idx = [START + pd.Timedelta(days=d) for d, _ in points]
    write_series(path, idx, [v for _, v in points])


def smooth(x, n):
    k = np.ones(n) / n
    return np.convolve(np.pad(x, (n, n), mode="edge"), k, mode="same")[n:-n]


def synthetic_inputs(ts_dir: Path, hours: int, seed: int = 7, load_scale: float = 1.0):
    rs = np.random.RandomState(seed)
    idx = hourly_index(hours)
    h = np.arange(hours)
    hod = h % 24
    load = 36000 + 9000 * np.sin((hod - 9) / 24 * 2 * np.pi) + 2500 * np.sin(h / 168 * 2 * np.pi) + 1200 * rs.randn(hours)
    write_series(ts_dir / "load.csv", idx, np.round(load * load_scale))
    pv = np.clip(np.sin((hod - 6) / 12 * np.pi), 0, None) * (0.45 + 0.25 * smooth(rs.rand(hours), 30))
    pv2 = np.clip(np.sin((hod - 6) / 12 * np.pi), 0, None) * (0.4 + 0.3 * smooth(rs.rand(hours), 40))
    write_series(ts_dir / "pv_a.csv", idx, np.round(pv, 5))
    write_series(ts_dir / "pv_b.csv", idx, np.round(pv2, 5))
    for name, s in (("wind_a", 1), ("wind_b", 2)):
        w = np.clip(0.15 + 0.7 * smooth(rs.rand(hours) ** 2, 12 + 6 * s) * 2.2, 0.0, 0.95)
        write_series(ts_dir / f"{name}.csv", idx, np.round(w, 5))
    ror = np.clip(0.45 + 0.15 * smooth(rs.randn(hours), 80), 0.05, 0.9)
    write_series(ts_dir / "ror.csv", idx, np.round(ror, 5))
    # fuel / CO2 price points (linear / step interpolation in the models)
    days = np.arange(0, hours // 24 + 1, 7)
    write_series(ts_dir / "coal_price.csv", [START + pd.Timedelta(days=int(d)) for d in days],
                 np.round(12 + 2 * np.sin(days / 20.0) + rs.rand(len(days)), 3))
    write_series(ts_dir / "gas_price.csv", [START + pd.Timedelta(days=int(d)) for d in days],
                 np.round(38 + 6 * np.sin(days / 15.0) + 2 * rs.rand(len(days)), 3))
    write_steps(ts_dir / "co2_price.csv", [(0, 65.0), (40, 72.5), (95, 69.0)])
    write_steps(ts_dir / "coal_outage.csv", [(0, 0.05), (50, 0.12), (80, 0.07)])
    write_steps(ts_dir / "gas_outage.csv", [(0, 0.04), (70, 0.09)])
    write_steps(ts_dir / "coal_mustrun.csv", [(0, 0.25), (60, 0.1)])


# --------------------------------------------------------------------- YAML helpers
def y(obj, ind=0):
    """tiny YAML writer for nested dict / list / scalar structures (block style)."""
    pad = "  " * ind
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and v:
                out.append(f"{pad}{k}:")
                out.append(y(v, ind + 1))
            else:
                out.append(f"{pad}{k}: {scalar(v)}")
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                lines = y(item, ind + 1).split("\n")
                lines[0] = f"{pad}- " + lines[0].lstrip()
                out.append("\n".join(lines))
            else:
                out.append(f"{pad}- {scalar(item)}")
    return "\n".join(out)


def scalar(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return f'"{v}"' if (v.startswith("./") or ":" in v or v[:1].isdigit()) else v
    return repr(v) if isinstance(v, float) else str(v)


def contract(sender, receiver, product, first, every):
    return {"SenderId": sender, "ReceiverId": receiver, "ProductName": product,
            "FirstDeliveryTime": first, "Every": every}


def write_scenario(name: str, hours: int, agents: list, contracts: list):
    d = ROOT / "scenarios" / name
    (d / "agents").mkdir(parents=True, exist_ok=True)
    (d / "contracts").mkdir(parents=True, exist_ok=True)
    (d / "agents" / "agents.yaml").write_text("Agents:\n" + y(agents, 1) + "\n")
    (d / "contracts" / "contracts.yaml").write_text("Contracts:\n" + y(contracts, 1) + "\n")
    shutil.copy(SCHEMA, d / "schema.yaml")
    days, rem = divmod(hours, 24)
    assert rem == 0
    (d / "scenario.yaml").write_text(f'''Metadata:
  runId: "{name}"
  description: "Synthetic test scenario generated by pyamiris/make_test_scenarios.py"

Schema: !include "schema.yaml"

GeneralProperties:
  StartTime: 2025-01-01_00:00:00
  Duration: {days} days
  Offset: 2 minutes
  RandomSeed: 1

Agents: !include ["agents/*.yaml", "Agents"]

Contracts: !include ["contracts/*.yaml", "Contracts"]

StringSets:
  FuelType:
    Values: [HARD_COAL, NATURAL_GAS, LIGNITE, OTHER]
  PolicySet:
    Values: SETS
'''.replace("SETS", "[" + ", ".join(sorted({a["Attributes"]["PolicySet"] for a in agents if "PolicySet" in a.get("Attributes", {})}
                                          | {s["PolicySet"] for a in agents if a["Type"] == "SupportPolicy" for s in a["Attributes"]["SetSupportData"]})) + "]"))


# ---------------------------------------------------------------- common agents/contracts
def market_agents(gas=True):
    ag = [
        {"Type": "DayAheadMarketSingleZone", "Id": 1,
         "Attributes": {"Clearing": {"DistributionMethod": "SAME_SHARES"}, "GateClosureInfoOffsetInSeconds": 31}},
        {"Type": "CarbonMarket", "Id": 3, "Attributes": {"OperationMode": "FIXED", "Co2Prices": "./timeseries/co2_price.csv"}},
        {"Type": "FuelsMarket", "Id": 4, "Attributes": {"FuelPrices": [
            {"FuelType": "HARD_COAL", "Price": "./timeseries/coal_price.csv", "ConversionFactor": 1.0},
            {"FuelType": "NATURAL_GAS", "Price": "./timeseries/gas_price.csv", "ConversionFactor": 1.0},
            {"FuelType": "LIGNITE", "Price": 5.0, "ConversionFactor": 1.0}]}},
        {"Type": "DemandTrader", "Id": 100,
         "Attributes": {"Loads": [{"ValueOfLostLoad": 3000.0, "DemandSeries": "./timeseries/load.csv"}]}},
    ]
    return ag


def conv_chain(triples, forecaster=None):
    """contracts for (builder, operator, trader) chains of conventional plants."""
    ct = []
    for b, o, t in triples:
        ct.append(contract(b, o, "PowerPlantPortfolio", -60, "1 year"))
        ct += [contract(1, t, "GateClosureInfo", -30, "1 hour"), contract(t, o, "GateClosureForward", -9, "1 hour"),
               contract(o, 4, "FuelPriceRequest", -3, "1 hour"), contract(o, 3, "Co2PriceRequest", -3, "1 hour"),
               contract(4, o, "FuelPrice", -2, "1 hour"), contract(3, o, "Co2Price", -2, "1 hour"),
               contract(o, t, "MarginalCost", -1, "1 hour"), contract(t, 1, "Bids", 0, "1 hour"),
               contract(1, t, "Awards", 4, "1 hour"), contract(t, o, "DispatchAssignment", 5, "1 hour"),
               contract(t, o, "Payout", 6, "1 hour")]
        if forecaster:
            ct += [contract(forecaster, t, "ForecastRequest", -26, "1 hour"),
                   contract(t, o, "ForecastRequestForward", -25, "1 hour"),
                   contract(o, 4, "FuelPriceForecastRequest", -24, "1 hour"),
                   contract(o, 3, "Co2PriceForecastRequest", -24, "1 hour"),
                   contract(4, o, "FuelPriceForecast", -23, "1 hour"), contract(3, o, "Co2PriceForecast", -23, "1 hour"),
                   contract(o, t, "MarginalCostForecast", -22, "1 hour"), contract(t, forecaster, "BidsForecast", -21, "1 hour")]
    return ct


def demand_contracts(forecaster=None):
    c = [contract(1, 100, "GateClosureInfo", -30, "1 hour"), contract(100, 1, "Bids", 0, "1 hour"),
         contract(1, 100, "Awards", 4, "1 hour")]
    if forecaster:
        c += [contract(forecaster, 100, "ForecastRequest", -26, "1 hour"),
              contract(100, forecaster, "BidsForecast", -21, "1 hour")]
    return c


def marketer_contracts(marketer, operators, with_policy=True, forecaster=None):
    c = [contract(operators, marketer, "SetRegistration", -37, "1 year"),
         contract(1, marketer, "GateClosureInfo", -30, "1 hour"),
         contract(marketer, operators, "GateClosureForward", -9, "1 hour"),
         contract(operators, marketer, "MarginalCost", -1, "1 hour"),
         contract(marketer, 1, "Bids", 0, "1 hour"),
         contract(1, marketer, "Awards", 4, "1 hour"),
         contract(marketer, operators, "DispatchAssignment", 5, "1 hour"),
         contract(marketer, operators, "Payout", 2626204, "1 month")]
    if forecaster:
        c += [contract(forecaster, marketer, "ForecastRequest", -26, "1 hour"),
              contract(marketer, operators, "ForecastRequestForward", -25, "1 hour"),
              contract(operators, marketer, "MarginalCostForecast", -22, "1 hour"),
              contract(marketer, forecaster, "BidsForecast", -21, "1 hour")]
    if with_policy:
        c += [contract(marketer, 90, "SupportInfoRequest", -35, "1 year"),
              contract(90, marketer, "SupportInfo", -33, "1 year"),
              contract(marketer, 90, "YieldPotential", 1, "1 hour"),
              contract(marketer, 90, "SupportPayoutRequest", 2626200, "1 month"),
              contract(90, marketer, "SupportPayout", 2626202, "1 month")]
    return c


def policy_contracts():
    return [contract(1, 90, "Awards", 4, "1 hour"), contract(90, 90, "MarketValueCalculation", 2626204, "1 month")]


def predefined(builder_id, fuel, co2, outage, opex, cycling, eff_min, eff_max, block, power, must_run=None):
    proto = {"FuelType": fuel, "SpecificCo2EmissionsInTperMWH": co2, "OutageFactor": outage,
             "OpexVarInEURperMWH": opex, "CyclingCostInEURperMW": cycling}
    if must_run:
        proto["MustRunFactor"] = must_run
    return {"Type": "PredefinedPlantBuilder", "Id": builder_id, "Attributes": {
        "PortfolioBuildingOffsetInSeconds": 60, "Prototype": proto,
        "Efficiency": {"Minimal": eff_min, "Maximal": eff_max}, "BlockSizeInMW": block, "InstalledPowerInMW": power}}


def conv_trader(i, lo, hi):
    return {"Type": "ConventionalTrader", "Id": i, "Attributes": {"MinimumMarkup": lo, "MaximumMarkup": hi}}


def op(type_, i, pset, carrier, instr, mw, opex, **extra):
    at = {"PolicySet": pset, "EnergyCarrier": carrier, "InstalledPowerInMW": mw, "OpexVarInEURperMWH": opex}
    if instr:
        at["SupportInstrument"] = instr
    at.update(extra)
    return {"Type": type_, "Id": i, "Attributes": at}


# ------------------------------------------------------------------------- TestSupport
def build_support(name="TestSupport", forecast_hours=None):
    """forecast_hours: add a SensitivityForecaster with this ForecastPeriodInHours (bids are then
    prepared that many hours ahead, which delays the visibility of PREVIOUS_MONTH premia)."""
    hours = 150 * 24
    fc = 6 if forecast_hours else None
    ts = ROOT / "scenarios" / name / "timeseries"
    synthetic_inputs(ts, hours, seed=11, load_scale=0.72)
    # time-varying support parameters (steps inside accounting blocks, also exactly on block borders)
    write_steps(ts / "lcoe_wind.csv", [(0, 82.0), (31, 110.0), (60.5, 95.0), (91, 125.0)])
    write_steps(ts / "lcoe_wind_b.csv", [(0, 70.0), (45, 88.0), (91.25, 93.0)])
    write_steps(ts / "lcoe_pv.csv", [(0, 100.0), (30.4167, 74.0), (61, 90.0), (92, 66.0)])
    write_steps(ts / "premium_fix.csv", [(0, 18.0), (20, 24.0), (30.4167, 31.0), (75, 12.0)])
    write_steps(ts / "premium_cap.csv", [(0, 40000.0), (30.4167, 52000.0), (61, 35000.0)])
    write_steps(ts / "premium_fin.csv", [(0, 30000.0), (61, 44000.0)])
    write_steps(ts / "mv_pv.csv", [(0, 70.0), (10, 78.0), (35, 66.0), (70, 85.0), (100, 74.0)])
    write_steps(ts / "mv_wind.csv", [(0, 64.0), (15, 71.0), (50, 90.0), (90, 58.0)])
    wind = {"YieldProfile": "./timeseries/wind_a.csv"}
    ag = market_agents() + [
        predefined(2001, "HARD_COAL", 0.34, "./timeseries/coal_outage.csv", 3.0, 20.0, 0.36, 0.46, 500.0, 16000.0,
                   "./timeseries/coal_mustrun.csv"),
        predefined(2002, "NATURAL_GAS", 0.202, "./timeseries/gas_outage.csv", 1.2, 30.0, 0.35, 0.58, 400.0, 14000.0),
        {"Type": "ConventionalPlantOperator", "Id": 501}, {"Type": "ConventionalPlantOperator", "Id": 502},
        conv_trader(1001, 0.0, 3.0), conv_trader(1002, 0.0, 6.0),
        {"Type": "RenewableTrader", "Id": 11, "Attributes": {"ShareOfRevenues": 0.1}},
        {"Type": "RenewableTrader", "Id": 14, "Attributes": {
            "ShareOfRevenues": 0.0, "MarketValueForecastMethod": "FROM_FILE",
            "MarketValueForecasts": [{"EnergyCarrier": "PV", "Forecast": "./timeseries/mv_pv.csv"},
                                     {"EnergyCarrier": "WindOn", "Forecast": "./timeseries/mv_wind.csv"}]}},
        {"Type": "SystemOperatorTrader", "Id": 13},
        *([{"Type": "SensitivityForecaster", "Id": 6, "Attributes": {
            "Clearing": {"DistributionMethod": "SAME_SHARES"}, "ForecastPeriodInHours": forecast_hours}}] if fc else []),
        {"Type": "SupportPolicy", "Id": 90, "Attributes": {"SetSupportData": [
            {"PolicySet": "MpvarWind", "MPVAR": {"Lcoe": "./timeseries/lcoe_wind.csv"}},
            {"PolicySet": "MpfixPv", "MPFIX": {"Premium": "./timeseries/premium_fix.csv"}},
            {"PolicySet": "MpfixPvNoNeg", "MPFIX": {"Premium": 25.0, "IsEligibleAtNegativePrices": 0}},
            {"PolicySet": "CfdWind", "CFD": {"Lcoe": "./timeseries/lcoe_wind_b.csv"}},
            {"PolicySet": "CfdPvNoNeg", "CFD": {"Lcoe": "./timeseries/lcoe_pv.csv", "IsEligibleAtNegativePrices": 0}},
            {"PolicySet": "CpRor", "CP": {"Premium": "./timeseries/premium_cap.csv"}},
            {"PolicySet": "FinCfdPv", "FINANCIAL_CFD": {"Premium": "./timeseries/premium_fin.csv",
                                                       "ReferenceYieldProfile": "./timeseries/pv_a.csv"}},
            {"PolicySet": "MpvarWindFile", "MPVAR": {"Lcoe": "./timeseries/lcoe_wind.csv"}},
            {"PolicySet": "CfdPvFile", "CFD": {"Lcoe": "./timeseries/lcoe_pv.csv"}},
            {"PolicySet": "MpvarPvFileNoNeg", "MPVAR": {"Lcoe": 77.0, "IsEligibleAtNegativePrices": 0}},
            {"PolicySet": "MpfixWindFile", "MPFIX": {"Premium": "./timeseries/premium_fix.csv"}},
            {"PolicySet": "PvFit", "FIT": {"TsFit": 100.0}}, {"PolicySet": "WindFit", "FIT": {"TsFit": 90.0}}]}},
        # --- trader 11, PREVIOUS_MONTH
        op("VariableRenewableOperator", 20, "MpvarWind", "WindOn", "MPVAR", 6000.0, 1.5, **wind),
        op("VariableRenewableOperator", 21, "MpvarWind", "WindOn", "MPVAR", 3000.0, 1.5, YieldProfile="./timeseries/wind_b.csv"),
        op("VariableRenewableOperator", 22, "MpfixPv", "PV", "MPFIX", 8000.0, 0.0, YieldProfile="./timeseries/pv_a.csv"),
        op("VariableRenewableOperator", 23, "MpfixPvNoNeg", "PV", "MPFIX", 4000.0, 2.0, YieldProfile="./timeseries/pv_b.csv"),
        op("VariableRenewableOperator", 24, "CfdWind", "WindOn", "CFD", 5000.0, 0.5, YieldProfile="./timeseries/wind_b.csv"),
        op("VariableRenewableOperator", 25, "CfdPvNoNeg", "PV", "CFD", 5000.0, 1.0, YieldProfile="./timeseries/pv_b.csv"),
        op("VariableRenewableOperator", 26, "CpRor", "RunOfRiver", "CP", 3000.0, 2.0, YieldProfile="./timeseries/ror.csv"),
        op("VariableRenewableOperator", 27, "FinCfdPv", "PV", "FINANCIAL_CFD", 6000.0, 0.5, YieldProfile="./timeseries/pv_a.csv"),
        # --- trader 14, FROM_FILE (MPVAR / CFD)
        op("VariableRenewableOperator", 30, "MpvarWindFile", "WindOn", "MPVAR", 4000.0, 1.0, YieldProfile="./timeseries/wind_a.csv"),
        op("VariableRenewableOperator", 31, "CfdPvFile", "PV", "CFD", 5000.0, 0.0, YieldProfile="./timeseries/pv_a.csv"),
        op("VariableRenewableOperator", 32, "MpvarPvFileNoNeg", "PV", "MPVAR", 3000.0, 1.0, YieldProfile="./timeseries/pv_b.csv"),
        op("VariableRenewableOperator", 33, "MpfixWindFile", "WindOn", "MPFIX", 2500.0, 1.0, YieldProfile="./timeseries/wind_b.csv"),
        # --- FIT
        op("VariableRenewableOperator", 40, "PvFit", "PV", "FIT", 12000.0, 0.0, YieldProfile="./timeseries/pv_b.csv"),
        op("VariableRenewableOperator", 41, "WindFit", "WindOn", "FIT", 3000.0, 0.0, YieldProfile="./timeseries/wind_a.csv"),
    ]
    ct = conv_chain([(2001, 501, 1001), (2002, 502, 1002)], fc)
    ct += demand_contracts(fc) + policy_contracts()
    if fc:
        ct.append(contract(1, fc, "GateClosureInfo", -30, "1 hour"))
    ct += marketer_contracts(11, [20, 21, 22, 23, 24, 25, 26, 27], forecaster=fc)
    ct += marketer_contracts(14, [30, 31, 32, 33], forecaster=fc)
    ct += marketer_contracts(13, [40, 41], forecaster=fc)
    write_scenario(name, hours, ag, ct)


# ---------------------------------------------------------------------- TestIndividual
def build_individual():
    hours = 120 * 24
    ts = ROOT / "scenarios" / "TestIndividual" / "timeseries"
    synthetic_inputs(ts, hours, seed=23, load_scale=0.36)
    write_steps(ts / "gas_outage_b.csv", [(0, 0.02), (40, 0.30), (41, 0.02)])
    proto = lambda fuel, co2, outage, opex, mr=None: {
        "FuelType": fuel, "SpecificCo2EmissionsInTperMWH": co2, "OutageFactor": outage, "OpexVarInEURperMWH": opex,
        "CyclingCostInEURperMW": 25.0, **({"MustRunFactor": mr} if mr else {})}
    coal_plants = [
        {"Efficiency": 0.38, "NetCapacityInMW": 800.0},
        {"Efficiency": 0.41, "NetCapacityInMW": 600.0, "Id": "B"},
        {"Efficiency": 0.41, "NetCapacityInMW": 500.0},                                      # equal efficiency
        {"Efficiency": 0.44, "NetCapacityInMW": 700.0, "ActivationTime": "2025-02-15_00:00:00"},
        {"Efficiency": 0.36, "NetCapacityInMW": 900.0, "DeactivationTime": "2025-03-20_00:00:00"},
        {"Efficiency": 0.45, "NetCapacityInMW": 400.0, "Override": {
            "OpexVarInEURperMWH": 3.5, "OutageFactor": 0.15, "MustRunFactor": 0.5}},
        {"Efficiency": 0.38, "NetCapacityInMW": 300.0},                                      # equal to the first
        {"Efficiency": 0.43, "NetCapacityInMW": 650.0, "ActivationTime": "2025-01-20_12:00:00",
         "DeactivationTime": "2025-04-10_00:00:00"},
        {"Efficiency": 0.41, "NetCapacityInMW": 250.0, "Override": {"MustRunFactor": "./timeseries/coal_mustrun.csv"}},
    ]
    gas_plants = [{"Efficiency": e, "NetCapacityInMW": c} for e, c in
                  [(0.36, 450.0), (0.52, 380.0), (0.55, 420.0), (0.40, 300.0), (0.52, 200.0), (0.58, 500.0),
                   (0.33, 350.0), (0.36, 275.0)]]
    gas_plants[1]["Override"] = {"OutageFactor": "./timeseries/gas_outage_b.csv"}
    gas_plants[4]["ActivationTime"] = "2025-03-01_00:00:00"
    gas_plants[3]["Override"] = {"OpexVarInEURperMWH": 6.0, "CyclingCostInEURperMW": 10.0}
    ag = market_agents() + [
        {"Type": "IndividualPlantBuilder", "Id": 2001, "Attributes": {
            "PortfolioBuildingOffsetInSeconds": 60, "Prototype": proto("HARD_COAL", 0.34, "./timeseries/coal_outage.csv", 3.0, 0.15),
            "Plants": coal_plants}},
        {"Type": "IndividualPlantBuilder", "Id": 2002, "Attributes": {
            "PortfolioBuildingOffsetInSeconds": 60, "Prototype": proto("NATURAL_GAS", 0.202, "./timeseries/gas_outage.csv", 1.2),
            "Plants": gas_plants}},
        predefined(2003, "LIGNITE", 0.4, 0.03, 4.0, 20.0, 0.37, 0.37, 700.0, 7350.0, 0.6),  # equal efficiencies: tie order
        {"Type": "ConventionalPlantOperator", "Id": 501}, {"Type": "ConventionalPlantOperator", "Id": 502},
        {"Type": "ConventionalPlantOperator", "Id": 503},
        conv_trader(1001, 0.0, 4.0), conv_trader(1002, -1.0, 7.0), conv_trader(1003, 0.0, 4.0),
        {"Type": "SystemOperatorTrader", "Id": 13},
        {"Type": "SupportPolicy", "Id": 90, "Attributes": {"SetSupportData": [
            {"PolicySet": "PvFit", "FIT": {"TsFit": 100.0}}, {"PolicySet": "WindFit", "FIT": {"TsFit": 90.0}}]}},
        op("VariableRenewableOperator", 40, "PvFit", "PV", "FIT", 8000.0, 0.0, YieldProfile="./timeseries/pv_a.csv"),
        op("VariableRenewableOperator", 41, "WindFit", "WindOn", "FIT", 4000.0, 0.0, YieldProfile="./timeseries/wind_a.csv"),
    ]
    ct = conv_chain([(2001, 501, 1001), (2002, 502, 1002), (2003, 503, 1003)])
    ct += demand_contracts() + policy_contracts()
    ct += marketer_contracts(13, [40, 41])
    write_scenario("TestIndividual", hours, ag, ct)


# --------------------------------------------------------------------- TestBiogasPpa
def build_biogas_ppa():
    hours = 60 * 24
    ts = ROOT / "scenarios" / "TestBiogasPpa" / "timeseries"
    synthetic_inputs(ts, hours, seed=31, load_scale=0.8)
    rs = np.random.RandomState(5)
    write_series(ts / "biogas_dispatch.csv", hourly_index(hours), np.round(0.55 + 0.3 * smooth(rs.rand(hours), 24), 5))
    write_steps(ts / "ppa_price.csv", [(0, 61.0), (20, 55.5), (45, 70.25)])
    ag = market_agents() + [
        predefined(2001, "HARD_COAL", 0.34, "./timeseries/coal_outage.csv", 3.0, 20.0, 0.36, 0.46, 500.0, 17000.0),
        predefined(2002, "NATURAL_GAS", 0.202, "./timeseries/gas_outage.csv", 1.2, 30.0, 0.35, 0.58, 400.0, 14000.0),
        {"Type": "ConventionalPlantOperator", "Id": 501}, {"Type": "ConventionalPlantOperator", "Id": 502},
        conv_trader(1001, 0.0, 3.0), conv_trader(1002, 0.0, 6.0),
        {"Type": "SystemOperatorTrader", "Id": 13},
        {"Type": "SupportPolicy", "Id": 90, "Attributes": {"SetSupportData": [
            {"PolicySet": "PvFit", "FIT": {"TsFit": 100.0}}, {"PolicySet": "BiogasFit", "FIT": {"TsFit": 150.0}},
            {"PolicySet": "PpaWind", "FIT": {"TsFit": 60.0}}]}},
        op("VariableRenewableOperator", 40, "PvFit", "PV", "FIT", 14000.0, 0.0, YieldProfile="./timeseries/pv_a.csv"),
        op("Biogas", 50, "BiogasFit", "Biogas", "FIT", 2500.0, 55.0, OperationMode="CONTINUOUS", FullLoadHoursPerYear=7000.0),
        op("Biogas", 51, "BiogasFit", "Biogas", "FIT", 3300.0, 62.0, OperationMode="DAY_NIGHT", FullLoadHoursPerYear=6000.0),
        op("Biogas", 52, "BiogasFit", "Biogas", "FIT", 2000.0, 48.0, OperationMode="FROM_FILE",
           DispatchTimeSeries="./timeseries/biogas_dispatch.csv"),
        op("VariableRenewableOperatorPpa", 60, "PpaWind", "WindOn", "FIT", 7000.0, 2.5, YieldProfile="./timeseries/wind_a.csv",
           PpaPriceInEURperMWH="./timeseries/ppa_price.csv"),
    ]
    ct = conv_chain([(2001, 501, 1001), (2002, 502, 1002)])
    ct += demand_contracts() + policy_contracts()
    ct += marketer_contracts(13, [40, 50, 51, 52, 60])
    ct += [contract(60, 13, "PotentialLogging", 7, "1 hour")]
    write_scenario("TestBiogasPpa", hours, ag, ct)


if __name__ == "__main__":
    build_support()
    build_support("TestSupportFc", forecast_hours=240)
    build_individual()
    build_biogas_ppa()
    print("written: scenarios/TestSupport, TestIndividual, TestBiogasPpa")
