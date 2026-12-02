# Germany 2025 (rebuilt from DLR Germany2019)

Built by `build_germany2025.py`. Same agents, markups, storage and support policies as Germany2019; year-specific inputs rebuilt.

## Build log

- Conventional capacity (MW): LIGNITE 15,079, HARD_COAL 14,163, CCGT 15,683, OCGT 15,260, OIL 6,244 | nuclear 0 (A68 0)
- RES capacity (MW): PV 86,952, WindOn 63,403, WindOff 9,215, RunOfRiver 5,383, Biogas 8,851, Other 446
- Load: ENTSO-E 470.7 TWh, net imports 23.9 TWh, unmodelled gen (coal gas, waste, other) 11.7 TWh -> AMIRIS load 435.2 TWh
- RES profiles (actual generation / A68 capacity):
-   solar_profile: 74.2 TWh, capacity factor 0.097, max 0.603
-   wind_onshore_profile: 107.2 TWh, capacity factor 0.193, max 0.724
-   wind_offshore_profile: 26.2 TWh, capacity factor 0.324, max 0.898
-   run_of_river_profile: 14.3 TWh, capacity factor 0.302, max 0.570
-   biomass_profile: 36.1 TWh, capacity factor 0.466, max 0.597
-   other_res_profile: 1.0 TWh, capacity factor 0.244, max 0.315
- Outage factor lignite: mean 0.356, min 0.161, max 0.544
- Outage factor hard_coal: mean 0.458, min 0.322, max 0.683
- Outage factor gas: mean 0.185, min 0.105, max 0.276
- Must-run factor lignite: mean 0.251, min 0.125, max 0.634
- Must-run factor hard_coal: mean 0.081, min 0.010, max 0.348
- Must-run factor natural_gas: mean 0.097, min 0.042, max 0.303
- Gas THE day-ahead: mean 37.32 EUR/MWh_th, 28.16 to 59.23
- EUA front-December: mean 74.95 EUR/t, 60.94 to 88.55
- Coal API2 month settle (USD/t): 110.5, 99.8, 104.2, 93.7, 95.9, 107.2, 103.9, 99.3, 93.8, 92.9, 96.5, 96.9 -> mean 12.67 EUR/MWh_th (no transport adder)
- Oil: Brent 2025 mean 69.10 USD/bbl, DLR 2019 oil/Brent ratio 1.098 -> mean 39.68 EUR/MWh_th (12 months)
