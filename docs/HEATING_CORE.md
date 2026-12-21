# ClimatIQ heating core

Choose when each room should feel comfortable. ClimatIQ learns how the building and its heaters respond and plans how to get there.

## Running without Home Assistant

Build with `nix develop --command just ha-package`. The resulting `dist/climatiq-core.pyz` runs on Python 3.13 or newer with the standard library. Feed it one JSON object per line, in time order. Use one process and one private checkpoint per installation.

```sh
python3 dist/climatiq-core.pyz --state home.json < measurements.jsonl
```

A complete example line for a radiator in a rented apartment is

```json
{"frame":{"ts":1800000000,"outdoor_c":4,"power_w":null,"units":[{"entity":"trv1","temperature":"living","kind":"radiator","room_c":21,"reported_ts":1800000000,"mode":"heat","setpoint_c":21.5,"valve_pct":35,"min_c":21,"max_c":22.5}]},"settings":{"mode":"vacation","return_ts":1800259200,"floor_c":18,"max_recovery_minutes":60}}
```

Use UTC Unix seconds. Send the actual sensor report timestamp even when a value is unchanged. For a split head, use `air_to_air` and supply `fan` in percent. The meter, if supplied, measures the whole AC system once. Valve position is optional. Missing heater state should be `unknown`. Stable thermometer IDs identify thermal zones. Give replacement equipment a new entity ID. Optional `available`, `step_c`, `device_min_c` and `device_max_c` describe actuator constraints.

Each output line contains the per-device comfort requests in input order. For example, `occupancy_plan.min_c` and `.max_c` give the effective room band. `resume_ts` is the proposed start of comfort recovery. The process never writes to hardware. Adapters own permissions, device commands and readback. The included Home Assistant adapter controls existing supported split systems. The radiator model and JSON interface can be exercised independently of HA. No radiator hardware driver is included.

Send current settings on every line. Omitting them means home. Optional `slots` cover consecutive 15-minute periods starting at the frame timestamp, with `price` in EUR/kWh, `solar_kw` available after other loads, and `outdoor_c`. Supply `export_eur_kwh` to account for forgone export. Whole-system split prediction and planning are importable as `core.mpc_learning` and `core.mpc_policy` from the archive. They require a separate joint model, device options and metering.

## What is learned

A thermometer represents one air temperature and one inferred fabric temperature. The two-node model starts with a ten-hour fabric time constant and a 5:1 capacity ratio. These remain assumptions. It learns an effective loss rate per hour from passive periods and heating response per device during operation. Coupling candidates need gradients in both directions and lower observed prediction error. A room can retain envelope data across heater changes. Joint split MPC state remains specific to its configured sensors.

The heating model allocates estimated demand across heads sharing a meter. A radiator has its own lag, including residual heat after closing the valve. Estimated room heating rates are in K/h. Absolute thermal watts, COP and building heat capacity cannot be identified separately from temperatures alone.

`building_model` includes the physical simulation at unchanged settings and weather, a forecast calibrated against previously observed deltas, and a selected forecast that uses the current temperature when it performs better. The model scores frozen forecasts before using new measurements. `quality` reports up to 96 recent paired errors for each horizon from 15 minutes through 24 hours. Forecasts can overlap. They measure performance under actual subsequent operation, including changes in weather and controller settings. Confidence is a heuristic.

## Absence strategy and limits

The planner compares holding comfort and four setback depths, including reheating, using a first-order estimate derived from the learned rates. It uses quarter-hour steps for the available first one or two days and final eight hours, and up to 24 coarser intervals in between. Beyond available weather it uses current outdoor temperature. Price gaps use the available mean, without assumed PV. If there are no prices it compares equivalent full-load hours. Price scores use a 1 kW reference per zone and share PV between zones. They are ranking estimates. They do not measure costs or savings.

An undated absence limits cooling to at most 1 K and the estimated recovery budget. A dated trip allows up to eight hours of thermal recovery plus a reserve for serialized device steps. Uncertain long-range forecasts limit setback depth. A scheduled recovery can move earlier. After it starts, comfort takes priority until the deadline changes or the trip ends. Missing inputs or inadequate evidence retain normal limits. Manual pauses, disabled starts, device failures, weather changes and power limits can all prevent recovery by the requested time.

The floor limits the requested room band. It cannot guarantee a measured room temperature, prevent condensation or replace equipment safety controls. The normal home band takes precedence if it is already lower. When testing, verify the external sensor, heating permissions and the independent frost protection on the equipment.

## Ventilation

An optional central stream describes the room side of a balanced ventilation system. Local streams use the same thermometer IDs as the zones. Both can be present in one frame.

```json
{
  "ventilation": {"flow_m3_h": 150, "supply_c": 18, "extract_c": 21},
  "local_ventilation": {"studio": {"flow_m3_h": 25, "supply_c": 16}}
}
```

Include these fields alongside the timestamp and units in the frame. Use a stable stream `source_id` and change it when replacing sensors. Omit a local extract field when no sensor exists. An explicit null means that a configured measurement is currently missing. In Home Assistant, configure central measurements once under observations and local measurements once per thermometer in room setup. Heat recovery equipment keeps control of its own airflow.

The estimated sensible heat balance in watts is 0.335 times measured m³/h times supply minus extract temperature in K. Negative values mean net cooling. This omits moisture, fan electricity, duct losses and imbalance. Central supply is divided equally between distinct monitored zones. The forecast starts from measured supply and extract temperatures. Where the temperature ratios support heat recovery, a change in mean zone temperature shifts the predicted central supply. This approximates mixing without room airflow measurements. A local unit follows its own room only, using room temperature for missing hardware on the extract side.

The envelope already includes typical ventilation losses. During passive periods ClimatIQ learns the additional response to variations in air heat exchange after accounting for the outdoor gradient. The correction must improve prediction error on observations held back from fitting, with evidence in both directions. The physical forecast is a constant-flow scenario. The absence planner considers extra losses in the first hour and gives no credit for temporary warming. Split MPC checks the increment again against its own measured errors over at least 24 qualifying quarter hours. It requires more than 5% improvement and applies at most 0.10 K for the first step. Missing data, changed sources or unstable corrections interrupt the trial. A constant air flow or insufficient passive periods may leave the model in learning mode indefinitely.

## Virtual thermostat

For a native split system with MPC and a dedicated cumulative electricity meter, Home Assistant runs a second, read-only scenario. The comparison asks how much electricity a simple thermostat might have used **over the same measured intervals**. It accepts the effective comfort schedule, including any absence setback, so it cannot estimate the benefit of that schedule itself.

At each 15-minute origin the same learned split model predicts two paths with the current outdoor temperature and ventilation input. One holds confirmed settings to check the model against the next measurement. The other aims at the midpoint of the shared comfort band, rounded to the equipment grid, with the fixed fan setting nearest 40%. Named fan settings without numeric levels use the model's unspecified fan code. The thermostat switches within ±0.25 K of the midpoint where automatic starts are permitted. It starts at most one head per idle shared thermometer. Otherwise enabled heads stay enabled and off heads remain off. Simulated temperatures, trends, settings and power carry forward for up to four quarters before resetting to observation. Neither path trains the model or submits commands.

Only future measurements settle a prediction. A completed interval needs refreshed room reports and cumulative meter readings bracketing its boundaries, with at most 15 minutes between readings. Interpolate within each bracket. Discard gaps, resets, manual handovers and mid-interval band changes. A pending automatic write delays new predictions until readback. Completed rows survive restarts, while unfinished trials do not. Changing the measurement mapping starts a fresh comparison.

Both paths need evidence for every head. For an unseen thermostat transition the model can use evidence for steady operation at the destination with reduced confidence. This checks individual operating contexts and cannot validate every joint setting. The rolling seven-day report uses only supported pairs. Each thermometer has equal weight, with cold and hot degree-hours evaluated separately at interval ends. Publication requires all of the following.

- At least 538 of 672 quarters supported.
- Sum of absolute electricity prediction errors at most 25% of metered usage and mean absolute room prediction error at most 0.5 K.
- Differences in both cold and hot degree-hours at most 0.05 K per matched hour.

Positive savings mean reference minus measured consumption. A difference within the nonzero sum of absolute prediction errors is inconclusive. The cost comparison independently applies this check with errors weighted by the larger absolute import or export rate. Both scenarios use the same quarter-average prices and forecast PV headroom after base load. Solar electricity is valued at the forgone export rate. Incomplete price or configured solar inputs suppress euro estimates. Interval averaging approximates intra-quarter changes. These checks are heuristics. The actual path can change settings after prediction, while counterfactual errors cannot be measured directly. The result is a short-horizon model estimate, with no causal or seasonal savings guarantee.

## Forecast accuracy by event

The one-hour building metric includes quiet periods. The split MPC also freezes its forecast at the start of each stable 15-minute learning interval, before the next room readings or any fit to the outcome. The response audit uses the observed settings and the model available at that time. A later command that cuts the interval short invalidates the trial. A change at the end can still provide a room endpoint but invalidates the last power sample. No historical training data are scored retrospectively.

| Metric suffix | Observations | Unit |
| --- | --- | --- |
| `setpoint` | A single ±0.5 K change on one continuously heating head, for its own thermometer | K |
| `fan` | A single change between known numeric fan levels while heating, for its own thermometer | K |
| `cooling` | All emitters on that thermometer off, including periods of passive warming | K |
| `energy` | Average predicted and measured plant power converted into 15-minute electricity consumption | kWh |
| `recovery` | Time from releasing a real setback to the first report at the shared home minimum | min |

Each Home Assistant plant sensor has a `climatiq_metric` of `forecast_` followed by its suffix. Its value is the mean absolute error (MAE). A positive `bias` means overprediction. For temperature, the baseline predicts zero change. For energy, it holds the initial power. `skill_pct` is 100 times one minus the ratio of MAE to baseline MAE for those same observations. It is undefined when the baseline error is zero. The card waits for twelve samples before showing relative differences. These are descriptive statistics. Room temperature can change due to weather, ventilation, sunlight and neighbouring rooms at the same time as the observed action.

The four split metrics each retain up to 96 completed intervals from the last 30 days. Room errors count each distinct probe once per interval. The `zones` and `directions` attributes break down room and up/down errors where applicable. `actual_change` and `predicted_change` are mean signed temperature changes, or mean consumption in the energy reports. The nested `energy` report counts whole-plant electricity only once per matched interval, even when several rooms are off. It uses time-weighted power samples converted to a standard quarter hour. The virtual thermostat comparison separately uses cumulative meter readings. Neither is a measurement of one head's electrical input.

Recovery scoring is available with native heating even without split MPC. It uses the planner's full-output model with the learned heat and loss rates, confidence margins, weather and validated ventilation at the start of recovery. The clock includes any time waiting for commands. Only measurable recoveries with sufficient model evidence and an unchanged target are scored. A new setback, restart, manual handover, long gap or timeout after eight hours cancels an open event. This can leave difficult recoveries underrepresented. The last 32 completed recoveries per probe are kept, along with live pending status. Holding the current cold temperature would never predict a crossing, so there is no persistence time comparison.
