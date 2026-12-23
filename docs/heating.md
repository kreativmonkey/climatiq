# Heating control

[Integration setup](../README.md#get-started) · [Native heating](#enable-native-heating) · [Automatic stops](#automatic-device-selection) · [Sensor failures](#what-if-the-room-sensor-stops-reporting) · [App log](#follow-the-planner)

## Compare the planner with your current controller

Select **Shadow control** during setup or reconfiguration. Leave native heating control off. The integration requests an app decision every 30 seconds. Shadow never sends these proposals to devices or starts a manual pause. It does not simulate Native’s automatic device selection. The room card disables temperature adjustments and hand-back. Comfort feedback stays available.

Use the room sensor's history to compare the actual setpoint (`shadow_observed_c`) with a proposed change (`shadow_setpoint_c`, signed difference in `shadow_step_c`). `control_step_c` shows the configured resolution. Proposals are independent snapshots. They can repeat while waiting for the actual room conditions to change. Shadow mode does not simulate device acknowledgements, manual overrides or cooldowns. A proposal is not evidence of energy savings.

**Auto** follows the indoor unit's reported step, typically 0.5 K. If a device rounds half degrees, choose **1 K** for that unit. Native control records the last requested and observed values under `last_readback` and pauses on a mismatch. A single unexpected reading does not change the setting.

## Enable native heating

Home Assistant and the devices must use °C. Each indoor unit needs a single target, reported limits, a valid external thermometer and a comfort range within 16–28 °C.

1. Verify that each indoor unit accepts its advertised **0.5 or 1 °C** step. Choose a separate room temperature sensor for each controlled room and use Celsius in Home Assistant.
2. Open **Settings → Devices & services → ClimatIQ → Reconfigure → Switch control mode only**. Existing room assignments, sensors and comfort bands stay in place.
3. Choose **Shadow** to test. An optional **Native enable signal** must be on at confirmation and for automatic commands. Use it to coordinate with another controller or maintenance switch.
4. Disable other controllers and automations that send commands to these units. Choose **Native**. Under **Automatic heating start**, select only units that may switch from Off to Heat. Leave the list empty for setpoint adjustment only. Review the device list, start permissions and enable signal, then confirm. ClimatIQ blocks heating if a unit is cooling or has an unknown operating mode. It cannot detect every third-party automation.
5. Check the first readback. To stop, switch back to **Shadow** before restoring the previous controller. Both Shadow and monitoring clear start permissions and leave the current device settings in place. ClimatIQ also clears old permissions when it loads either mode. To allow starts again, use **Switch control mode only** and choose **Native**.

ClimatIQ selects one adjustment per outdoor unit every 15 minutes at most. An automatic start needs at least five minutes of sustained cold without recovery. An explicit cold request supplies the demand directly. If needed, Home Assistant first sets a target near the middle of the comfort band while the unit is off. Only a matching readback and renewed demand permit the second call to switch to Heat. A shared room sensor cannot start another unit while one using that sensor is heating. Devices that cannot confirm a setpoint while off may need a manual start.

### Automatic device selection

On the final **Native** confirmation screen, select the indoor units that ClimatIQ may stop and restart. Only units with heating start permission are eligible. The selection starts empty, including after an upgrade. Use devices that report the target while off and can acknowledge a new target before switching to Heat.

Possible or confirmed defrost suspends automatic selection, including early restarts. The controller checks all rooms and shared thermometers before changing the active units.

| Reason | Conditions |
| --- | --- |
| Persistent overheating | Setpoint reductions take priority. A stop requires at least 30 minutes in Heat, five minutes above the band and a projected overshoot in 30 minutes. Gaps over five minutes interrupt the check. If adaptive limits block a configured reduction, the overshoot must persist for 30 minutes. Outside the fan hours (08:00 to 20:00 by default), the room must exceed the upper limit by more than 1 °C. Hours of 0–24 disable this night restriction. After a restart, ClimatIQ waits at least two hours before stopping that unit for overheating again. An ignored stop starts the same wait when the unit returns to normal control. Repeated cycles double the wait up to eight hours. It resets after 24 hours without an overheat stop. |
| Learning trial | Fresh room, outdoor and system power readings, 30 minutes of comparison data, at least 0.6 K of projected reserve in every room and 24 hours since the last automatic stop. Stopping the last heater requires 1 K of reserve, fewer than 24 passive model windows and outdoor air at least 3 K colder than the room. |
| Lower measured power | At least 30 minutes for each combination, a difference of at least 5% and 20 W, 0.3 K of reserve and two hours since the last automatic stop. The controller checks projected cooling over two hours. |
| Early restart | At least 15 minutes after an automatic stop, the temperature is falling, within 0.3 K of the lower limit and expected to reach it within 30 minutes. If the room is already below the lower limit and will not reach it within 30 minutes at its current rate, the restart takes priority over a normal correction elsewhere. An unconfirmed restart yields that priority for the next 15-minute slot. A trial ending does not itself trigger a restart. |

The controller compares one change at a time. For each combination and 3 K outdoor temperature band it keeps up to twelve separate ten-minute windows over 14 days. Room mappings, comfort limits, setpoints and fan levels must match. A settings change or a power measurement gap over 75 seconds invalidates the window. Shared power readings cannot establish per-room consumption or prove savings.

Check `selection_proposal`, `last_readback` and `auto_stopped_at` (the observed automatic stop time) on the comfort sensor. Partial or late device reports, fan reports while off and a Home Assistant restart do not cancel automatic recovery. A manual off takes precedence. If a change goes unconfirmed or permission is withdrawn after a stop, check **Settings → Repairs** and switch the unit on manually if needed.

## Manual changes and pauses

Changing mode, target or fan speed manually pauses control for 30 minutes. Missing confirmation after 90 seconds also causes a pause. A manual shutdown or failed automatic start requires explicit hand-back on a start-enabled unit. **Return to automation** clears the current pause. The next cycle checks demand before sending any command.

## When the unit and the room disagree

The **room comfort range** describes how warm you want the room to feel. The **device setpoint** is the target the indoor unit uses with its own sensor. The two sensors can read different temperatures.

An indoor unit near the ceiling can read warmer than a room sensor. A room below 21.5 °C may still need heat when the unit is set to 23 °C. With a comfort band of 21.5–22.5 °C, **Additional device setpoint range** of 1 K allows a single 0.5 K step to 23.5 °C. The upper room comfort limit stays at 22.5 °C. The same range applies below the lower limit when the room is too warm.

To allow lower targets without authorizing extra heat, set **Additional device setpoint reduction**. For a room range of 21–23 °C, a 1 K reduction allows a device target down to 20 °C. The room still needs to stay above 21 °C. The larger of the two allowances applies in the downward direction. Both default to zero.

Under **Reconfigure**, choose a separate room sensor and set the optional range per indoor unit in 0.5 K increments from 0 to 3 K. Zero keeps the original limits. Start with **Shadow control** and review the room history before enabling any device commands. This setting also applies if you later switch to native control.

ClimatIQ requires 15 minutes of stable device settings. With frequent reports, it also checks for at least five minutes outside the same comfort limit with no recovery trend. The rule for sensors that report on change is described below. It checks the device grid, hardware limits and the 16–30 °C envelope on every step. The room sensor exposes the configured range, the range used for that decision and the reason as `configured_setpoint_margin_c`, `effective_setpoint_margin_c` and `setpoint_margin_status`.

### What happens on restart?

While Home Assistant marks an indoor unit as assumed or restored, the room sensor shows `unverified_device` in `automation_reason`. Control stays blocked and any manual pause remains visible. ClimatIQ waits for a verified report before sending a command or confirming a change. A matching verified report within 90 seconds confirms the command without a manual pause.

If an indoor unit initially reports no target during setup, ClimatIQ blocks commands to that unit while Home Assistant restores its settings. The previous mode, target and fan setting must match exactly to resume immediately. After a minute of differing reports, the usual manual pause applies. Existing pauses, manual off holds and outstanding commands retain their protections. If a stop was pending during downtime, ClimatIQ can mistake a manual off for its own stop. It accepts an off report for up to five minutes after the 90-second readback deadline and treats a later off as manual.

### What if the room sensor stops reporting?

Native heating needs a separate room sensor. Some sensors report only when the temperature changes. ClimatIQ uses the time of the last report, even when the value hasn't changed.

- **Up to 5 minutes** — the planner uses recent reports to check demand and the direction of change.
- **Over 5 through 30 minutes** — control stays **Active**. ClimatIQ assumes the last plausible temperature observed while fresh in this session is unchanged. The room card shows its age and `room_sensor_quality.status` becomes `last_known`. If the room is outside its comfort band, a running heater can take one setpoint step in the appropriate direction, including within a configured device margin. A previous correction on that reading counts, even on another head sharing the sensor. A new report is required for another step, a start, economic preheating or a fan increase. The original timestamp stays intact and silence supplies no training data.
- **After 30 minutes** — temperature control stops using the reading. **Holding** can preserve the settings up to minute 45 if the same physical sensor sends at least two subsequent humidity reports at least two minutes apart with gaps of at most ten minutes. The reason is `sibling_activity`. Humidity indicates device activity only.

A detected 2 K rise at the heating unit during silence limits control to holding through minute 30 and prevents the extension. An unavailable or suspect sensor gets no grace period. A frozen sensor may go undetected without independent evidence.

Once the sensor has failed for five minutes and any hold has expired, the controller can reverse its own confirmed increases above the room band one step at a time. This requires an unchanged device, a working app and permission to control the unit. It stops at the original target or the room band. Manual changes, loss of device availability or a restart invalidate ownership of the increase. **The device can continue heating at its last setting.** The internal sensor never silently replaces the external one.

In the learning options, **adaptive range** can restrict the additional range further. Each direction requires independent evidence from at least three days. A direction without evidence gets zero extra range. Historical observations show how settings and temperatures coincided. They cannot establish optimal settings or grant control.

## Follow the planner

Open **Settings → Apps → ClimatIQ → Log**. During control, each 30-second cycle shows the outdoor temperature, comfort counts and one line per unit in setup order. Times are UTC. The app logs temperatures and setpoints, without room names or entity IDs. Redact sensitive measurements before sharing logs.

| Log field | Meaning |
| --- | --- |
| `mode=shadow` | Planning only. Home Assistant cannot send these proposals. |
| `mode=native` | The integration checks the plan again before sending anything. |
| `status=hold` / `blocked` | No adjustment selected / the unit is ineligible or waiting. |
| `status=proposed` / `heat_start_proposed` | A suggested setpoint / start. |
| `readback_reported` | Home Assistant reported the result of a setpoint, preparation or mode change. Check `action` and `result`. |

For a two-step start, look for `action=prepare_heat` and then `action=start_heat`. Check for `result=confirmed` on each step. See the [app log reference](../app/DOCS.md#live-log) for details.
