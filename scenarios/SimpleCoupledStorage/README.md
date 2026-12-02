# Simple Coupled Storage Example (test scenario)
Copy of the DLR `SimpleCoupled` demo (see LICENCE.md), extended to 21 days with synthetic, generated time series and four
`GenericFlexibilityTrader` agents (A: 700 MIN_SYSTEM_COST/ENSURE_DISPATCH, 701 MAX_PROFIT/STORAGE_CONTENT_VALUE; B: 710 MAX_PROFIT/STORAGE_CONTENT_VALUE,
711 MIN_SYSTEM_COST/ENSURE_DISPATCH) and one `SensitivityForecaster` per zone (6, 61) coupled via `MarketCoupling`.
Used to validate the Python port in `pyamiris/replay_coupled.py`. Run Java into a fresh output folder.

# Simple Example
Simple scenario with two market zones running for one day with dummy data. Additionally, B is a net importer (e.g. negative demand in hour 2 and 3).
"Negative" demand is handled as a timeseries to the `ImportTrader` offered as supply on the energy exchange.

## Time Series
| File                     | Description                                                         | Unit     |
|--------------------------|---------------------------------------------------------------------|----------|
| `load.csv`               | Hourly electric energy demand                                       | MWh/h    |
| `pv_yield_profile.csv`   | Normalized profile of generation for PV power plants                | 1        |
| `wind_yield_profile.csv` | Normalized profile of generation for wind power plants              | 1        |
| `transfer_AtoB.csv`      | Hourly net transfer capacity for shifting demand from market A to B | MWh/h    |
| `transfer_BtoA.csv`      | Hourly net transfer capacity for shifting demand from market B to A | MWh/h    |
| `imports_B.csv`          | Hourly imports to market B which are offered at energy exchange     | MWh/h    |
