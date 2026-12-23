# Planning and energy

Start with [heating control](heating.md) to check device permissions. These options apply to one outdoor unit and its indoor units.

[Energy inputs](#energy-outlook) · [Early heating](#heat-now-or-wait) · [Fan assistance](#when-a-room-stops-warming) · [Predictive control](#predictive-heating-and-load-forecast) · [Absences](#away-and-vacation)

## Energy outlook

Choose **Reconfigure → Edit learning options only**. Each input is optional. Select a weather entity with an hourly forecast, a tariff in EUR/kWh, daily PV forecasts with time-stamped production (Solcast detailed forecasts) or a measured surplus sensor. The **Energy outlook** sensor reports coverage and missing sources. Times in its attributes use UTC.

## Heat now or wait?

**Comparison is automatic when the energy sources and a heating planner are configured.** In the learning options, **Allow economic heating decisions** separately authorizes early heating in native mode. It is off by default. Shadow mode never sends commands. Existing room limits, manual pauses and start permissions still apply.

MPC compares two hours of heating. Without permission to shift demand, it uses one price for the whole period and gives no credit for moving heating into sunny hours. With permission and a dynamic tariff or PV, it favors lower cost even if that uses slightly more electricity.

1. Choose hourly weather and a dynamic tariff or a fixed EUR/kWh price. Missing tariff intervals end the comparison. A configured dynamic tariff never silently falls back to a fixed price.
2. For PV, enter the expected household load excluding heating in kW and the feed-in payment in EUR/kWh. ClimatIQ subtracts that load from forecast production and values self-consumed electricity at the export income forgone. MPC adds fresh AC demand back to measured grid surplus before applying the cap. A measured surplus caps the current estimate and can fill the current slot if no solar forecast covers it. Without credible surplus it uses grid prices.
3. Select the outdoor unit's power meter. A measured electrical load is attributable to a room only when that unit alone is in heating mode. With multiple active heads or no fresh meter, the app may show a normalized 1 kW comparison. It cannot authorize preheating from that estimate.

The app compares a 15-minute heating interval now with equivalent heat at a predicted shortfall 30 or 60 minutes ahead. It adjusts for cooling observed during off periods and a bounded outdoor-temperature efficiency estimate. When cooling history is sparse it increases the required cost advantage. The calculation is a scenario estimate. A half-degree change does not guarantee a particular amount of heat, electricity or savings.

An eligible room must be in the lower half of its comfort range with a validated forecast reaching the lower limit. The current target and the proposed **+0.5 °C** must both be in range. Automatic preheating cannot start an idle unit, use additional setpoint margin or postpone a normal comfort correction. It is limited to once per hour per installation. After 15 minutes ClimatIQ requests the original target when the increase was confirmed, the device is unchanged, fresh readings permit it and no higher-priority correction intervenes. A manual change, loss of the device or a reload ends ownership. The last target can then remain in effect.

Check `economic_decision` on each room sensor. `advance` means early heating is economically favorable, `wait` means the predicted need can wait for normal control, and `hold` means no early action is justified. The separate `relay` field indicates whether a step was actually requested. Check `last_readback` for device confirmation. `saving_eur` and `extra_kwh` compare the two scenarios. Never sum them across repeated planning cycles as realized savings.

## When a room stops warming

Under **Reconfigure → Edit learning options only**, enable fan assistance with native heating. Choose a lower and upper percentage and local daytime hours. Defaults are 20–40% and 08:00–20:00. Both fan options start off. **Too loud** or **Draft** feedback blocks increases for 24 hours. Only unambiguous percentage labels advertised by the device qualify. Auto and named speeds stay untouched.

For example, the room remains below 21.5 °C with the indoor unit already set to 24 °C. After 15 minutes of steady settings and about ten minutes of stalled readings, ClimatIQ can try 20% → 40% while keeping the target fixed. It requests the original speed after 15 minutes or earlier on recovery, failed room data, a noise complaint or possible defrost. A gain under 0.05 K delays the next assist for six hours. Manual changes take precedence. Check the actual speed after a communication failure or before disabling control, as restoration requires a confirmed change and a working connection.

**Optional learning trials** use up to 5% of eligible running time per outdoor unit. The first 15-minute trial needs five hours of credit-earning operation. One indoor unit must be heating alone with fresh outdoor temperature and measured system power. The room must be stable in the lower half of its comfort band with at least 0.25 K of margin on either side. Each trial compares 15 minutes before, 15 minutes at the next speed and 15 minutes after returning. These comparisons cannot establish causation or guarantee savings. Missing data, changed conditions or user intervention invalidate the comparison. Delayed returns count against the budget.

See the room sensor's `fan_decision` attribute for the reason, device readback, previous assistance and learning budget. Trials end after five minutes without a fresh room reading. A negative result blocks the same combination of room, speed pair, target and outdoor temperature bin. Positive results also retire that trial. Uncertain results require more observation before a retry. This still applies without a power reading. If outdoor temperature is missing, a negative result in any outdoor bin blocks that combination.

For each trial, ClimatIQ compares the trial and recovery periods with twice the baseline period. A gain of at least 0.10 K with at most 5% extra energy, or at least 5% less energy with at most 0.04 K less warming, counts as positive. At least 10% extra energy without 0.10 K of additional warming counts as negative. The controller tries each combination at most four times.

## Predictive heating and load forecast

Enable native control first. Under **Reconfigure → Edit learning options only**, enable **Model predictive control (MPC)**. Use external room thermometers, outdoor temperature and a meter for the whole split system. Fan and economic permissions are separate. Turning MPC off restores the conventional controller and retains the learned model.

Every 30 seconds the integration considers eight 15-minute intervals for the complete installation. It compares holding the current settings with permitted changes, including one adjacent fan level or one device temperature step. It executes only the first move and checks the device echo. When the room is comfortably warm it can lower the fan, even if the previous speed was selected manually before control resumed. Quiet hours block increases but allow a quieter step down to the configured minimum. A quieter setting persists. Below the comfort target, MPC compares a temporary fan increase with the available setpoint steps. It can try the fan before the device reaches its maximum target. If a wall unit reads warm, MPC can raise the device setpoint above the comfort range while the room is below target. It uses only the configured raise allowance after stability checks and any learned restriction. After a confirmed increase, it requests the previous speed when the room reaches the comfort target or after 15 minutes, whichever comes first. Manual pauses, fan limits, feedback, defrost and the shared 15-minute change interval still apply. MPC can hold or adjust another room instead of making a conventional correction. An emergency correction takes priority if a sustained deviation is still outside the comfort range in the 30-minute forecast. It also takes priority if a predicted recovery is missed after 30 minutes or the room has spent more than 30 minutes below its range since it last returned to comfort. The conventional controller handles heat starts, explicit heat requests, sensor failures, protected returns and fallback when MPC is unavailable. MPC cannot switch a device off. An old power reading can support a forecast for up to 30 minutes. New predictive adjustments require a meter report no older than five minutes.

MPC aims for the middle of the comfort range or your learned target within that range. It penalizes only the shortfall inside the range. The weight is 3.2 times the squared shortfall in kelvin per hour. At 0.25 K below target, that adds 0.20 per hour to the score. Saving 500 W at €0.30/kWh saves only 0.15 per hour. This keeps steady temperatures near the target when the unit can deliver enough heat. If the room stays more than 0.25 K above target and has stopped cooling, MPC favors a step down that moves it toward the target. After cheaper heating raises the room above target, MPC can allow up to 0.5 K below target during later expensive intervals. The lower comfort limit still applies.

Longer cold spells weigh more. With a flat tariff, MPC favors lower consumption. It uses the configured price for ranking. If the flat price is missing or zero, it ranks consumption at €0.30/kWh. A real zero tariff still gives a zero euro total. With economic heating off, it averages available variable prices. When shifting is enabled, it adds a consumption penalty of 10% of the mean absolute price, at least €0.01/kWh. The combined energy weight is capped at €1/kWh to protect comfort at extreme prices. The cap, penalty and estimated prices never enter the displayed euro total.

Each room sensor exposes the joint decision in `mpc_decision`. The two-hour energy and cost estimates describe one scenario for the whole installation. Do not sum values across rooms or cycles. A real fixed tariff is enough to show the euro total without PV or dynamic prices. With those sources, the total requires economic heating and complete prices. See [the EOS load interface](docs/EOS.md) for the quarter-hour power forecast and how to avoid counting the AC twice.

## Away and vacation

Native installations expose four Home Assistant controls. Set **Return** to a future local date and time, then choose **Vacation**. Choose **Away** for shorter absences, with or without a deadline. Choosing **Home** cancels the trip and clears the deadline. Settings survive a restart and an expired trip returns to Home. Defaults are Home, an 18 °C setback floor and a 60-minute recovery budget for undated absences.

The controller keeps learning in Home mode. The comfort sensor exposes `building_model` and `occupancy_plan`. A temporary band can change only while away or on vacation. If the building has insufficient evidence, ClimatIQ keeps your usual comfort range. Only the existing local controller may send commands. Automatic heating starts still require your per-room permission.

See [absence strategy and limits](HEATING_CORE.md#absence-strategy-and-limits) for recovery estimates and fallback behavior.
