"""
Port of amiris-src/src/test/java/agents/markets/meritOrder/MeritOrderKernelTest.java
(same inputs, same expected price/volume), plus awarding checks.

Run:  python pyamiris/test_market_clearing.py      (or: pytest pyamiris)
"""

from market_clearing import (
    Bid, DemandOrderBook, DistributionMethod, MarketClearing, MeritOrderClearingError,
    SupplyOrderBook, clear_market_simple,
)


def books(supply, demand):
    """supply/demand: lists of (MW, EUR/MWh)."""
    s, d = SupplyOrderBook(), DemandOrderBook()
    for mw, p in supply:
        s.add_bid(Bid(mw, p), trader=1)
    for mw, p in demand:
        d.add_bid(Bid(mw, p), trader=2)
    return s, d


def check(supply, demand, price, volume):
    r = clear_market_simple(*books(supply, demand))
    assert abs(r.price_eur_per_mwh - price) < 1e-10, (r, price)
    assert abs(r.traded_energy_mwh - volume) < 1e-10, (r, volume)


# --- the 10 Java tests --------------------------------------------------------
def test_zero_supply_throws():
    try:
        clear_market_simple(*books([(0, 0), (0, 0), (0, 0)], [(1, 0), (1, 0), (1, 0)]))
    except MeritOrderClearingError:
        return
    raise AssertionError("expected MeritOrderClearingError")


def test_zero_demand_throws():
    try:
        clear_market_simple(*books([(1, 0), (1, 0), (1, 0)], [(0, 0), (0, 0), (0, 0)]))
    except MeritOrderClearingError:
        return
    raise AssertionError("expected MeritOrderClearingError")


def test_no_cut_less_demand_returns_supply_price():
    check([(100, 21)], [(50, 3000)], price=21, volume=50)


def test_no_cut_more_demand_returns_demand_price():
    check([(100, 21)], [(200, 3000)], price=3000, volume=100)


def test_cut_at_same_power_case1():
    check([(100, 0), (50, 80)], [(100, 100), (20, 50)], price=65, volume=100)


def test_cut_at_same_power_case2():
    check([(100, 60), (50, 80)], [(100, 100), (20, 50)], price=70, volume=100)


def test_cut_at_same_power_case3():
    check([(100, 60), (50, 150)], [(100, 100), (20, 50)], price=80, volume=100)


def test_cut_at_same_power_case4():
    check([(100, 0), (50, 150)], [(100, 100), (20, 50)], price=75, volume=100)


def test_demand_is_cut_returns_demand_price():
    check([(120, 21), (20, 100)], [(100, 3000), (50, 50)], price=50, volume=120)


def test_horizontal_overlap():
    check([(100, 21), (30, 100)], [(100, 3000), (50, 100)], price=100, volume=130)


# --- extra: awarding through the full MarketClearing ------------------------------
def test_awarding_first_come_first_serve():
    s, d = SupplyOrderBook(), DemandOrderBook()
    s.add_bid(Bid(50, 10), trader=1)     # fully awarded
    s.add_bid(Bid(40, 30), trader=2)     # price-setting, partly awarded
    s.add_bid(Bid(40, 30), trader=3)     # same price, later in book -> gets remainder
    d.add_bid(Bid(110, 3000), trader=9)
    r = MarketClearing(DistributionMethod.FIRST_COME_FIRST_SERVE).clear(s, d)
    assert (r.price_eur_per_mwh, r.traded_energy_mwh) == (30, 110)
    assert [s.traders_sum_of_power(t) for t in (1, 2, 3)] == [50, 40, 20]


def test_awarding_same_shares():
    s, d = SupplyOrderBook(), DemandOrderBook()
    s.add_bid(Bid(50, 10), trader=1)
    s.add_bid(Bid(40, 30), trader=2)
    s.add_bid(Bid(40, 30), trader=3)
    d.add_bid(Bid(110, 3000), trader=9)
    MarketClearing(DistributionMethod.SAME_SHARES).clear(s, d)
    assert [s.traders_sum_of_power(t) for t in (1, 2, 3)] == [50, 30, 30]


if __name__ == "__main__":
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("PASS", name)
    print(f"{len(tests)} passed")
