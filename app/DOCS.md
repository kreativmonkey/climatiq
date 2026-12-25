# ClimatIQ app for Home Assistant

Follow heating proposals and device reports in the app log. Automatic heating starts require an explicit selection in the integration. Update the app before the integration.

The app provides comfort assessment, a separate heating preview, and an opt-in heating planner with command validation. It has no Home Assistant credentials, entity IDs or service access. Only the HA integration relays validated commands. No HA token is required.

If a room sensor fails, the integration can ask the app to validate a one-step reduction of a previously confirmed increase above the room band. The integration checks ownership and readback again before sending a command. Economic heating requires separate permission in the integration.

## Installation

1. On Home Assistant OS, add `https://github.com/kreativmonkey/climatiq` under **Settings → Apps → Install app → ⋮ → Repositories**, then install and start ClimatIQ. The root `repository.yaml` makes this repository directly installable. No separate repository, branch or ZIP archive is needed. [Add repository](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fkreativmonkey%2Fclimatiq).
2. In Marketplace, add the same URL as a custom repository of type **Integration**, install ClimatIQ, and restart Home Assistant. Alternatively, copy `custom_components/climatiq` from the repository into `<config>/custom_components/climatiq` and restart HA.
3. Add ClimatIQ under **Settings → Devices & services**. Create one entry per outdoor unit and select all indoor units connected to it. A single installed app's internal address is suggested. Otherwise enter the backend URL on port 8099. No LAN port exposure is required.

The HTTP API has no authentication and is intended for a trusted internal network. Do not expose it to the Internet.

## Optional heating control

Control is off by default and can only be enabled through **Reconfigure** on an existing integration entry. Explicitly confirm that all other controllers for these devices are disabled. HA and devices must use °C. Each indoor unit needs a valid external room temperature sensor, a comfort band within 16–28 °C, single-target temperature support, reported device limits, and a 0.5 or 1 °C step.

The app plans and validates at most one temperature step per request for the whole system, using recent measurements, trend, comfort bounds, device limits and grid. The HA integration owns device identities, persistent pauses, command readback and the service relay. It rechecks the proposal and current state before each call. Normal setpoint adjustments use `climate.set_temperature`. Heating starts are opt-in per unit. They can require a preparation call while off, followed by `climate.set_hvac_mode` after the target is confirmed and the planner reconfirms demand. These two calls count as one adjustment. Adjustments are at least 15 minutes apart. Cooling or an unknown operating mode on any indoor unit blocks heating commands for the system. Missing prerequisites or an unavailable backend prevent new commands.

A detected manual change to mode, temperature or fan pauses that unit for 30 minutes. Missing readback for 90 seconds also causes a pause. A manual shutdown or failed start on a start-enabled unit needs an explicit hand-back. **Return to automation** releases only the matching current pause after saving it. It sends no device command. A subsequent regular update decides whether to act. Disabling native control or removing the integration stops its control but does not restore previous setpoints.

The existing heating preview is independent and never executes commands. Its proposal is not confirmation of a native control action. Stop all other controllers before enabling native control. Removing the integration does not stop another controller.

## Live log

During normal polling, `assess` summarizes comfort across the installation. Each `control` request shows its mode and one line per unit, numbered from 1 in setup order. Times are UTC. Temperatures, targets and sample ages can reveal household activity. No HA names or entity IDs are sent. Health checks are silent.

The optional HTTP headers `X-ClimatIQ-Mode` and `X-ClimatIQ-Readback` carry diagnostics only. A proposal remains subject to local checks. A later `readback_reported` line relays the HA observation, with `action=prepare_heat` for the target while off and `action=start_heat` for the mode change. Reports are best effort and may be absent after a restart. The HA integration stores the most recent result locally.

## HTTP API v1

The server allows five seconds to read the entire request, including headers and body.

### Health and comfort assessment

`GET /v1/health` reports the service and API version. `POST /v1/assess` returns comfort assessments and estimated defrosts per compressor operating hour. Temperatures are in °C. Use `null` for missing measurements.

```json
{"outdoor_c":3,"humidity_pct":90,"units":[{"room_c":21,"min_c":20,"max_c":22}]}
```

The response preserves the order of the indoor units.

```json
{"comfort":["within"],"defrost_per_hour":0.145}
```

Comfort values are `below`, `within`, `above`, or `unknown`. The defrost estimate applies once to the whole outdoor unit. Do not sum it across room cards. Without outdoor temperature it is unknown. Missing humidity uses a conservative saturation assumption. It does not detect actual defrost events or predict their timing.

### Heating preview

`POST /v1/preview` calculates one stateless regulator preview per indoor unit. Sample ages are relative seconds. Responses preserve unit order and include `reason` and `setpoint_c` or `null`. Mode `other` blocks heating proposals for the whole system. The preview assumes a previous vote for an increase. A hot room already at the minimum keeps its setpoint. If the reported value there is off the device grid, the preview uses the lowest valid device setting. The planner never switches a unit off.

The preview can reduce the setpoint by up to 2 K when both the current temperature and the 10-minute prediction are at least 1.5 K above the band midpoint. The 15-minute trend must be rising. To check for sustained warmth, the regulator takes the median of readings from the last 10 minutes and one reading 10–15 minutes old. That median must also be at least 1.5 K above the midpoint.

```json
{"outdoor_c":4,"units":[{"mode":"heat","min_c":21,"max_c":23,"setpoint_c":22,"device_min_c":16,"device_max_c":30,"step_c":0.5,"samples":[[300,20.5],[0,20.4]]}]}
```

### Command validation

`POST /v1/control` takes `request_id` (32 hexadecimal characters), `outdoor_c`, and `units` in the preview format with an additional required boolean `blocked` per unit. It returns the same request ID and either `command: null` or `command: {index, from_c, to_c}`. A command changes one already-heating unit by one reported step within both device limits and 16–30 °C. Report timing follows the room sensor's cadence. Each unit may carry `report_interval_s`, the typical report interval Home Assistant learned for its sensor (0–1800 s or null), and `silence: "plausible"` when Home Assistant judged a quiet sensor unchanged; it then appends the last value at age 0 and the gap before it counts as contiguous. Without the interval, the planner uses the shortest interval between the unit's own reports. Standard trend-based planning requires reports at least 60 seconds apart within the trend window (ten minutes, or two report intervals for slower sensors). The newest must be at most 1.5 report intervals old (at least 60 s; 300 s while the interval is unknown). The deviation must persist without a recovering trend. Fresh comfort requests take priority over older reports. The largest deviation wins within each group.

For a running heater, HA can attest `last_known: true` when the last real report is over 300 and at most 1800 seconds old and the sensor is still valid. The planner uses that single temperature (5–35 °C) as unchanged. It can propose one step toward comfort outside the band. HA enforces one correction per report across units sharing a sensor and rechecks the age before sending. This flag cannot be combined with a start or economic step. The app log preserves the actual age.

ClimatIQ trusts the external room sensor. It can raise or lower the setpoint across the full device range within 16–30 °C. It follows the device’s step size. ClimatIQ learns each room sensor's typical report interval. Once a sensor misses three of its usual reports (at most 30 minutes; 30 minutes while the interval is still unknown), native control opens a Home Assistant Repairs issue. The next valid report clears it. The app accepts legacy v1 margin fields but ignores them. It ignores old rollback requests.

Integration 0.24 checks `GET /v1/health` every five minutes during control. Integration 0.27 sends `report_interval_s` and `silence` only when health advertises `report_interval: true`. It sends `full_range: true` at the top level of `POST /v1/control` only when the app advertises support. With the flag absent or false, a raise stops at the upper room limit and a reduction stops at the lower limit. A setpoint outside the band can still move back toward it. Each unit can include `head_c`, the indoor unit’s current temperature in °C. The planner stops lowering a setpoint that is already 1 K or more below that reading. A missing or null reading skips this check. Update both components to use the full range.

When health advertises `heat_start: true`, the caller may set `allow_heat_start: true` on an eligible off unit. For a sustained cold deviation over two contiguous report intervals and at least five minutes, where consecutive reports are at most 1.5 report intervals apart, the planner can return a command with an additional `hvac_mode` field equal to `heat`. The start target is the first device step at or above the midpoint of the comfort band, within that band.

## Economic planning

`POST /v1/economy` compares equivalent heating now and at first predicted demand. The adapter sends up to eight 15-minute slots, export compensation and anonymous room readings, forecast temperatures, electrical load and cooling rates. No entity IDs leave HA. Decisions include estimated costs in EUR, signed electrical energy difference in kWh and a reason. The model uses a bounded temperature-lift approximation and a retention factor derived from room cooling. A 1 kW normalized calculation can never authorize an advance.

When health advertises `economic_step: true`, `POST /v1/control` accepts an optional `economic_step` of `advance` or `return` after adapter checks. If an older planner rejects the request and does not advertise this capability, HA retries once without economic steps so comfort control can continue. It independently verifies the half-degree step, operating mode, samples and limits. It handles comfort corrections first. Only the HA adapter can relay a step and verify its ownership and readback. The app log distinguishes comparisons, proposals and readbacks.

## Fan decisions

With native fan control enabled, the integration can ask `POST /v1/fan` to check a stalled room or a separately authorized learning opportunity. The request contains only temperatures, relative sample ages and permitted actions. The app logs `assist`, `explore` or `hold`. These messages describe advice. The integration checks the local limits, selects the adjacent supported percentage, monitors device confirmation and requests a return. See `fan_decision` on the room sensor for the outcome. A manual change cancels automatic restoration. Wait for the previous speed before disabling the feature.
