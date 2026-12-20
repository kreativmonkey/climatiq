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
