"""
Compare an endogenous-storage replay with the Java run, hour by hour.

    python pyamiris/validate_storage.py [hours] [scenarios/Germany2025] [results/Germany2025]
"""

import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

from replay import load_scenario, run

hours = int(sys.argv[1]) if len(sys.argv) > 1 else None
scn_dir = Path(sys.argv[2] if len(sys.argv) > 2 else "scenarios/Germany2025")
res_dir = Path(sys.argv[3] if len(sys.argv) > 3 else "results/Germany2025")

t = time.time()
py = run(load_scenario(scn_dir, res_dir), storage="endogenous", hours=hours)
runtime = time.time() - t
out_dir = Path("results/pyamiris") / scn_dir.name
out_dir.mkdir(parents=True, exist_ok=True)
py.to_csv(out_dir / "replay_storage_hourly.csv")


def read(name):
    return pd.read_csv(res_dir / name, sep=";", parse_dates=["TimeStep"])


def stats(a, b, tol=1e-6):
    d = (np.asarray(a, float) - np.asarray(b, float))
    ok = np.abs(d) < tol
    return f"exact {ok.mean():7.2%}  MAE {np.nanmean(np.abs(d)):10.4f}  max {np.nanmax(np.abs(d)):10.3f}"


def first_bad(index, a, b, tol=1e-6):
    d = np.abs(np.asarray(a, float) - np.asarray(b, float))
    bad = np.where(~(d < tol))[0]
    return index[bad[0]] if len(bad) else None


idx = py.index
m = read("DayAheadMarketSingleZone.csv").set_index("TimeStep").reindex(idx)
print(f"\nRuntime {runtime:.0f} s for {len(idx)} hours")
print(f"Price           {stats(py['price'], m['ElectricityPriceInEURperMWH'])}  first diff {first_bad(idx, py['price'], m['ElectricityPriceInEURperMWH'])}")
print(f"  mean price python {py['price'].mean():.3f}  amiris {m['ElectricityPriceInEURperMWH'].mean():.3f}")

f = read("SensitivityForecaster.csv").set_index("TimeStep").reindex(idx)
print(f"Forecast price  {stats(py['forecast_price'], f['ElectricityPriceForecastInEURperMWH'])}  first diff {first_bad(idx, py['forecast_price'], f['ElectricityPriceForecastInEURperMWH'])}")
print(f"Forecast traded {stats(py['forecast_traded'], f['AwardedEnergyForecastInMWH'])}")

g = read("GenericFlexibilityTrader.csv")
cols = [("charge", "AwardedChargeEnergyInMWH"), ("discharge", "AwardedDischargeEnergyInMWH"),
        ("stored", "StoredEnergyInMWH"), ("charge_price", "OfferedChargePriceInEURperMWH"),
        ("discharge_price", "OfferedDischargePriceInEURperMWH"), ("multiplier", "DispatchMultiplier"),
        ("price_prediction", "ElectricityPricePredictionInEURperMWH")]
print("\nStorage agents: share of hours exact (|diff| < 1e-6); first diverging hour")
for aid, ga in g.groupby("AgentId"):
    ga = ga.set_index("TimeStep").reindex(idx)
    line = [f"{aid}"]
    firsts = []
    for short, col in cols:
        a, b = py[f"s{aid}_{short}"], ga[col]
        tol = 1e-6 if short != "multiplier" else 1e-9
        d = np.abs(a.to_numpy(float) - b.to_numpy(float))
        line.append(f"{short} {(d < tol).mean():6.1%}")
        fb = first_bad(idx, a, b, tol)
        if fb is not None:
            firsts.append((fb, short))
    energy_py = (py[f"s{aid}_discharge"] - py[f"s{aid}_charge"]).abs().sum()
    energy_am = (ga["AwardedDischargeEnergyInMWH"] - ga["AwardedChargeEnergyInMWH"]).abs().sum()
    line.append(f"|net| GWh py {energy_py / 1e3:8.1f} amiris {energy_am / 1e3:8.1f}")
    print("  " + "  ".join(line) + (f"  first {min(firsts)}" if firsts else ""))
