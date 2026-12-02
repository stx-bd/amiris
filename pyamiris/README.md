# pyamiris

Python port of AMIRIS v5.1.1 day-ahead price formation, checked against the Java model.
Java source: `../amiris-src` (tag `v5.1.1`). AMIRIS is Apache-2.0, (c) DLR.

| File | Ports |
|---|---|
| `market_clearing.py` | order books, merit-order kernel, awarding (`agents/markets/meritOrder/`) |
| `bidding.py` | plant blocks, marginal costs, must-run, markups, FIT/MPVAR renewable bids, demand bids |
| `storage.py` | storage trader: device, dynamic-programming dispatch planning, bid schedules (`agents/flexibility/`) |
| `forecast.py` | forecaster: forecast clearings, merit-order sensitivities, dispatch multipliers (`agents/forecast/`) |
| `scenario_io.py` | reads a scenario folder (scenario.yaml, agents, contracts); shared by both replays |
| `replay.py` | hourly loop replacing FAME scheduling; loads a scenario folder; compares with an AMIRIS run |
| `validate_storage.py` | full-year comparison of prices, forecasts and storage outputs with an AMIRIS run |
| `test_market_clearing.py` | DLR's `MeritOrderKernelTest` cases + awarding checks |

```
python pyamiris/test_market_clearing.py
set PYTHONPATH=pyamiris
python pyamiris/replay.py scenarios/Germany2025 results/Germany2025
```

## Storage (endogenous)
`storage.py` ports `GenericFlexibilityTrader`: the device, state-of-charge discretisation, the
backward dynamic-programming optimiser (vectorised with numpy, same float operations and tie
rule as Java), the MIN_SYSTEM_COST and MAX_PROFIT assessments, and ENSURE_DISPATCH /
STORAGE_CONTENT_VALUE bidding. `forecast.py` ports the `SensitivityForecaster`: forecast market
clearings for the next 730 h, merit-order sensitivity curves (`CostSensitive`, `Sensitivity`),
and the dispatch multiplier estimated from past net awards (`FlexibilityAssessor`).
`run(scn)` uses them by default; `run(scn, storage="exogenous")` reads storage bids from the
AMIRIS output instead.

```
python pyamiris/validate_storage.py      # full year, about 6.5 min
```

## Check against the Java run (Germany2025, endogenous storage)
- Price matches in all 8,760 hours (8,755 bit-identical, rest < 2e-14). Mean 98.864 in both.
- Forecaster price and traded-energy forecasts match every hour.
- All 18 storage agents match every hour: awarded charge and discharge, stored energy, offered
  prices, dispatch multiplier and price prediction.
- Conventional offered and awarded energy match for all five traders.

Details needed for an exact match (all in the code, with comments):
- Bids enter the order books by ascending sender id (FAME message order).
- Sums follow Java's order. That covers the must-run total, the market value, and the per-carrier
  yields, which iterate the aggregator's `HashMap` and the forecaster's award map. Volume split among
  equally priced bids uses Kahan-compensated summation, as in `DoubleStream.sum`. Sorting puts -0.0
  before 0.0, as Java's `Double.compare` does.
- The MPVAR premium of accounting block k applies to delivery hours from block k+2 onwards
  (`PREMIUM_KEY_OFFSET_BLOCKS` in `replay.py`). This is inferred from the output. Every hour
  in which an MPVAR bid sets the Java price (7 hours, Aug/Sep) fits k+2, and none fits k+1. The
  payout amounts themselves use block k's market value.

## Not ported (yet)
- Storage variants unused by the backtests: ENERGY_AND_TIME states, water values, shift-time
  limits, self discharge, inflows, CUT overflow/underflow, MAX_PROFIT_PRICE_TAKER.
- Renewable forecast errors, MPFIX/CFD/CP strategies, other agent types.

## Timing facts used
- The MPVAR premium is set per 730-hour block (FAME month) starting at the scenario start. It
  uses the previous block's market value and applies from the first hour of the next block.
  This reproduces AMIRIS's `ReceivedSupportInEUR` payouts exactly.
- Fuel prices, outage and must-run factors are interpolated linearly between file points.
  CO2 prices and renewable variable opex are step functions (last value at or before the hour).

## Market coupling (multi-zone)
`coupling.py` ports `MarketCoupling`, `DemandBalancer`, `DayAheadMarketMultiZone`,
`AllTransmissionCapacities`, `TransferOrderBook`/`TransmissionBook`/`CouplingData`, plus
`NoSupportTrader`, `ImportTrader` and `PowerForecastError`. `replay_coupled.py` loads a
multi-zone scenario folder, replays it and compares with the Java output:

```
set PYTHONPATH=pyamiris
python pyamiris/replay_coupled.py examples/demo/SimpleCoupled results/SimpleCoupled
```

How it works each hour: every zone clears alone first (the "pre-coupling" outputs). Then the
balancer repeatedly takes the connected zone pair with the largest price gap. It moves the smallest
block of the expensive zone's demand that changes its price, capped by the remaining line capacity
and `MaximumShiftedEnergyPerIterationInMWH`. It stops when no shift helps. Each zone then clears its
final books.

Checked against Java (all zone outputs, i.e. price, traded, cost, pre-coupling values and net
import/export, plus every trader's offered and awarded energy):

| Scenario | Zones x hours | Coupling iterations/h (max) | Match |
|---|---|---|---|
| `examples/demo/SimpleCoupled` | 2 x 24 | 3 | identical (float noise < 1e-9) |
| `scenarios/SimpleCoupledStress` (30x capacity, 250 MWh max shift) | 2 x 24 | 64 | identical |
| `scenarios/SimpleCoupled3Zone` (adds zone C, flows both ways) | 3 x 24 | 95 | identical |
| `scenarios/SimpleCoupledStorage` (4 storage agents, 2 forecasters, 21 days) | 2 x 504 | 27 | identical (price, traded, pre-coupling, net import/export, all traders, all storage and forecaster outputs; float noise < 1e-12) |

### Storage in coupled runs
`replay_coupled.py` also runs `GenericFlexibilityTrader` and `SensitivityForecaster` agents (reusing
`storage.py` and `forecast.py`), one forecaster per zone. As in Java:
- Storage bids go to its zone's exchange as ordinary supply and demand bids, so MarketCoupling can
  shift its demand to another zone. Its awards include the import/export-book energy.
- Each forecaster collects the `BidsForecast` bids of its zone's traders for every missing hour of its
  horizon and sends them with the zone's transmission book to MarketCoupling (one forecast coupling
  per hour, no output). The forecaster then clears its own coupled books. Sensitivities, the forecast
  price and the multiplier therefore come from the post-coupling forecast clearing of the zone.
- Storage does not bid in forecasts. A zone without a forecaster is left out of the forecast coupling.
- Forecast contracts in `scenarios/SimpleCoupledStorage/contracts/forecast_*.yaml` (`TransmissionCapacities`,
  `TransmissionAndBidForecasts`, `MarketCouplingForecastResult`, `BidsForecast`...). With the coupling
  contracts at -20/-19 s relative to the hour Java stopped with "Forecast not available"; at -17/-16 s
  (sensitivities at -15 s) it runs. Java's outcome also changed with whether `output.pb` already existed,
  so always run into a fresh folder.

Limits:
- Bids enter the order books in ascending trader-id order. This is assumed to match FAME's
  message order and only affects ties.
- A forecast error with a standard deviation above 0 uses Python's random-number generator, so it
  is not bit-identical to Java. A standard deviation of 0 is exact.
- Coupled storage/forecasts with MPVAR renewables raise `NotImplementedError` (premium state of forecast
  bids not ported for coupled runs). Storage limits of `storage.py` apply (STATE_OF_CHARGE only, etc.).
- The transfer-capacity output (`transfer_capacity_hourly.csv`) has no Java CSV to compare
  against, because amirispy writes none for `MarketCoupling`. For reverse-direction lines,
  "used" follows the Java formula (initial minus remaining), which goes negative when the flow
  is in the other direction.

## Renewable support instruments, individual plants, biogas, PPA operator (single zone)
New: `support.py` (policy items, bidding strategies, dispatch assignment), `make_test_scenarios.py`
(synthetic test scenarios, no licensed data), `validate_support.py` (hour-by-hour comparison with Java).
`replay.py` and `bidding.py` were extended; the Germany2025 path is unchanged (see regression below).
This supersedes the "MPFIX/CFD/CP strategies" line in "Not ported (yet)".

| Feature | Java source | Python |
|---|---|---|
| MPFIX, CFD, CP, FINANCIAL_CFD, FIT, MPVAR policy items; eligibility at negative prices | `agents/policy/*.java` | `support.py` |
| Bidding per instrument (`FixedPremium`, `ContractForDifferences`, `AtMarginalCost`, `VariablePremium`); `MarketValueForecastMethod` PREVIOUS_MONTH and FROM_FILE | `agents/trader/renewable/bidding/*.java` | `support.py`, `RenewableTrader` in `bidding.py` |
| Support payout, refunds (CFD), market premium history; aggregator dispatch assignment (price bins), market revenue, payout to operators | `SupportPolicy`, `AggregatorTrader`, `ClientData` | `replay.py` (`_settle_accounting_period`, `_dispatch_renewables`), `support.py` |
| `IndividualPlantBuilder` (activation / deactivation time, per-plant overrides, equal-efficiency order) | `agents/conventionals/IndividualPlantBuilder.java`, `util/SortedLinkedList.java` | `IndividualPortfolio` in `bidding.py` |
| `Biogas` CONTINUOUS, DAY_NIGHT (hour of day = (step mod 86400) / 3600; night < 7 h or > 18 h) | `agents/plantOperator/renewable/Biogas.java` | `RenewableOperator` in `bidding.py` |
| `VariableRenewableOperatorPpa` (market behaviour of `VariableRenewableOperator`, PotentialLogging output) | `.../VariableRenewableOperatorPpa.java` | `RenewableOperator` in `bidding.py` |

Run a test scenario (Java first, then the replay and comparison):
```
python pyamiris/make_test_scenarios.py
amiris run -j amiris-core_5.1.1-jar-with-dependencies.jar -s scenarios/TestSupport/scenario.yaml -o results/TestSupport
set PYTHONPATH=pyamiris
python pyamiris/validate_support.py TestSupport TestSupportFc TestIndividual TestBiogasPpa
```

Result (exact = |diff| < 1e-6; payouts compared relative, 1e-9; every item at 100% exact):

| Scenario | Covers | Hours | Max abs diff (energy, price) | Max rel diff (payouts) |
|---|---|---|---|---|
| `TestSupport` | MPVAR, MPFIX, CFD, CP, FINANCIAL_CFD; PREVIOUS_MONTH and FROM_FILE traders; eligibility at negative prices (435 negative-price hours); FIT trader; time-varying LCOE / premium | 3,600 | 1.3e-11 | 5.7e-16 |
| `TestSupportFc` | same with a `SensitivityForecaster` (F = 240 h) | 3,600 | 1.5e-11 | 3.0e-16 |
| `TestIndividual` | 3 portfolios: 2 `IndividualPlantBuilder` (ties, activation / deactivation, overrides) and 1 predefined with equal efficiencies | 2,880 | 6.8e-12 | 4.2e-16 |
| `TestBiogasPpa` | Biogas CONTINUOUS / DAY_NIGHT / FROM_FILE, PPA operator | 1,440 | 1.5e-11 | 1.2e-16 |

Compared each hour: price, traded energy, conventional traders (offered / awarded), renewable marketers
(offered / awarded / true potential), every plant operator (offered / awarded). At accounting period ends:
`ReceivedSupportInEUR`, `RefundedSupportInEUR`, `ReceivedMarketRevenues` and each operator's
`ReceivedMoneyInEUR` / `ReceivedSupportInEUR`.

Facts needed for the exact match:
- Support period k covers the delivery hours [730k, 730k + 729]; the rates (LCOE, premium, capacity
  premium) are read at the period start, i.e. a step in the series exactly at the block start applies from
  the next period. Dispatch comes from `assignDispatch`: bids sorted by price, bins of 1e-5 EUR/MWh,
  equal share of potential inside a bin (Kahan sums as in `DoubleStream.sum`).
- Premium visibility: without a forecaster, bids for hour h see the premium of block k from hour
  (k + 1) * 730. With a forecaster (F hours ahead) the bid for hour h is created at hour h - F + 1 and reused,
  so the premium is visible from hour (k + 1) * 730 + F - 1. TestSupportFc (F = 240) fits to the hour; this
  replaces the earlier "k + 2 blocks" rule (same for F = 730 except that the last hour of block k + 1 sees it).
- CFD premium may be negative (refund); the expected premium of MPVAR is clipped at 0, that of CFD is not.
  MPFIX bids use the premium at the delivery hour directly (no market value needed).
- `SortedLinkedList.add` puts a new plant before the first plant of equal-or-higher efficiency, except
  behind an equal last element. This also fixes the order of equally efficient `PredefinedPlantBuilder`
  blocks (min = max efficiency); the old stable sort matched only 78% of hours in `TestIndividual`.
- PotentialLogging of a PPA operator adds the potential at (hour + FirstDeliveryTime offset, 7 s in the test)
  to that hour's `OfferedEnergyInMWH`, interpolated linearly.

Not ported / limits:
- Hydrogen policies and the PPA consumer (`GreenHydrogenProducer`, electrolysis traders) are excluded, and
  with them the PPA operator's `PpaInformation` payload.
- Forecast errors of the aggregator traders (`ForecastError`, random numbers) are not ported.
- `NoSupportTrader` is not wired into the single-zone loader (it is in `coupling.py`).
- `IndividualPlantBuilder` portfolio updates after the first year follow the Java logic but are untested
  (the test scenarios run less than a year). Bids in the replay assume plant operators of one marketer
  send marginals in ascending id order (as for the bids, see above).
- Scenario `scenarios/Germany2025` no longer matches `results/Germany2025` (`Conventionals.yaml` was edited
  after that Java run); `results/Germany2025_stxplants` is the Java run that fits the current files.

Regression (Germany2025 files as they are now, against `results/Germany2025_stxplants`), full year with
endogenous storage: price and traded energy exact in 8,760 / 8,760 h (max 5.7e-14); all renewable marketers
and plant operators exact incl. the 11 payouts; conventional traders exact except 1 h each for traders 1002
and 1003 (hours 8656 and 8673, 32 MWh swapped between them at an unchanged price; not seen in the replay with
exogenous storage bids, which is exact in all items, so it comes from the endogenous storage path that this
work did not touch). `python pyamiris/test_market_clearing.py`: 12 passed.
