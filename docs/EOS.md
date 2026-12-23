# AC consumption forecast

Enable [model predictive control (MPC)](planning.md#predictive-heating-and-load-forecast) for the ClimatIQ system. Its **AC consumption forecast** sensor reports the predicted electrical demand of the entire split system in W, including the shared outdoor unit. Its state covers the **remainder of the current quarter-hour**. Open the entity in Home Assistant to find its installation-specific entity ID.

| Attribute | Meaning |
| --- | --- |
| `generated_at` | Forecast issue time, ISO 8601 in UTC |
| `start` | UTC start of the current wall-clock quarter, rounded down |
| `interval_minutes` | 15 |
| `power_w` | Up to 48 hours indexed from `start`. Index `i` is the mean electrical power in W over the quarter beginning at `start + i × 900 seconds`. Index 0 averages the time from `generated_at` to the end of the quarter. Missing values are `null`. |
| `sources` | Parallel list giving the method for each value. |

MPC plans 24 hours using hourly weather, electricity prices, solar surplus and scheduled comfort changes. Only the first move is executed. The first eight steps each last 15 minutes. Each of the next 22 steps holds one setting for an hour. The sensor uses all four quarter-hour power predictions within that hour. If the planning budget runs out, MPC publishes the first two hours for that cycle.

During setup ClimatIQ starts a background job in the Home Assistant Recorder executor to fill missing meter quarters from up to 14 days of five-minute power means. Where those statistics do not reach far enough back, it reads raw states from the last three days only, converts kW to W and keeps stored and live quarters.

`mpc` uses the active controller's expected whole-system consumption. ClimatIQ weights overlapping MPC intervals by duration. Beyond the MPC horizon, `profile` uses the median measured power for the same local quarter of the day in the preceding 14 days. The estimate prefers workday or weekend records when two matching quarters exist and otherwise pools both day types. A historical quarter needs at least 75% time coverage. Gaps over ten minutes break measurement integration. `mpc+profile` marks a quarter spanning both forecasts. During cold start, `persistence` can carry the fresh meter value to the end of the current quarter. Future quarters without coverage remain empty. The sensor is unavailable if no estimate covers the current quarter.

## Use the forecast in an EOS load calculation

A whole-house meter already includes the AC. Keep the existing whole-house profile available as a fallback. Build a second profile by subtracting measured AC power from the historical house measurements **before** aggregating into quarter-hour profiles. Match timestamps, units and measurement coverage. Preserve the existing treatment of EV charging and other separately modelled loads.

For each EOS slot, select its ClimatIQ power by UTC start time. Use only a forecast less than 15 minutes old, with an in-range index, a numeric value and a matching base profile that excludes the AC. A measured or forecast zero is valid. For the EOS `forecasts.total_load` input in Wh per 15-minute slot, use

```text
AC-aware slot Wh = (house base W excluding AC + forecast AC W) / 4
fallback slot Wh = original house profile W including AC / 4
```

Then add the existing EV and other separately scheduled components as usual. If either the AC-free base or the AC forecast is missing, use the fallback for that slot. For example, a 450 W base and an 800 W AC forecast yield 312.5 Wh. Supply that full-slot equivalent for the first quarter too when the EOS adapter shortens it to the remaining duration. Align the arrays with the adapter's local-midnight origin using timestamps, including on daylight-saving transition days. This sensor publishes the AC component for the adapter to consume. Enabling MPC does not edit the EOS package.
