# <img src="custom_components/climatiq/brand/icon.png" width="48" height="48" alt=""> ClimatIQ

<img align="right" width="290" src="docs/ac/room-card.png" alt="Living room at 22.3 °C with an indicator inside the comfort range">

**Room comfort and local heating control for single-split and multi-split air conditioners in Home Assistant.**

Set a comfort range for each room. See how warm it is by the sofa, adjust the indoor unit and tell ClimatIQ when the room feels cold or the fan sounds too loud.

- **One view per outdoor unit.** Group indoor units and see which rooms are outside their comfort range.
- **You're in control.** Manual setpoint and fan changes pause heating control for 30 minutes. Switching a unit off manually prevents automatic restarts until you return control.
- **Local by design.** The app plans and checks heating commands. The integration keeps device IDs and Home Assistant permissions local to Home Assistant.

**Experimental · Integration 0.22.0 · App 0.9.0** &nbsp; Setup starts without automatic commands. Use **Shadow control** to observe the real heating planner with the card controls locked.

[Feature overview](#feature-overview) · [Get started](#get-started) · [Try heating control](#try-heating-control)

## Get started

Use Home Assistant OS with Apps on an amd64 or aarch64 host. Your indoor units must already be available as `climate` entities.

### 1. Install the app

[![Add the ClimatIQ app repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fkreativmonkey%2Fclimatiq)

Confirm the repository, find **ClimatIQ** under **Settings → Apps**, then install and start it. The app includes the heating planner and command checks. It needs no Home Assistant token.

### 2. Install the integration

> **Coming from the earlier device integration?** The retired `ha-climatiq` component uses the same folder and domain. Back up Home Assistant and the old files, check dependencies and disable the old entry before installing. Keep it disabled for rollback. Create a fresh system after the restart. Existing installations of the ClimatIQ hub with room comfort sensors can update in place.

[![Open ClimatIQ in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=kreativmonkey&repository=climatiq&category=integration)

Download the custom integration and restart Home Assistant. If the repository is missing, add `https://github.com/kreativmonkey/climatiq` as a custom **Integration** repository in Marketplace or HACS. For a manual installation, copy [`custom_components/climatiq`](custom_components/climatiq) into your Home Assistant `config/custom_components/` directory and restart.

<br clear="right">

### 3. Connect your rooms

[![Add the ClimatIQ integration to Home Assistant](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=climatiq)

Create one entry per outdoor unit. Select its indoor units, check the suggested app URL and choose a comfort range for each room. If you have an external temperature sensor, use it to measure where you sit. Outdoor temperature and humidity improve the defrost estimate.

### 4. Add cards to your dashboard

Refresh Home Assistant, edit a dashboard and choose **Add card**. Search for **ClimatIQ** and pick a room or system from the dropdown. The visual editor cards follow your Home Assistant language. No YAML is needed.

| Card | What it shows |
| --- | --- |
| Room | Temperature and a marker in the comfort band. Tap to open [feedback and controls](docs/ac/room-dialog.png). |
| System | Shared outdoor conditions, optional defrost estimate and optional electricity readings. Each multi-split system appears once in the picker. |
| Flow | [Live equipment diagram](docs/ac/flow-card.png) with room temperatures, unit states, total power and today's energy. |

Select **ClimatIQ · Flow** in the visual editor. The centre shows the outdoor temperature between current system power and today's energy use. On a Sections dashboard, adjust the card height in **Layout** to give the connections more space. Large systems can scroll horizontally.

Tap the outdoor unit for system details or any indoor unit for its room dialog. Orange dots move toward rooms reporting heating. Blue dots reverse direction during reported cooling. A mode alone does not establish a heat flow. The markers show direction only. Motion respects reduced-motion preferences and can be turned off in the editor.

**Too cold right now?** Tap **Too cold** in the room dialog. With native control active, a direct tap asks for one heating step or an authorized start, even inside the comfort range. A fresh room reading, room and device limits, manual pauses, other rooms' comfort needs and the 15-minute system interval still apply. The request expires after 18 minutes at most or on reload. **Comfortable**, **Too warm** or removing that vote cancels a pending request. Commands already sent remain in effect. Automatic stops require a separate device selection permission.

After you raise or lower the setpoint, you can confirm “Too cold” or “Too warm” as a separate feedback action. Confirming this reason records a vote only. Shadow mode keeps feedback available and disables device controls.

To generate a whole dashboard automatically, paste this optional [template](custom_components/climatiq/dashboard.yaml) into the raw configuration editor of a new dashboard.

```yaml
strategy:
  type: custom:climatiq
```

#### Room history and MPC schedule

For a read-only German overview, create a panel view and add a manual card. Substitute your entity IDs. The four meters below use W, kWh, °C and EUR/kWh respectively.

```yaml
type: custom:climatiq-history-card
rooms:
  - name: Wohnzimmer
    entity: sensor.living_room_comfort
  - name: Büro
    entity: sensor.office_comfort
power: sensor.heat_pump_power
today: sensor.heat_pump_energy_today
outdoor: sensor.outdoor_temperature
price: sensor.electricity_price
```

Select a room and 6, 12 or 24 hours. Solid lines use the external thermometer and climate entity in Home Assistant History. Include both in Recorder. The shaded band uses the current comfort limits. Off periods hide idle device settings. Tap, hover or use the arrow keys to inspect values.

Dashed lines show the latest two-hour MPC plan. Each 15-minute interval starts with its device settings and ends with a predicted room temperature. The intermediate temperature line is interpolated. The plan updates as the controller runs. It is omitted from Recorder and disappears if unavailable or three minutes old. The dashboard never sends commands.

## Feature overview

**What decides the next heating command?** ClimatIQ checks the room temperature against your comfort range and looks for a sustained deviation with no recovery trend. It prioritizes the largest eligible deviation across indoor units. With economic heating enabled, it can also bring a heating step forward before a predicted comfort shortfall. You can use it with a fixed electricity tariff and without solar panels.

| Input or feature | What ClimatIQ does today | Affects automatic heating? |
| --- | --- | --- |
| External room temperature and trend | Checks whether a room needs more or less heat. | Yes |
| Room comfort limits and device setpoint | Adjusts the indoor unit by one supported step, usually 0.5 °C. | Yes |
| Device mode and start permission | Can start an approved unit after sustained cold. Other units can stay off. | Yes, opt-in |
| Fan assistance | Tries the next supported percentage when heating stalls, then restores the previous speed. | Yes, opt-in |
| Fan learning | Compares room response and metered electricity before, during and after a speed change. | Separate opt-in, unfavorable trials suppress repeats |
| Manual changes and device confirmation | Pauses control after user changes or a failed command confirmation. | Yes |
| Current outdoor temperature | Helps estimate defrost and predict room temperature. | Via optional economic heating |
| Outdoor humidity | Refines the defrost estimate. | No |
| Room humidity | Can improve the optional room temperature model. | Via optional economic heating |
| Ventilation airflow, supply and extract temperatures | Uses fresh readings in the optional model and reports missing inputs. | Via optional economic heating |
| Electrical power | Helps estimate compressor activity and predict room temperature. | Economic heating and fan learning |
| Electricity consumption and heating degree days | Compares daily use and consumption per heating degree day. | No |
| Compressor activity and defrost | Shows measured signals or estimates per outdoor unit. | Possible defrost or idle can veto fan increases |
| Comfort feedback | Learns a preferred range by time of day. | Native control uses that range. Noise or draft feedback blocks fan increases for 24 hours |
| Room temperature forecasts | Evaluates 30- and 60-minute predictions against actual readings. | Via optional economic heating |
| Sensor quality | Tracks typical reporting intervals and separates unchanged readings from late, missing and suspicious ones. | A suspected frozen room reading can block heating adjustments. |
| External sensor failure | Can undo a confirmed increase above the room band in single steps. | Only with native control and continued ownership |
| Learned device range | Suggests separate limits for raising and lowering the target from stable observations on at least three days. | Opt-in, can only narrow an authorized range |
| Weather, tariffs and PV | Shows current conditions, forecast lows, low-price periods and peak solar production per installation. | Via optional economic heating |

### Energy outlook

Choose **Reconfigure → Edit learning options only**. Each input is optional. Select a weather entity with an hourly forecast, a tariff in EUR/kWh, daily PV forecasts with time-stamped production (Solcast detailed forecasts) or a measured surplus sensor. The **Energy outlook** sensor reports coverage and missing sources. Times in its attributes use UTC.

### Heat now or wait?

**Comparison is automatic when the energy sources and a heating planner are configured.** In the learning options, **Allow economic heating decisions** separately authorizes early heating in native mode. It is off by default. Shadow mode never sends commands. Existing room limits, manual pauses and start permissions still apply.

MPC compares two hours of heating. Without permission to shift demand, it uses one price for the whole period and gives no credit for moving heating into sunny hours. With permission and a dynamic tariff or PV, it favors lower cost even if that uses slightly more electricity.

1. Choose hourly weather and a dynamic tariff or a fixed EUR/kWh price. Missing tariff intervals end the comparison. A configured dynamic tariff never silently falls back to a fixed price.
2. For PV, enter the expected household load excluding heating in kW and the feed-in payment in EUR/kWh. ClimatIQ subtracts that load from forecast production and values self-consumed electricity at the export income forgone. MPC adds fresh AC demand back to measured grid surplus before applying the cap. A measured surplus caps the current estimate and can fill the current slot if no solar forecast covers it. Without credible surplus it uses grid prices.
3. Select the outdoor unit's power meter. A measured electrical load is attributable to a room only when that unit alone is in heating mode. With multiple active heads or no fresh meter, the app may show a normalized 1 kW comparison. It cannot authorize preheating from that estimate.

The app compares a 15-minute heating interval now with equivalent heat at a predicted shortfall 30 or 60 minutes ahead. It adjusts for cooling observed during off periods and a bounded outdoor-temperature efficiency estimate. When cooling history is sparse it increases the required cost advantage. The calculation is a scenario estimate. A half-degree change does not guarantee a particular amount of heat, electricity or savings.

An eligible room must be in the lower half of its comfort range with a validated forecast reaching the lower limit. The current target and the proposed **+0.5 °C** must both be in range. Automatic preheating cannot start an idle unit, use additional setpoint margin or postpone a normal comfort correction. It is limited to once per hour per installation. After 15 minutes ClimatIQ requests the original target when the increase was confirmed, the device is unchanged, fresh readings permit it and no higher-priority correction intervenes. A manual change, loss of the device or a reload ends ownership. The last target can then remain in effect.

Check `economic_decision` on each room sensor. `advance` means early heating is economically favorable, `wait` means the predicted need can wait for normal control, and `hold` means no early action is justified. The separate `relay` field indicates whether a step was actually requested. Check `last_readback` for device confirmation. `saving_eur` and `extra_kwh` compare the two scenarios. Never sum them across repeated planning cycles as realized savings.

### When a room stops warming

Under **Reconfigure → Edit learning options only**, enable fan assistance with native heating. Choose a lower and upper percentage and local daytime hours. Defaults are 20–40% and 08:00–20:00. Both fan options start off. Only unambiguous percentage labels advertised by the device qualify. Auto and named speeds stay untouched.

For example, the room remains below 21.5 °C with the indoor unit already set to 24 °C. After 15 minutes of steady settings and about ten minutes of stalled readings, ClimatIQ can try 20% → 40% while keeping the target fixed. It requests the original speed after 15 minutes or earlier on recovery, failed room data, a noise complaint or possible defrost. A gain under 0.05 K delays the next assist for six hours. Manual changes take precedence. Check the actual speed after a communication failure or before disabling control, as restoration requires a confirmed change and a working connection.

**Optional learning trials** use up to 5% of eligible running time per outdoor unit. The first 15-minute trial needs five hours of credit-earning operation. One indoor unit must be heating alone with fresh outdoor temperature and measured system power. The room must be stable in the lower half of its comfort band with at least 0.25 K of margin on either side. Each trial compares 15 minutes before, 15 minutes at the next speed and 15 minutes after returning. These comparisons cannot establish causation or guarantee savings. Missing data, changed conditions or user intervention invalidate the comparison. Delayed returns count against the budget.

See the room sensor's `fan_decision` attribute for the reason, device readback, previous assistance and learning budget. A negative result blocks the same combination of room, speed pair, target and outdoor temperature bin. Positive results also retire that trial. Uncertain results require more observation before a retry.

### Predictive heating and load forecast

Enable native control first. Under **Reconfigure → Edit learning options only**, enable **Model predictive control (MPC)**. Use external room thermometers, outdoor temperature and a meter for the whole split system. Fan and economic permissions are separate. Turning MPC off restores the conventional controller and retains the learned model.

Every 30 seconds the integration considers eight 15-minute intervals for the complete installation. It compares holding the current settings with permitted changes, including one adjacent fan level or one device temperature step. It executes only the first move and checks the device echo. When the room is comfortably warm it can lower the fan, even if the previous speed was selected manually before control resumed. Quiet hours block increases but allow a quieter step down to the configured minimum. A quieter setting persists. Below the comfort target, MPC compares a temporary fan increase with the available setpoint steps. It can try the fan before the device reaches its maximum target. If a wall unit reads warm, MPC can raise the device setpoint above the comfort range while the room is below target. It uses only the configured raise allowance after stability checks and any learned restriction. After a confirmed increase, it requests the previous speed when the room reaches the comfort target or after 15 minutes, whichever comes first. Manual pauses, fan limits, feedback, defrost and the shared 15-minute change interval still apply. MPC can hold or adjust another room instead of making a conventional correction. An emergency correction takes priority if a sustained deviation is still outside the comfort range in the 30-minute forecast. It also takes priority if a predicted recovery is missed after 30 minutes or the room has spent more than 30 minutes below its range since it last returned to comfort. The conventional controller handles heat starts, explicit heat requests, sensor failures, protected returns and fallback when MPC is unavailable. MPC cannot switch a device off. An old power reading can support a forecast for up to 30 minutes. New predictive adjustments require a meter report no older than five minutes.

MPC aims for the middle of the comfort range or your learned target within that range. It penalizes only the shortfall inside the range. The weight is 3.2 times the squared shortfall in kelvin per hour. At 0.25 K below target, that adds 0.20 per hour to the score. Saving 500 W at €0.30/kWh saves only 0.15 per hour. This keeps steady temperatures near the target when the unit can deliver enough heat. If the room stays more than 0.25 K above target and has stopped cooling, MPC favors a step down that moves it toward the target. After cheaper heating raises the room above target, MPC can allow up to 0.5 K below target during later expensive intervals. The lower comfort limit still applies.

Longer cold spells weigh more. With a flat tariff, MPC favors lower consumption. It uses the configured price for ranking. If the flat price is missing or zero, it ranks consumption at €0.30/kWh. A real zero tariff still gives a zero euro total. With economic heating off, it averages available variable prices. When shifting is enabled, it adds a consumption penalty of 10% of the mean absolute price, at least €0.01/kWh. The combined energy weight is capped at €1/kWh to protect comfort at extreme prices. The cap, penalty and estimated prices never enter the displayed euro total.

The local model predicts room changes and one shared electrical load. It learns from observed settings and their transitions, including interactions between outdoor temperature, fan level and setpoint steps. A missing measurement leaves that target’s uncertainty unchanged. Older observations gradually lose weight. If the model becomes invalid, ClimatIQ saves a private copy under the .invalid suffix, starts fresh and reports `model_reset_invalid_state` in the decision. Sparse observations carry uncertainty. Historical associations do not demonstrate savings. Data survive a tariff change. A different sensor mapping starts a new model.

Each room sensor exposes the joint decision in `mpc_decision`. The two-hour energy and cost estimates describe one scenario for the whole installation. Do not sum values across rooms or cycles. A real fixed tariff is enough to show the euro total without PV or dynamic prices. With those sources, the total requires economic heating and complete prices. See [the EOS load interface](docs/EOS.md) for the quarter-hour power forecast and how to avoid counting the AC twice.

For migration, run `.venv/bin/python -m scripts.import_mpc ENTRY.json LEGACY.json SEED.json EXPORTS...` from the repository with the HA test environment. Supply a local, sanitized entry containing its `data` mapping, the former selection configuration and aligned five-minute gzip JSON exports in chronological order. Include `ac_power_w_age_min` for power samples. Samples older than five minutes or without an age are excluded from meter learning. Possible or active defrost breaks the training interval. Before first activation, place the generated file in `/config/climatiq_import/<entry_id>.mpc.json`. A saved model takes precedence over a seed. Only matching plant and sensor mappings are imported. Keep the files private.

### Away and vacation

Native installations expose four Home Assistant controls. Set **Return** to a future local date and time, then choose **Vacation**. Choose **Away** for shorter absences, with or without a deadline. Choosing **Home** cancels the trip and clears the deadline. Settings survive a restart and an expired trip returns to Home. Defaults are Home, an 18 °C setback floor and a 60-minute recovery budget for undated absences.

The controller keeps learning in Home mode. The comfort sensor exposes `building_model` and `occupancy_plan`. A temporary band can change only while away or on vacation. If the building has insufficient evidence, ClimatIQ keeps your usual comfort range. Only the existing local controller may send commands. Automatic heating starts still require your per-room permission.

See [the portable heating core](docs/HEATING_CORE.md) for running the JSON planner without Home Assistant, radiator support, forecast validation and limits.

### Planned features

| Feature | Intended use |
| --- | --- |
| Heating schedules | Optimize longer sequences of heating and recovery across multiple active indoor units. |
| Adaptive comfort and schedules | Learn time-of-day preferences and plan recovery after night setbacks within user limits. |

## How much electricity does heating take?

Select the optional sensors during setup or **Reconfigure** an existing system. The system card shows current power and compares today so far with yesterday. Home Assistant also exposes each reading as a sensor on the system device. For a multi-split, use one meter for the whole system. Its readings cannot tell you how much each room used.

| Input | What you get |
| --- | --- |
| Electrical power sensor (W, kW or MW) | Current electrical draw in W |
| Dedicated electricity meter (Wh, kWh or MWh) | Electricity used today and yesterday in kWh |
| Outdoor temperature | Heating degree days for each day in Kd |
| Meter and outdoor temperature | Electricity per heating degree day in kWh/Kd |

**What does kWh/Kd mean?** A heating degree day measures how cold it was and for how long. With a base of 22 °C and an outdoor temperature of 12 °C for 24 hours, the difference of 10 degrees gives 10 Kd. If the system used 11 kWh, that works out to **11 ÷ 10 = 1.1 kWh/Kd**. Only temperatures below the base contribute. The base defaults to 20 °C and is independent of your room setpoints.

A lower value means less electricity per degree day. Compare periods with the same building, meter, base and similar comfort. For a week, divide total kWh by total Kd across the same complete days. Mild days and early mornings can give unstable ratios. Sun, wind, defrosting, preheating and stored heat can shift the result. The meter includes standby and any cooling. Measuring COP would also require the heat delivered.

Daily values use Home Assistant Recorder's five-minute statistics and local midnight. Choose an energy sensor with state class `total` or `total_increasing`. The outdoor sensor needs mean statistics. A dash means the required data is missing or the ratio is undefined because there are no heating degree days. These readings work in shadow mode and do not change control decisions.

## How ClimatIQ learns your comfort range

Open a room and expand **Comfort learning and forecast**. Choose a starting range that usually feels comfortable. The controller can hold anywhere in this range. Its midpoint guides starts. In native mode the range shown on the card also guides heating and economic planning. Observation and shadow mode keep suggestions advisory. Validated room forecasts can influence the optional economic heating decision.

- **Time of day.** Explicit comfort reports count once per local day in each three-hour period. The last confirmed temperature report for that room and period wins. Native control shifts both limits by 0.5 °C after three cold votes in up to four reported days, or four consecutive warm votes on separate days. Each move needs new votes. A comfortable vote helps keep the current range. If the room is already too cold or too warm by the controller's own criteria, a matching report does not move the limits further. For example, 21.5–23 °C can become 22–23.5 °C in the morning. The room retains the same temperature span. The last 60 days of votes for your original settings determine the range, up to 1.5 °C warmer or 1 °C cooler, always within 16–28 °C. With no remaining evidence the original settings apply again. Noise and draft reports have no temperature vote. Remove a mistaken report in the dialog. The Home Assistant action `climatiq.reset_comfort` permanently clears the selected room's feedback.
- **Temperature forecast.** Each room learns from five-minute observations. The integration checks predictions 30 and 60 minutes later. It compares the error of holding the current reading with a basic model and a model that can also use outdoor temperature, system power, room humidity and ventilation. It displays a learned forecast only after validation on at least 12 separate windows. View `thermal_quality` on the comfort sensor for mean absolute errors in °C and the selected model. Home Assistant saves the training observations and validation errors every 30 minutes and on orderly shutdown or reload. Changes to sensor assignments or equipment can invalidate the saved model. Confirmed comfort reports are saved separately. See [local history import](docs/history.md).
- **Optional measurements.** Under **Ventilation and compressor**, add any available airflow, supply and extract temperature sensors. Use the actual outdoor unit's running and defrost signals for starts, runtime and defrost duration. A frequency sensor in Hz adds a separate measurement. Indoor unit heating mode alone cannot establish that the compressor is running.

Compressor counters cover the current integration session. A short cycle requires both a measured start and stop within the configured threshold (default 10 minutes). Runtime beyond the threshold counts only the excess minutes of each observed interval. Unknown periods add no time or starts. A reload or restart resets these counters.

## Can I estimate defrost without a compressor sensor?

Yes. The **system card** covers one outdoor unit, including all its indoor units. The integration loads the compact room tiles and their visual editors itself. After an update, reload any open dashboard once to pick up the new card module. No Mushroom installation is required.

| Available data | What ClimatIQ can show |
| --- | --- |
| Outdoor temperature | A weather-based estimate of defrost events **per compressor running hour**. Outdoor humidity refines the estimate. Missing humidity assumes saturated air. |
| Dedicated AC power meter | Estimated compressor activity after observing distinct idle and operating levels. When all heads stay in heating mode, repeated low-power periods can establish the idle level. A constant reading is insufficient. |
| Power and outdoor conditions | A short power dip following sustained heating can indicate **possible** defrost. Modulation and ordinary stops can look similar. |
| Optional hardware signals | A running signal takes priority over frequency, then power. A defrost signal takes priority over pattern recognition. Measured totals stay separate. |

With at least 45 minutes of usable activity in the last hour, the system projects the next hour under unchanged conditions. For example, 0.4 events per running hour at 50% duty gives **0.2 expected events**. This number gives neither an exact start time nor a calibrated probability. The estimate uses current weather and recent runtime. It does not call a weather forecast service or change heating commands.

The activity sensor exposes the data sources, observation time, duty fraction and estimated starts and short cycles. Reloading the integration resets calibration and counts. Check the meter covers only this AC system. Compare estimates with actual device telemetry where available before using them to draw conclusions about efficiency.

## Check the ventilation inputs

If you use mechanical ventilation, choose airflow, supply air **to the rooms** and extract air **from the rooms before heat recovery** on the same ventilation system. Exhaust air after heat recovery and sensors on a water heater measure a different air stream. Each input is optional.

Open the installation’s **Ventilation inputs** diagnostic sensor to check the selected entities, their status and the supply-minus-extract difference in kelvin. The sensor appears when at least one source is configured. The default age limit is ten minutes. Set a limit from 60 to 3600 seconds in the learning options. Late and expired optional readings are omitted from the forecast. Partial data can still contribute individual features. The combined airflow term requires all three readings. ClimatIQ evaluates an enhanced forecast only against earlier predictions with the same set of available inputs. Changing a sensor assignment starts a new validation period.

## When the unit and the room disagree

The **room comfort range** describes how warm you want the room to feel. The **device setpoint** is the target the indoor unit uses with its own sensor. The two sensors can read different temperatures.

An indoor unit near the ceiling can read warmer than a room sensor. A room below 21.5 °C may still need heat when the unit is set to 23 °C. With a comfort band of 21.5–22.5 °C, **Additional device setpoint range** of 1 K allows a single 0.5 K step to 23.5 °C. The upper room comfort limit stays at 22.5 °C. The same range applies below the lower limit when the room is too warm.

To allow lower targets without authorizing extra heat, set **Additional device setpoint reduction**. For a room range of 21–23 °C, a 1 K reduction allows a device target down to 20 °C. The room still needs to stay above 21 °C. The larger of the two allowances applies in the downward direction. Both default to zero.

Update the app first. Under **Reconfigure**, choose a separate room sensor and set the optional range per indoor unit in 0.5 K increments from 0 to 3 K. Zero keeps the original limits. Start with **Shadow control** and review the room history before enabling any device commands. This setting also applies if you later switch to native control.

ClimatIQ requires 15 minutes of stable device settings. With frequent reports, it also checks for at least five minutes outside the same comfort limit with no recovery trend. The rule for sensors that report on change is described below. It checks the device grid, hardware limits and the 16–30 °C envelope on every step. An older app keeps the original behavior. The room sensor exposes the configured range, the range used for that decision and the reason as `configured_setpoint_margin_c`, `effective_setpoint_margin_c` and `setpoint_margin_status`.

### What happens on restart?

If an indoor unit initially reports no target during setup, ClimatIQ blocks commands to that unit while Home Assistant restores its settings. The previous mode, target and fan setting must match exactly to resume immediately. After a minute of differing reports, the usual manual pause applies. Existing pauses, manual off holds and outstanding commands retain their protections.

### What if the room sensor stops reporting?

Native heating needs a separate room sensor. Some sensors report only when the temperature changes. ClimatIQ uses the time of the last report, even when the value hasn't changed.

- **Up to 5 minutes** — the planner uses recent reports to check demand and the direction of change.
- **Over 5 through 30 minutes** — control stays **Active**. ClimatIQ assumes the last plausible temperature observed while fresh in this session is unchanged. The room card shows its age and `room_sensor_quality.status` becomes `last_known`. If the room is outside its comfort band, a running heater can take one setpoint step in the appropriate direction, including within a configured device margin. A previous correction on that reading counts, even on another head sharing the sensor. A new report is required for another step, a start, economic preheating or a fan increase. The original timestamp stays intact and silence supplies no training data.
- **After 30 minutes** — temperature control stops using the reading. **Holding** can preserve the settings up to minute 45 if the same physical sensor sends at least two subsequent humidity reports at least two minutes apart with gaps of at most ten minutes. The reason is `sibling_activity`. Humidity indicates device activity only.

A detected 2 K rise at the heating unit during silence limits control to holding through minute 30 and prevents the extension. An unavailable or suspect sensor gets no grace period. A frozen sensor may go undetected without independent evidence.

Once the sensor has failed for five minutes and any hold has expired, the controller can reverse its own confirmed increases above the room band one step at a time. This requires an unchanged device, a working app and permission to control the unit. It stops at the original target or the room band. Manual changes, loss of device availability or a restart invalidate ownership of the increase. **The device can continue heating at its last setting.** The internal sensor never silently replaces the external one.

In the learning options, **adaptive range** can restrict the additional range further. Each direction requires independent evidence from at least three days. A direction without evidence gets zero extra range. Historical observations show how settings and temperatures coincided. They cannot establish optimal settings or grant control.

## Compare the planner with your current controller

Select **Shadow control** during setup or reconfiguration. Leave native heating control off. The integration requests an app decision every 30 seconds. Local automatic device selection runs only in Native mode. It never dispatches that decision or opens a manual pause. The room card disables temperature adjustments and hand-back. Comfort feedback stays available.

Use the room sensor's history to compare the actual setpoint (`shadow_observed_c`) with a proposed change (`shadow_setpoint_c`, signed difference in `shadow_step_c`). `control_step_c` shows the configured resolution. Proposals are independent snapshots. They can repeat while waiting for the actual room conditions to change. Shadow mode does not simulate device acknowledgements, manual overrides or cooldowns. A proposal is not evidence of energy savings.

**Auto** follows the indoor unit's reported step, typically 0.5 K. If a device rounds half degrees, choose **1 K** for that unit. Native control records the last requested and observed values under `last_readback` and pauses on a mismatch. A single unexpected reading does not change the setting.

## Try heating control

Start by checking the readings and recording comfort feedback. Home Assistant keeps individual votes local. To request heat through climatiq.feedback, send too_cold with both confirmed and request_heat set to true. Both default to false. The optional heating preview runs a separate simulation and can differ from actual commands.

1. Verify that each indoor unit accepts its advertised **0.5 or 1 °C** step. Choose a separate room temperature sensor for each controlled room and use Celsius in Home Assistant.
2. Open **Settings → Devices & services → ClimatIQ → Reconfigure → Switch control mode only**. Existing room assignments, sensors and comfort bands stay in place.
3. Choose **Shadow** to test. Under **Automatic heating start**, select only units that may switch from Off to Heat. Leave the list empty for setpoint adjustment only. An optional **Native enable signal** must be on for automatic commands. Use it to coordinate with another controller or maintenance switch.
4. Disable all other writers. Choose **Native**, review the device list, start permissions and enable signal, then confirm. ClimatIQ blocks heating if a unit is cooling or has an unknown operating mode. It cannot detect every third-party automation.
5. Check the first readback. To stop, switch back to **Shadow** before restoring the previous controller. This clears start permissions and leaves the current device settings in place.

ClimatIQ selects one adjustment per outdoor unit every 15 minutes at most. An automatic start needs at least five minutes of sustained cold without recovery. An explicit cold request supplies the demand directly. If needed, Home Assistant first sets a target near the middle of the comfort band while the unit is off. Only a matching readback and renewed demand permit the second call to switch to Heat. A shared room sensor cannot start another unit while one using that sensor is heating. Devices that cannot confirm a setpoint while off may need a manual start.

### Automatic device selection

On the final **Native** confirmation screen, select the indoor units that ClimatIQ may stop and restart. Only units with heating start permission are eligible. The selection starts empty, including after an upgrade. Use devices that report the target while off and can acknowledge a new target before switching to Heat.

- **Persistent overheating.** ClimatIQ prioritizes authorized target reductions. After at least 30 minutes in Heat, it may switch a unit off if the room stays above its range, a further reduction would exceed the configured limits and the other rooms have sufficient reserve.
- **Learning trials.** With recent outdoor temperature and whole-system power readings, ClimatIQ can try one fewer heating unit within the comfort range. This can include the last active unit when the building model needs cooling observations and all rooms have extra reserve. Confirmed off periods let the model learn heat loss. Comparable operating periods also inform later selection. This cannot prove energy savings.
- **Recovery.** After a confirmed automatic stop, falling temperature near the lower limit can trigger a restart before the room gets cold. A manual off takes precedence. Check **Settings → Repairs** for unconfirmed changes or revoked permissions. Returning to Shadow leaves devices in their current mode.

A room sensor exposes the proposed action in `selection_proposal`, the result in `last_readback` and the confirmed stop time in `auto_stopped_at`. See the [operating limits](docs/ac/INTEGRATION.md#automatische-ger%C3%A4teauswahl) for the observation windows and guard conditions.

### Follow the planner

Open **Settings → Apps → ClimatIQ → Log**. During control, each 30-second cycle shows the outdoor temperature, comfort counts and one line per unit in setup order. Times are UTC. The app logs temperatures and setpoints, without room names or entity IDs. Redact sensitive measurements before sharing logs.

| Log field | Meaning |
| --- | --- |
| `mode=shadow` | Planning only. Home Assistant cannot send these proposals. |
| `mode=native` | The integration checks the plan again before sending anything. |
| `status=hold` / `blocked` | No adjustment selected / the unit is ineligible or waiting. |
| `status=proposed` / `heat_start_proposed` | A suggested setpoint / start. |
| `readback_reported` | Home Assistant reported the result of a setpoint, preparation or mode change. Check `action` and `result`. |

**Upgrading from an earlier experiment?** The external hand-back adapter has been retired. Use **Reconfigure** to review the operating mode on older entries. An integration update cannot stop another controller. Leave native control disabled until you have stopped every other writer. Predictive energy scheduling and tariff optimization remain experimental goals.

## Documentation and development

[App and HTTP API](app/DOCS.md) · [Installation und Bedienung auf Deutsch](docs/ac/INTEGRATION.md) · [Report a problem](https://github.com/kreativmonkey/climatiq/issues)

With Nix flakes enabled, run the checks from the repository root. Setup downloads dependencies. The smoke test uses a temporary Home Assistant instance on localhost port 18173 and simulated devices.

```sh
nix develop -c just ha-setup
nix develop -c just ha-check
nix develop -c just ha-smoke
```

`nix develop -c just ha-package` builds the integration and app ZIP files under `dist/`.
