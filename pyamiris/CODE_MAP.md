# pyamiris code map

How a run works, step by step, with every function it calls. Links open the line in the editor.
There are two runners. They share the bidding, clearing, storage and forecast code:

| Runner | Use | Main loop |
|---|---|---|
| [replay.py](replay.py) | one bidding zone (`DayAheadMarketSingleZone`) | [`run`](replay.py#L393) |
| [replay_coupled.py](replay_coupled.py) | several zones with market coupling (`DayAheadMarketMultiZone` + `MarketCoupling`) | [`run`](replay_coupled.py#L314) |

---

## 1. Module dependencies

An arrow means "imports from".

```
                 replay.py ───────────────┐            replay_coupled.py
                 │  │  │  │               │            │   │   │   │   │
   ┌─────────────┘  │  │  └──────┐        │            │   │   │   │   └──► coupling.py ──► market_clearing.py
   │                │  │         ▼        ▼            │   │   │   │
   │                │  │     support.py ◄─ bidding.py ◄┘   │   │   │
   │                │  │         │            │            │   │   │
   │                │  ▼         ▼            ▼            │   │   │
   │                │ storage.py ──────────► forecast.py ◄─┘   │   │
   │                │      │                   │               │   │
   ▼                ▼      ▼                   ▼               ▼   ▼
                      market_clearing.py  (Bid, order books, MarketClearing)
```

- [market_clearing.py](market_clearing.py) is the base layer. It imports nothing else from the package.
- [support.py](support.py) uses only `market_clearing`. [bidding.py](bidding.py) uses `market_clearing` and `support`.
- [forecast.py](forecast.py) uses `market_clearing`. [storage.py](storage.py) uses `forecast`, `bidding` (`TimeSeries`) and `market_clearing`.
- The runners pull everything together. The validators ([validate_storage.py](validate_storage.py), [validate_support.py](validate_support.py)) only call `replay.load_scenario` and `replay.run`.

---

## 2. Entry points

```
python replay.py <scenario_dir> <results_dir>         -> replay.__main__   (replay.py#L515)
python replay_coupled.py <scenario_dir> <results_dir> -> replay_coupled.__main__ (replay_coupled.py#L474)
python validate_storage.py                            -> load_scenario + run(storage="endogenous")
python validate_support.py [names]                    -> validate() -> load_scenario + run + compare
python test_market_clearing.py                        -> kernel unit tests only
python make_test_scenarios.py                         -> writes synthetic scenario folders (no model run)
```

`replay.__main__` = `load_scenario` → `run` → write CSV → `compare`.

---

## 3. Setup: `load_scenario` ([replay.py:128](replay.py#L128))

Reads `scenario.yaml`, `agents/*.yaml` and `contracts/*.yaml`, then builds the Python objects. The contracts are used only to work out who sends bids to whom.

```
load_scenario(scn_dir, amiris_results)
├─ TimeSeries(spec, dir)                       bidding.py#L44   every input series (a constant or a CSV)
├─ contracts → builder_to_op, op_to_trader, reg (SetRegistration), logging_offset
├─ PredefinedPlantBuilder → ConventionalPortfolio.build      bidding.py#L115
│     ├─ linear_interpolation(eff_min, eff_max, n)            bidding.py#L72   block efficiencies
│     └─ sorted_linked_list_add                               bidding.py#L175  Java's ordering when efficiencies tie
├─ IndividualPlantBuilder → _build_individual_portfolio       replay.py#L105
│     └─ IndividualPortfolio(...).__post_init__ → update()    bidding.py#L195, #L213
├─ ConventionalTrader(id, min_markup, max_markup)             bidding.py#L253
├─ fuel_prices, co2 (TimeSeries)
├─ RenewableOperator(...)  (VRE / PPA / Biogas)              bidding.py#L284
├─ build_policy_item(instrument, cfg, ts)                     support.py#L214  → Fit / Mpvar / Mpfix / Cfd / Cp / FinancialCfd
├─ RenewableTrader(id, policies, share, method, forecasts)    bidding.py#L351
│     └─ PremiumBased(method, forecasts)                      support.py#L246
├─ SystemOperatorTrader(id)                                   bidding.py#L337
├─ DemandTrader(id, [(demand, VoLL)])                         bidding.py#L412
└─ returns Scenario(...)                                      replay.py#L68
```

Storage agents and the forecaster config are kept as raw dicts. `run` builds the objects from them.

---

## 4. The hourly loop: `replay.run` ([replay.py:393](replay.py#L393))

### 4a. Before the loop

```
run(scn, storage="endogenous", hours=None)
├─ MarketClearing(scn.distribution)                           market_clearing.py#L317
├─ MarketValueTracker()                                       bidding.py#L380
├─ clients = {op: ClientBook()}                               replay.py#L312   dispatch/revenue per accounting period
├─ _aggregator_ops(scn)                                       replay.py#L325
└─ if storage agents (endogenous):
   ├─ GenericFlexibilityTrader(id, attrs, dir, ts_of_hour)    storage.py#L165
   │     ├─ GenericDevice(attrs["Device"])                    storage.py#L47
   │     └─ Assessment(kind)                                  storage.py#L131  MIN_SYSTEM_COST | MAX_PROFIT
   ├─ FlexibilityAssessor(...)                                forecast.py#L137
   ├─ assessor.register({id: tr.registration_energy(0)})      forecast.py#L165 → _process → _fold
   └─ SensitivityForecaster(period, clearing, assessor,
                            build_books = λh: _build_books(scn, h, t0)[:2])   forecast.py#L182
```

### 4b. Each hour `h` (loop at [replay.py:427](replay.py#L427))

The steps run in this order. The `T-26` etc. comments in the code give the FAME timing that each step stands in for.

| # | Step | Line |
|---|---|---|
| ① | Settle the accounting period (every 730 h) | [replay.py:431](replay.py#L431) |
| ② | Forecasts and sensitivities for storage | [replay.py:439](replay.py#L439) |
| ③ | Bids from conventional, renewable and demand traders | [replay.py:448](replay.py#L448) |
| ④ | Storage bids | [replay.py:457](replay.py#L457) |
| ⑤ | Build the order books | [replay.py:463](replay.py#L463) |
| ⑥ | Clear the market | [replay.py:465](replay.py#L465) |
| ⑦ | Market value tracking and renewable dispatch | [replay.py:466-467](replay.py#L466-L467) |
| ⑧ | Storage awards and multiplier update | [replay.py:469-483](replay.py#L469-L483) |
| ⑨ | Write the output row | [replay.py:485](replay.py#L485) |

```
for h:
│
├─① if h>0 and h % 730 == 0:
│    _settle_accounting_period(scn, k, tracker, clients, row)          replay.py#L333
│    ├─ for each aggregator, for each client in Java HashMap order:
│    │    ├─ java_hashmap_order(ids)                                  forecast.py#L32
│    │    ├─ tracker.market_value(carrier)                            bidding.py#L393
│    │    └─ calc_support(item, times, dispatch, prices, MW, start, MV)  support.py#L234
│    │         ├─ item.eligible_infeed(...)   → _masked_infeed_sum / calc_eligible_hours
│    │         ├─ item.infeed_rate(start, MV) → calc_mpvar / calc_cfd / get_premium ...
│    │         ├─ item.eligible_capacity(MW)
│    │         └─ item.capacity_rate(start)
│    ├─ trader.payout(support, revenue)                               bidding.py#L346 / #L375
│    └─ returns premia {policy set: EUR/MWh}
│    scn._premium_history.append((key hour, premia))   ← read later by _set_premium_for
│    tracker.reset(); client books cleared
│
├─② if forecaster:
│    forecaster.request_forecasts(h)                                   forecast.py#L192
│    │  for t in h .. h+period-1 not yet cleared:
│    │     build_books(t) = _build_books(scn, t, t0)  ──► same as step ③ + ⑤ for hour t
│    │     clearing.clear(supply, demand)              ──► step ⑥ (forecast clearing)
│    for each storage trader:
│    │  tr.missing_forecast_hours(h)                                   storage.py#L191
│    │  forecaster.assessor.multiplier(id)                             forecast.py#L174
│    │  forecaster.sensitivity(x)                                      forecast.py#L201
│    │     └─ SensitivityCurves.cost_sensitive(result)                 forecast.py#L53 → _cumulate
│    │  tr.store_forecasts(curves, multiplier)                         storage.py#L194
│    forecaster.clear_before(h); forecaster.forecast_at(h)             forecast.py#L206, #L210
│
├─③ _build_entries(scn, h, t0)                                          replay.py#L269
│    ├─ _set_premium_for(scn, h)                                       replay.py#L247   sets RenewableTrader.last_premium
│    ├─ conventional: for each portfolio
│    │    pf.marginals(ts, fuel*factor, co2)                           bidding.py#L141 (predefined) / #L231 (individual)
│    │       ├─ availability / must_run_factor / marginal_costs
│    │       └─ (individual) refresh(ts) → update(target)              bidding.py#L226, #L213
│    │    trader.bids(marginals)                                       bidding.py#L258
│    │       └─ linear_interpolation(min_markup, max_markup, n-1)       markups; must-run bid at -500
│    ├─ renewable: for each operator
│    │    op.marginal(ts) → available_power(ts)                        bidding.py#L316, #L303
│    │    trader.bid(op, mw, cost, ts)
│    │       ├─ SystemOperatorTrader.bid → price floor                 bidding.py#L343
│    │       └─ RenewableTrader.bid → calc_bidding_price(...)          bidding.py#L367 → support.py#L266
│    │             └─ premium_based.expected_premium(...)              support.py#L257
│    ├─ yields per carrier in _yield_order(scn)                        replay.py#L258
│    └─ demand: scn.demand.bids(ts)                                    bidding.py#L416
│    returns (s_entries, d_entries, conv_offered, yields)
│       entry = (trader id, sub id, Bid)
│
├─④ storage bids
│    exogenous: read from AMIRIS GenericFlexibilityTrader.csv
│    endogenous: tr.prepare_bids(h)                                    storage.py#L200
│       └─ if schedule missing / not applicable: _create_schedule(h)   storage.py#L227   (see §6)
│       discharge → supply entry, charge → demand entry, both at the same price
│
├─⑤ _books(s_entries, d_entries)                                        replay.py#L297
│    sorted by (trader id, sub id) (BID_ORDER="sender_id")
│    SupplyOrderBook.add_bid / DemandOrderBook.add_bid                 market_clearing.py#L119
│
├─⑥ clearing.clear(supply, demand)                                      market_clearing.py#L323   (see §5)
│
├─⑦ tracker.add_hour(price, yields)                                     bidding.py#L388
│    _dispatch_renewables(...)                                         replay.py#L370
│       ├─ supply.traders_sum_of_power(tid)                            market_clearing.py#L192
│       ├─ assign_dispatch(offers, awarded)                            support.py#L288  cheapest price bins first
│       └─ append dispatch and revenue to ClientBook  ← used by ① at the next settlement
│
├─⑧ for each storage trader:
│    charge = demand.traders_sum_of_power(id); discharge = supply...
│    tr.digest_award(h, charge, discharge) → device.transition(h, Δ)  storage.py#L214 → #L75
│    tr.expected_price(h)                                              storage.py#L211
│    forecaster.assessor.save_awards(net_awards) → _process            forecast.py#L171
│
└─⑨ row: price, traded, offered/awarded per conventional trader → rows
return DataFrame (index = timestamp)
```

**Feedback loops to watch when tracing**

- **Support premium.** ⑦ fills `ClientBook` and `tracker`. ① turns them into `premia` and `_premium_history`. Then `_set_premium_for` in ③ feeds the premium into the next `RenewableTrader.bid`. The key is shifted by `ForecastPeriodInHours - 1`.
- **Storage.** ② gives sensitivities. ④ plans and bids. ⑥ clears. ⑧ updates the stored energy and the multiplier. If the energy no longer matches the plan, the next ④ replans.
- **Forecast clearings reuse ③ and ⑤.** `forecaster.request_forecasts` calls `_build_entries` for future hours, and that calls `_set_premium_for(scn, t)`. This changes `last_premium` while it runs. Step ③ resets it for hour `h` before the real bids are made, so the live bids are not affected. It can still confuse you in a debugger.

---

## 5. Market clearing ([market_clearing.py](market_clearing.py))

```
MarketClearing.clear(supply, demand)                         #L323
├─ supply.sort(); demand.sort()                              #L128
│    ├─ _add_virtual_last_bid()                              #L142   0 MW at +inf (supply) / -inf (demand)
│    ├─ stable sort by java_double_key(price)                #L38
│    └─ cumulated_power_upper running sum
├─ has_valid_bids() both sides?  no → EMPTY_MARKET_RESULT
├─ clear_market_simple(supply, demand)                       #L249   merit-order kernel → ClearingDetails
│     walks both step curves; returns (traded MWh, price, price-setting indices, ...)
├─ supply.update_awarded_power(traded, price, method)        #L152
├─ demand.update_awarded_power(traded, price, method)
│     bids away from the price: all or nothing; bids at the price: FCFS / SAME_SHARES / RANDOMIZE
└─ shortage check: demand.amount_of_power_shortage(supply.highest_item())   #L220, #L203
   → LastSupplyPrice method overrides the price
returns MarketClearingResult(traded, price, supply_book, demand_book, details)  #L304
```

After this, use `book.traders_sum_of_power(trader_id)` to get any trader's award.

---

## 6. Storage dispatch planning ([storage.py](storage.py))

`prepare_bids(h)` ([#L200](storage.py#L200)) replans only when `BidSchedule.is_applicable(h, energy)` ([#L156](storage.py#L156)) returns False. That happens when no schedule exists, the schedule has run out, or the stored energy has drifted from the plan.

```
_create_schedule(h0)                                          #L227
├─ state grid: lowest_level, n_states from min lower / max upper limits
│    _ceil_index / _floor_index                               #L218, #L222
├─ backward DP: for step N-1 … 0  (t = h0 + step)
│    ├─ DeviceCache(device, t)                                #L98    limits, efficiencies, max charge/discharge
│    ├─ curves = self.curves[t]       ← stored by store_forecasts in step ②
│    ├─ cache.simulate_transition(e0, targets)                #L120   energy change → external MWh
│    ├─ assessment.assess(curves, multiplier, Δext, var_cost) #L141
│    │     └─ sensitivity_value(curves, mult, Δ, interp)      forecast.py#L108 → _lookup #L93
│    ├─ initial states from DeviceCache(t-1) limits
│    └─ best_value[step], best_next[step] (argmin / argmax over Δ)
├─ forward pass for S = SchedulingHorizonInHours steps from the current energy:
│    planned Δ → ext[i] (simulate_transition), specific value, 
│    prices[i] = sensitivity_price(curves[t], mult, ext[i])   forecast.py#L122   (expected price output)
└─ bids: ENSURE_DISPATCH → scarcity / floor / 0 ;  STORAGE_CONTENT_VALUE → sign(ext)·specific
   returns BidSchedule(h0, requested=ext, prices=bids, initial_energies, expected_prices)   #L150
```

`self.last_plan = (h0, best_value, best_next)` is kept so you can inspect the DP tables in a debugger.

---

## 7. Forecaster ([forecast.py](forecast.py))

```
SensitivityForecaster
├─ request_forecasts(h)      clears forecast markets for h..h+period-1 (only hours not cached), drops old ones
├─ sensitivity(h)            caches SensitivityCurves.cost_sensitive(results[h])
│     cost_sensitive         supply side: un-awarded supply (MW, price) → curve for extra demand
│                            demand side: awarded / sheddable demand → curve for extra supply
│                            _cumulate → (powers, values) step arrays
├─ forecast_at(h)            (price, traded) of the forecast clearing
└─ assessor: FlexibilityAssessor
      register(clients)      initial_weight pseudo-hours of "own power = everyone's power"
      save_awards(awards)    factor = Σ awards / own award  (Java HashMap order), folded with decay
      multiplier(client)     sum / weight   → scales storage's view of the price response
```

---

## 8. Coupled runner: `replay_coupled.run` ([replay_coupled.py:314](replay_coupled.py#L314))

Setup is `CoupledScenario.__init__` ([#L77](replay_coupled.py#L77)). It builds the same bidding objects plus one `DayAheadMarketMultiZone` per zone ([coupling.py:437](coupling.py#L437)), a `MarketCoupling` ([coupling.py:400](coupling.py#L400)), `ImportTrader`s and `NoSupportTrader`s. If a forecaster exists, `CoupledForecasting` ([#L240](replay_coupled.py#L240)) holds the `SensitivityForecaster`s and the storage traders.

```
for h:
├─① every 730 h: MPVAR premium per policy set; trackers reset             #L324
├─② forecasting.request_forecasts(h)                                      #L274
│     _books(fid, t) ← _bids_at(t) ← collect_bids(scn, ts)                #L265, #L260, #L219
│     not coupled: f.clearing.clear(...)
│     coupled: per hour, MarketCoupling.clear(requests, write_results=False)  → then f.clearing.clear
│   forecasting.provide_sensitivities(h)                                  #L305  → tr.store_forecasts
├─③ collect_bids(scn, ts) → {trader: (supply bids, demand bids)}          #L219
├─④ storage: tr.prepare_bids(h)                                           (same as §6)
├─⑤ market.digest_bids([...])                per zone                     coupling.py#L447
├─⑥ coupling:
│    market.provide_transmission_and_bids(ts)                             coupling.py#L454
│       └─ pre-coupling clearing on clones (output only)
│    scn.coupling.clear(requests)                                         coupling.py#L406
│       ├─ CouplingData.clone()
│       ├─ DemandBalancer.balance(requests, order)                        coupling.py#L242
│       │    ├─ _coupling_partners()  registers transmission capacities  #L258
│       │    ├─ _clearing(zid) → internal_clearing → clear_market_simple #L272, #L79
│       │    └─ loop: _next_coupling_pair → _best_partner →
│       │             _min_shift_causing_price_change → _shift_demand → _apply
│       │       (moves demand bids from the expensive zone to the cheap zone and updates the import/export books)
│       └─ _write_results → last_capacity_report
├─⑦ market.clear_market(coupled[mid], receivers)                          coupling.py#L463
│     MarketClearing.clear on the rebalanced books; awards include import/export energy
│     trackers[p].add_hour(price, yields)
└─⑧ storage digest_award; assessor.save_awards
returns (zones, traders, capacities, storage, forecasts) DataFrames
```

---

## 9. Where to put breakpoints

| To see… | Break at |
|---|---|
| One hour from start to end | [replay.py:427](replay.py#L427) with condition `h == N` |
| The bids exactly as they enter the books | [replay.py:463](replay.py#L463) (`s_entries`, `d_entries`) |
| Why the price is what it is | [market_clearing.py:249](market_clearing.py#L249) (`clear_market_simple` return branches) |
| Who got awarded at the clearing price | [market_clearing.py:152](market_clearing.py#L152) |
| A renewable marketer's bid price | [support.py:266](support.py#L266) |
| Monthly support payouts and premia | [replay.py:333](replay.py#L333) |
| Storage replanning | [storage.py:205](storage.py#L205) (inside `prepare_bids`) |
| Storage DP values | [storage.py:227](storage.py#L227), then inspect `self.last_plan` |
| Forecast market clearings | [forecast.py:192](forecast.py#L192) |
| Dispatch multiplier | [forecast.py:153](forecast.py#L153) (`_process`) |
| Cross-zone demand shifts | [coupling.py:374](coupling.py#L374) (`DemandBalancer._apply`) |

---

## 10. Known issue found while mapping

In [replay_coupled.py:330](replay_coupled.py#L330), the monthly MPVAR update calls `tr.policies[...].premium(...)`. `Mpvar` in [support.py:107](support.py#L107) has no `premium` method. It has `calc_mpvar` / `calc_market_premium`. A coupled scenario with an MPVAR `RenewableTrader` client should therefore fail with `AttributeError` at hour 730. This looks left over from moving the policy classes into `support.py`.
