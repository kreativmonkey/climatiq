# ClimatIQ Home Assistant integration

[Dashboard](#dashboard-cards) · [Feedback](#room-feedback-and-controls) · [Comfort](#how-climatiq-learns-your-comfort-range) · [Energy](#how-much-electricity-does-heating-take) · [Maintenance](#maintenance)

For installation and initial configuration, see [Get started in the README](../../README.md#get-started). ClimatIQ keeps Home Assistant entity IDs and permissions in Home Assistant. The app plans and validates heating steps. Only the integration sends commands. No Home Assistant token is required by the app.

## Dashboard cards

After installation or an update, refresh Home Assistant. In an editable dashboard choose **Add card**, search for **ClimatIQ**, and select a room or system in the visual editor. The card module is served by the integration. The editor follows the Home Assistant profile language.

- **Room card:** Shows the room temperature, comfort status and position within its comfort range. Tap it to open the room dialog. The picker follows the integration’s room association when entities are renamed.
- **System card:** Shows shared outdoor conditions and, optionally, defrost estimates and electricity readings. A multi-split system appears once.
- **ClimatIQ · Flow:** Shows an outdoor unit and its indoor units. Outdoor temperature appears between current power and today’s energy use. Unavailable readings show a dash. On a Sections dashboard, use **Edit card → Layout** to increase the height. Large systems can scroll horizontally. Tap the outdoor unit for system details or an indoor unit for its room dialog.

In the Flow card, orange markers move toward rooms reporting heating and blue markers reverse during reported cooling. A mode alone does not establish heat flow. The markers show direction only. Flow pauses during confirmed defrost or when the compressor is stopped. Animation can be disabled and respects the operating system’s reduced-motion preference.

For a new, empty dashboard, the optional dashboard strategy creates one view per system, with one system card and one room card per indoor unit. Do not replace an existing dashboard configuration with it. See the [dashboard template](../../custom_components/climatiq/dashboard.yaml).

For a manual room card, replace the example entity with your ClimatIQ comfort sensor.

```yaml
type: custom:climatiq-card
entity: sensor.living_room_comfort
```

For a system card, use `type: custom:climatiq-system-card`. Any comfort sensor belonging to the system can be its `entity`. System card options can hide defrost with `show_defrost: false` or electricity metrics with `show_metrics: false`.

### Why is ClimatIQ doing this?

**ClimatIQ · Warum?** explains one room in plain language: what ClimatIQ is doing, why, and what it has learned. Pick the room in the visual editor or add the card manually. It follows your Home Assistant language and never sends commands.

```yaml
type: custom:climatiq-why-card
entity: sensor.living_room_comfort
```

- **Planning paused:** If an input is missing, the card says so at the top and names the sensor, for example a power meter without a current reading.
- **Expected temperature:** The dashed line shows the current plan. Without one, it shows the room forecast if the units carry on as they are. Neither is a measurement.
- **Forecast accuracy:** The card compares the forecast one hour ahead with assuming no change, and says when the forecast is no better. These figures do not apply to the plan, which uses a separate model.
- **Short cycles:** Once ClimatIQ has [observed short cycles](../heating.md#observing-short-cycles) on this unit, the card lists that as something learned. It is a past observation and does not mean that the unit is cycling now.

### Room history and MPC schedule

The read-only history card currently displays its controls in German. To compare recorded temperatures with the model predictive control (MPC) plan, create a panel view and add a manual card. Substitute your entity IDs. The four meters below use W, kWh, °C and EUR/kWh respectively.

```yaml
type: custom:climatiq-history-card
rooms:
  - name: Living room
    entity: sensor.living_room_comfort
  - name: Office
    entity: sensor.office_comfort
power: sensor.heat_pump_power
today: sensor.heat_pump_energy_today
outdoor: sensor.outdoor_temperature
price: sensor.electricity_price
```

Select a room and 6, 12 or 24 hours. Include the climate entity in Recorder for setpoint and fan history. If you use an external thermometer, include it in Recorder for room temperature history. Otherwise the card shows the indoor unit’s own temperature as **Device reading**. The card follows your Home Assistant language, number format and time zone settings. The shaded band uses the current comfort limits. Off periods hide idle device settings. Tap, hover or use the arrow keys to inspect values.

Dashed lines show the latest two-hour MPC plan. Each 15-minute interval starts with its device settings and ends with a predicted room temperature. The intermediate temperature line is interpolated. The plan updates as the controller runs. It is omitted from Recorder and disappears if unavailable or three minutes old. The history card never sends commands.

## Room feedback and controls

The room dialog lets occupants record **Too cold**, **Too warm**, **Comfortable**, **Too loud**, or **Draft**. Home Assistant stores up to 500 recent entries per system locally. Entries include the device identifier, local timestamp with UTC offset, room temperature and comfort limits. Removing the integration entry removes this history. Home Assistant may retain its own logs independently.

When native heating control is active, a direct **Too cold** vote can request one heating step or an authorized start, even inside the comfort range. A fresh room reading, configured limits, manual pauses, start confirmation and the 15-minute interval between system decisions still apply. Normal control demand takes priority. Requests expire within 18 minutes or on reload. **Comfortable**, **Too warm**, or removing the vote cancels a pending request. Commands already sent remain in effect. Automatic stops require separate device authorization. A confirmation after manually changing the setpoint records feedback only. Fan changes are not interpreted as comfort feedback.

The plus and minus controls adjust the existing climate entity when its step size, single setpoint and active heating or cooling mode are known. A manual change can pause automation. If the step size is unavailable, use **Device details** and the native climate controls.

To request heat with the `climatiq.feedback` action, send `feedback: too_cold` with both `confirmed` and `request_heat` set to `true`. Both default to `false`.

## How ClimatIQ learns your comfort range

Open a room and expand **Comfort learning and forecast**. Choose a starting range that usually feels comfortable. The controller can hold anywhere in this range. Its midpoint guides starts. In native mode the range shown on the card also guides heating and economic planning. Observation and shadow mode keep suggestions advisory. Validated room forecasts can influence the optional economic heating decision.

- **Time of day.** Explicit comfort reports count once per local day in each three-hour period. The last confirmed temperature report for that room and period wins. Native control shifts both limits by 0.5 °C after three cold votes in up to four reported days, or four consecutive warm votes on separate days. Each move needs new votes. A comfortable vote helps keep the current range. If the room is already too cold or too warm by the controller's own criteria, a matching report does not move the limits further. For example, 21.5–23 °C can become 22–23.5 °C in the morning. The room retains the same temperature span. The last 60 days of votes for your original settings determine the range, up to 1.5 °C warmer or 1 °C cooler, always within 16–28 °C. With no remaining evidence the original settings apply again. Noise and draft reports have no temperature vote. Remove a mistaken report in the dialog. The Home Assistant action `climatiq.reset_comfort` permanently clears the selected room's feedback.
- **Temperature forecast.** Each room learns from five-minute observations. The integration checks predictions 30 and 60 minutes later. It compares the error of holding the current reading with a basic model and a model that can also use outdoor temperature, system power, room humidity and ventilation. It displays a learned forecast only after validation on at least 12 separate windows. View `thermal_quality` on the comfort sensor for mean absolute errors in °C and the selected model. Home Assistant saves the training observations and validation errors every 30 minutes and on orderly shutdown or reload. Changes to sensor assignments or equipment can invalidate the saved model. Confirmed comfort reports are saved separately. See [local history import](../history.md). If the checkpoint format or installation ID does not match, ClimatIQ saves a copy with the suffix `.rejected` and starts fresh. The room sensor reports `checkpoint_mismatch` in `thermal_history`.

## Shadow control and heating preview

See [Heating control](../heating.md) for mode selection, start permissions and troubleshooting.

ClimatIQ trusts the external room sensor. It can raise or lower the setpoint across the full device range within 16–30 °C. It follows the device’s step size. ClimatIQ learns each room sensor's typical report interval. Once a sensor misses three of its usual reports (at most 30 minutes; 30 minutes while the interval is still unknown), native control opens a Home Assistant Repairs issue. The next valid report clears it.

Setup starts without automatic commands. **Shadow control** observes the live heating planner while keeping card controls locked. The optional heating preview calculates one room-controller step per request toward the middle of the comfort range. It uses current readings, device limits and the reported setpoint step. Cooling, or an unclear mode on any indoor unit, blocks preview for the whole system. Preview sends no commands and has no persistent learning state. It can differ from the live controller, which checks confirmed steps and individual limits.

## Compressor and defrost estimates

Under **Ventilation and compressor**, add any available airflow, supply and extract temperature sensors. Use the actual outdoor unit's running and defrost signals for starts, runtime and defrost duration. A frequency sensor in Hz adds a separate measurement. Indoor unit heating mode alone cannot establish that the compressor is running.

Compressor counters cover the current integration session. A short cycle requires both a measured start and stop within the configured threshold (default 10 minutes). Runtime beyond the threshold counts only the excess minutes of each observed interval. Unknown periods add no time or starts. A reload or restart resets these counters.

For multi-split equipment, defrost estimation is shared per outdoor unit. A single-split room card can also show the weather-dependent rate.

Without a compressor sensor, configure electrical power for the entire air-conditioning system. A whole-home meter will distort the estimate. ClimatIQ learns idle and operating power during transitions or from repeated, clearly separated low-power periods in heating mode. It uses no fixed watt threshold. Unless idle power was measured while switched off, a stop must also fall below half the lowest steady power of that run, so low output does not count as a stop. If power remains steady, calibration is unavailable, modes are mixed or readings are stale, the estimate stays unknown. A direct operating signal takes precedence over frequency and power.

In suitable weather, a short power drop after at least ten minutes of operation may indicate defrost. Such an estimate lasts at most five minutes. Another drop within ten minutes of the last one counts as a stop. Modulation and shutdown can look similar. Only a direct defrost signal confirms the event. The activity sensor separates estimates and their source from measured counters. Calibration and counters restart when the integration loads.

The weather-dependent rate is per compressor run-hour. If outdoor humidity is unavailable, saturated air is assumed. When at least 45 usable minutes exist in the last hour, the rate is scaled by the observed run fraction. It represents the expected count for the next hour under unchanged weather and operation, not a percentage or an exact next-event time.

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

### Compare systems and weeks

Set the heated floor area in m² to compare Wh/(m²·Kd). Use the same base temperature, similar comfort levels and equivalent meter coverage. This measure includes the building and its occupants as well as the equipment.

The weekly report compares seven complete local days with consumption predicted from heating degree days over the preceding 28 days. It can extend the reference period to 56 days. It needs at least 14 complete heating days and enough variation in comparable weather. Missing measurements stay missing.

Positive percentages mean lower use than expected. `within_validation_error` means the difference falls within typical prediction error, estimated by leaving out one reference day at a time. Occupancy, sunlight and other loads can all affect the result.

### Read the comfort metrics

The system card shows time within the effective comfort range while home. The 24-hour sensors count a shared thermometer once, using the overlap of its rooms’ ranges. Coverage excludes gaps, stale readings and conflicting ranges. Check `home` and `away` separately. Half an hour at 2 K below the minimum adds 1 K·h of cold exposure. The longest continuous shortfall is shown in minutes.

## Check the ventilation inputs

If you use mechanical ventilation, choose airflow, supply air **to the rooms** and extract air **from the rooms before heat recovery** on the same ventilation system. Exhaust air after heat recovery and sensors on a water heater measure a different air stream. Each input is optional.

Open the installation’s **Ventilation inputs** diagnostic sensor to check the selected entities, their status and the supply-minus-extract difference in kelvin. The sensor appears when at least one source is configured. The default age limit is ten minutes. Set a limit from 60 to 3600 seconds in the learning options. Late and expired optional readings are omitted from the forecast. Partial data can still contribute individual features. The combined airflow term requires all three readings. ClimatIQ evaluates an enhanced forecast only against earlier predictions with the same set of available inputs. Changing a sensor assignment starts a new validation period.

## Model and forecast accuracy

The building model can include central or decentralized ventilation measurements. ClimatIQ models their thermal effect but does not control ventilation. See [ventilation assumptions and calculation](../HEATING_CORE.md#ventilation).

With native MPC control and a dedicated system electricity meter, the virtual thermostat comparison runs automatically. Every 15 minutes it simulates a simple thermostat targeting the midpoint of the active comfort range, using the available fan setting near 40%. Authorized automatic starts are respected. It uses current outdoor and ventilation data, advances its own room temperatures for up to an hour, then restarts from measured conditions. It sends no commands and does not change learning data. See [comparison method and limits](../HEATING_CORE.md#virtual-thermostat).

The system card’s forecast accuracy reports mean absolute error between forecasts and measurements. Lower is better. Sensors start without historical samples. Metrics cover setpoint and fan changes, heating-off periods, system electricity use and recovery time after setbacks. At twelve observations, the card compares the model with simply extending the last reading. This measures forecast accuracy, not energy savings. See [event-based accuracy calculations](../HEATING_CORE.md#forecast-accuracy-by-event).


## Maintenance

- **Connection loss.** The integration polls every 30 seconds. If the comfort sensor becomes unavailable, check that the app is running and the URL is reachable. Updates resume when the connection recovers.
- **Room changes.** Use **Reconfigure** to add indoor units. In the room setup, change sensor assignments and comfort limits, remap a renamed unit or remove it.
- **Removal.** Check actual device settings first. Remove dashboard cards, then the integration entries. Stop the app once no entries need it. For a manual installation, remove `custom_components/climatiq` and restart Home Assistant. Removing the integration leaves device settings in place.
