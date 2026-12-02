"""
Reading a FAME scenario folder (scenario.yaml + agents/*.yaml + contracts/*.yaml), shared by
replay.py (single zone) and replay_coupled.py (multi zone).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import yaml

from bidding import epoch

ACCOUNTING_HOURS = 730  # FAME "1 month" = 2,628,000 s (also the support accounting period)
_UNIT_HOURS = {"second": 1 / 3600, "minute": 1 / 60, "hour": 1, "day": 24, "week": 168,
               "month": ACCOUNTING_HOURS, "year": 8760}


def ids(x) -> list:
    """Contract sender / receiver ids as a flat list (FAME flattens nested lists, e.g. [*storage, *forecaster])."""
    if not isinstance(x, list):
        return [x]
    return [i for e in x for i in ids(e)]


def pairs(contract) -> list[tuple]:
    """FAME contract expansion: equal-length lists pair up, a single id broadcasts."""
    s, r = ids(contract["SenderId"]), ids(contract["ReceiverId"])
    if len(s) == len(r):
        return list(zip(s, r))
    if len(r) == 1:
        return [(x, r[0]) for x in s]
    if len(s) == 1:
        return [(s[0], x) for x in r]
    raise ValueError(f"cannot pair {s} with {r}")


def duration_hours(text) -> int:
    """GeneralProperties.Duration such as '1 year' or '150 days' (FAME: month = 730 h, year = 365 days)."""
    n, unit = str(text).split()
    return round(float(n) * _UNIT_HOURS[unit.rstrip("s")])


def fame_time(text) -> float:
    """FAME time stamp string 'YYYY-MM-DD_HH:MM:SS' -> epoch seconds (as used by the time series)."""
    return epoch(parse_time(text))


def parse_time(text) -> datetime:
    return datetime.strptime(str(text), "%Y-%m-%d_%H:%M:%S")


def attrs(agent: dict) -> dict:
    """An agent's Attributes block ({} if missing or empty)."""
    return agent.get("Attributes") or {}


def read_scenario(scn_dir: Path) -> tuple[datetime, int, dict, list]:
    """-> (start time, duration in hours, {agent id: agent dict}, [contract dicts]).
    The `!include` lines of scenario.yaml are dropped; agents and contracts are read from their folders
    in file-name order (a later agent with the same id replaces an earlier one)."""
    text = (scn_dir / "scenario.yaml").read_text()
    main = yaml.safe_load("\n".join(l for l in text.splitlines() if "!include" not in l))
    gp = main["GeneralProperties"]
    agents = {}
    for f in sorted((scn_dir / "agents").rglob("*.yaml")):
        for a in yaml.safe_load(f.read_text()).get("Agents", []):
            agents[a["Id"]] = a
    contracts = []
    for f in sorted((scn_dir / "contracts").glob("*.yaml")):
        contracts += yaml.safe_load(f.read_text()).get("Contracts", [])
    return parse_time(gp["StartTime"]), duration_hours(gp["Duration"]), agents, contracts
