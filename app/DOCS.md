# ClimatIQ · 0.4.0

The heating planner now supports an optional device setpoint range for rooms with external sensors. Update the app before the integration. Existing clients can keep sending their original requests.

The app provides comfort assessment, a separate heating preview, and an opt-in heating planner with command validation. It has no Home Assistant credentials, entity IDs or service access. Only the HA integration relays validated temperature commands. No HA token is required.

## Installation

1. On Home Assistant OS, add `https://github.com/kreativmonkey/climatiq` under **Settings → Apps → Install app → ⋮ → Repositories**, then install and start ClimatIQ. The root `repository.yaml` makes this repository directly installable. No separate repository, branch or ZIP archive is needed. [Add repository](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fkreativmonkey%2Fclimatiq).
2. In Marketplace, add the same URL as a custom repository of type **Integration**, install ClimatIQ, and restart Home Assistant. Alternatively, copy `custom_components/climatiq` from the repository into `<config>/custom_components/climatiq` and restart HA.
3. Add ClimatIQ under **Settings → Devices & services**. Create one entry per outdoor unit and select all indoor units connected to it. A single installed app's internal address is suggested. Otherwise enter the backend URL on port 8099. No LAN port exposure is required.

The HTTP API has no authentication and is intended for a trusted internal network. Do not expose it to the Internet.

## Optional heating control

Control is off by default and can only be enabled through **Reconfigure** on an existing integration entry. Leave the AppDaemon status sensor unset and explicitly confirm that all other controllers for these devices are disabled. HA and devices must use °C. Each indoor unit needs a valid external room temperature sensor, a comfort band within 16–28 °C, single-target temperature support, reported device limits, and a 0.5 or 1 °C step.

The app plans and validates at most one temperature step per request for the whole system, using recent measurements, trend, comfort bounds, device limits and grid. The HA integration owns device identities, persistent pauses, command readback and the service relay. It rechecks the proposal and current state before calling only `climate.set_temperature`. Attempts are spaced at least 15 minutes apart. It does not turn devices on, change HVAC mode or adjust fans. Cooling or an unknown operating mode on any indoor unit blocks heating commands for the system. Missing prerequisites or an unavailable backend prevent new commands.

A detected manual change to mode, temperature or fan pauses that unit for 30 minutes. An expected device readback not received within 90 seconds also causes a pause. **Return to automation** releases only the matching current pause after saving it. It sends no device command. A subsequent regular update decides whether to act. Disabling native control or removing the integration stops its control but does not restore previous setpoints.

The existing heating preview is independent and never executes commands. Its proposal is not confirmation of a native control action. To migrate from the AppDaemon bridge, stop the old executor and remove its status-sensor coupling before enabling native control. Removing the integration does not stop an external executor.

## HTTP API v1

`GET /v1/health` reports the service and API version. `POST /v1/assess` returns comfort assessments and estimated defrosts per compressor operating hour. Temperatures are in °C. Use `null` for missing measurements.

```json
{"outdoor_c":3,"humidity_pct":90,"units":[{"room_c":21,"min_c":20,"max_c":22}]}
```

The response preserves the order of the indoor units.

```json
{"comfort":["within"],"defrost_per_hour":0.145}
```

Comfort values are `below`, `within`, `above`, or `unknown`. The defrost estimate applies once to the whole outdoor unit. Do not sum it across room cards. Without outdoor temperature it is unknown. Missing humidity uses a conservative saturation assumption. It does not detect actual defrost events or predict their timing.

`POST /v1/preview` calculates one stateless regulator preview per indoor unit. Sample ages are relative seconds. Responses preserve unit order and include `reason` and `setpoint_c` or `null`. Mode `other` blocks heating proposals for the whole system.

```json
{"outdoor_c":4,"units":[{"mode":"heat","min_c":21,"max_c":23,"setpoint_c":22,"device_min_c":16,"device_max_c":30,"step_c":0.5,"samples":[[300,20.5],[0,20.4]]}]}
```

`POST /v1/control` takes `request_id` (32 hexadecimal characters), `outdoor_c`, and `units` in the preview format with an additional required boolean `blocked` per unit. It returns the same request ID and either `command: null` or `command: {index, from_c, to_c}`. A command changes one already-heating unit by one reported step within both device limits and 16–30 °C. Planning requires reports at least 60 seconds apart within the last ten minutes. The newest must be at most five minutes old. The deviation must persist without a recovering trend. Among eligible units the largest deviation takes priority.

When `GET /v1/health` advertises `setpoint_margin: true`, the caller may include `setpoint_margin_c` per control unit. Omission or zero stops upward steps at the upper comfort limit and downward steps at the lower limit. A positive value (0.5 to 3 K in 0.5 K increments) extends those directional limits symmetrically. The caller must first observe stable device settings for 15 minutes. A step beyond the original limit also requires a continuous deviation spanning at least 300 seconds, measured back from the latest reading, with no gaps over 300 seconds. The ten-minute trend and freshness checks still apply. The endpoint is stateless and never executes commands. The HA integration owns timing, manual pauses and confirmation.
