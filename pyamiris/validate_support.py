"""
Hour-by-hour comparison of the Python replay with the Java run for the synthetic test scenarios
built by make_test_scenarios.py (support instruments, individual plants, biogas, PPA operator).

    python pyamiris/make_test_scenarios.py
    amiris run ... -s scenarios/TestSupport/scenario.yaml -o results/TestSupport   (see README)
    set PYTHONPATH=pyamiris
    python pyamiris/validate_support.py TestSupport [TestIndividual TestBiogasPpa]

Compared per hour: market price and traded energy, conventional traders' offered / awarded energy,
renewable marketers' offered / awarded energy and true potential, every plant operator's offered and
awarded energy; at accounting period ends the support payments, refunds, market revenues and each
operator's ReceivedMoney / ReceivedSupport. Exact = |diff| < 1e-6 (payouts: relative 1e-9).
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

from replay import load_scenario, run

ROOT = Path(__file__).resolve().parent.parent


def _read(res: Path, name: str):
    f = res / f"{name}.csv"
    if not f.exists():
        return None
    df = pd.read_csv(f, sep=";", parse_dates=["TimeStep"])
    return df


def _stat(label, py, java, tol, relative=False, mask=None):
    py, java = np.asarray(py, float), np.asarray(java, float)
    if mask is not None:
        py, java = py[mask], java[mask]
    if len(py) == 0:
        return None
    d = np.abs(py - java)
    if relative:
        d = d / np.maximum(1.0, np.abs(java))
    ok = d < tol
    first = "" if ok.all() else f"  first diff at row {int(np.argmax(~ok))}"
    return {"item": label, "n": len(d), "exact": ok.mean(), "max": d.max() if len(d) else 0.0, "note": first}


def compare(out: pd.DataFrame, res: Path) -> pd.DataFrame:
    stats = []
    idx = out.index
    m = _read(res, "DayAheadMarketSingleZone").set_index("TimeStep").reindex(idx)
    stats.append(_stat("market price", out["price"], m["ElectricityPriceInEURperMWH"], 1e-6))
    stats.append(_stat("traded energy", out["traded_mwh"], m["AwardedEnergyInMWH"], 1e-6))

    ct = _read(res, "ConventionalTrader")
    for tid, g in ct.groupby("AgentId"):
        g = g.set_index("TimeStep").reindex(idx)
        stats.append(_stat(f"conv trader {tid} offered", out[f"offered_{tid}"], g["OfferedEnergyInMWH"], 1e-6))
        stats.append(_stat(f"conv trader {tid} awarded", out[f"awarded_{tid}"], g["AwardedEnergyInMWH"], 1e-6))

    for name in ("RenewableTrader", "SystemOperatorTrader"):
        df = _read(res, name)
        if df is None:
            continue
        for tid, g in df.groupby("AgentId"):
            g = g.set_index("TimeStep").reindex(idx)
            stats.append(_stat(f"{name} {tid} offered", out[f"res{tid}_offered"], g["OfferedEnergyInMWH"], 1e-6))
            stats.append(_stat(f"{name} {tid} awarded", out[f"res{tid}_awarded"], g["AwardedEnergyInMWH"], 1e-6))
            stats.append(_stat(f"{name} {tid} potential", out[f"res{tid}_potential"], g["TrueGenerationPotentialInMWH"], 1e-6))
            pay = out[f"res{tid}_recv_support"].notna() if f"res{tid}_recv_support" in out else None
            if pay is not None and pay.any():
                for col, key in (("ReceivedSupportInEUR", "recv_support"), ("RefundedSupportInEUR", "refund"),
                                 ("ReceivedMarketRevenues", "recv_rev")):
                    stats.append(_stat(f"{name} {tid} {col} (payouts)", out[f"res{tid}_{key}"], g[col], 1e-9,
                                       relative=True, mask=pay.to_numpy()))

    for name in ("VariableRenewableOperator", "VariableRenewableOperatorPpa", "Biogas"):
        df = _read(res, name)
        if df is None:
            continue
        for oid, g in df.groupby("AgentId"):
            g = g.set_index("TimeStep").reindex(idx)
            stats.append(_stat(f"{name} {oid} offered", out[f"op{oid}_offered"], g["OfferedEnergyInMWH"], 1e-6))
            stats.append(_stat(f"{name} {oid} awarded", out[f"op{oid}_awarded"], g["AwardedEnergyInMWH"], 1e-6))
            if f"op{oid}_money" in out:
                pay = out[f"op{oid}_money"].notna().to_numpy()
                if pay.any():
                    stats.append(_stat(f"{name} {oid} ReceivedMoney (payouts)", out[f"op{oid}_money"],
                                       g["ReceivedMoneyInEUR"], 1e-9, relative=True, mask=pay))
                    stats.append(_stat(f"{name} {oid} ReceivedSupport (payouts)", out[f"op{oid}_support"],
                                       g["ReceivedSupportInEUR"], 1e-9, relative=True, mask=pay))
    return pd.DataFrame([s for s in stats if s])


def validate(name: str, hours: int | None = None, verbose=False) -> pd.DataFrame:
    scn_dir, res = ROOT / "scenarios" / name, ROOT / "results" / name
    scn = load_scenario(scn_dir, res)
    out = run(scn, verbose=verbose, hours=hours)
    stats = compare(out, res)
    pd.set_option("display.width", 200, "display.max_rows", 500, "display.max_colwidth", 60)
    print(f"\n=== {name}: {len(out)} hours")
    print(stats.to_string(index=False, formatters={"exact": "{:.1%}".format, "max": "{:.3g}".format}))
    return stats


if __name__ == "__main__":
    for n in sys.argv[1:] or ["TestSupport", "TestIndividual", "TestBiogasPpa"]:
        validate(n)
