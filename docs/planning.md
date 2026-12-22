# Planning and energy

Start with [heating control](heating.md) to check device permissions. These options apply to one outdoor unit and its indoor units.

[Energy inputs](#energy-outlook) · [Early heating](#heat-now-or-wait) · [Fan assistance](#when-a-room-stops-warming) · [Predictive control](#predictive-heating-and-load-forecast) · [Absences](#away-and-vacation)

## Energy outlook

Choose **Reconfigure → Edit learning options only**. Each input is optional. Select a weather entity with an hourly forecast, a tariff in EUR/kWh, daily PV forecasts with time-stamped production (Solcast detailed forecasts) or a measured surplus sensor. The **Energy outlook** sensor reports coverage and missing sources. Times in its attributes use UTC.

## Heat now or wait?

**Comparison is automatic when the energy sources and a heating planner are configured.** In the learning options, **Allow economic heating decisions** separately authorizes early heating in native mode. It is off by default. Shadow mode never sends commands. Existing room limits, manual pauses and start permissions still apply.

1. Choose hourly weather and a dynamic tariff or a fixed EUR/kWh price. Missing tariff intervals end the comparison. A configured dynamic tariff never silently falls back to a fixed price.
2. For PV, enter the expected household load excluding heating in kW and the feed-in payment in EUR/kWh. ClimatIQ subtracts that load from forecast production and values self-consumed electricity at the export income forgone. A measured surplus caps the current estimate and can fill the current slot if no solar forecast covers it. Without credible surplus it uses grid prices.
3. Select the outdoor unit's power meter. A measured electrical load is attributable to a room only when that unit alone is in heating mode. With multiple active heads or no fresh meter, the app may show a normalized 1 kW comparison. It cannot authorize preheating from that estimate.

The app compares a 15-minute heating interval now with equivalent heat at a predicted shortfall 30 or 60 minutes ahead. It adjusts for cooling observed during off periods and a bounded outdoor-temperature efficiency estimate. When cooling history is sparse it increases the required cost advantage. The calculation is a scenario estimate. A half-degree change does not guarantee a particular amount of heat, electricity or savings.

An eligible room must be in the lower half of its comfort range with a validated forecast reaching the lower limit. The current target and the proposed **+0.5 °C** must both be in range. Automatic preheating cannot start an idle unit, use additional setpoint margin or postpone a normal comfort correction. It is limited to once per hour per installation. After 15 minutes ClimatIQ requests the original target when the increase was confirmed, the device is unchanged, fresh readings permit it and no higher-priority correction intervenes. A manual change, loss of the device or a reload ends ownership. The last target can then remain in effect.

Check `economic_decision` on each room sensor. `advance` means early heating is economically favorable, `wait` means the predicted need can wait for normal control, and `hold` means no early action is justified. The separate `relay` field indicates whether a step was actually requested. Check `last_readback` for device confirmation. `saving_eur` and `extra_kwh` compare the two scenarios. Never sum them across repeated planning cycles as realized savings.

## When a room stops warming

Under **Reconfigure → Edit learning options only**, enable fan assistance with native heating. Choose a lower and upper percentage and local daytime hours. Defaults are 20–40% and 08:00–20:00. Both fan options start off. **Too loud** or **Draft** feedback blocks increases for 24 hours. Only unambiguous percentage labels advertised by the device qualify. Auto and named speeds stay untouched.

For example, the room remains below 21.5 °C with the indoor unit already set to 24 °C. After 15 minutes of steady settings and about ten minutes of stalled readings, ClimatIQ can try 20% → 40% while keeping the target fixed. It requests the original speed after 15 minutes or earlier on recovery, failed room data, a noise complaint or possible defrost. A gain under 0.05 K delays the next assist for six hours. Manual changes take precedence. Check the actual speed after a communication failure or before disabling control, as restoration requires a confirmed change and a working connection.

**Optional learning trials** use up to 5% of eligible running time per outdoor unit. The first 15-minute trial needs five hours of credit-earning operation. One indoor unit must be heating alone with fresh outdoor temperature and measured system power. The room must be stable in the lower half of its comfort band with at least 0.25 K of margin on either side. Each trial compares 15 minutes before, 15 minutes at the next speed and 15 minutes after returning. These comparisons cannot establish causation or guarantee savings. Missing data, changed conditions or user intervention invalidate the comparison. Delayed returns count against the budget.

See the room sensor's `fan_decision` attribute for the reason, device readback, previous assistance and learning budget. Trials end after five minutes without a fresh room reading. A negative result blocks the same combination of room, speed pair, target and outdoor temperature bin. Positive results also retire that trial. Uncertain results require more observation before a retry.

For each trial, ClimatIQ compares the trial and recovery periods with twice the baseline period. A gain of at least 0.10 K with at most 5% extra energy, or at least 5% less energy with at most 0.04 K less warming, counts as positive. At least 10% extra energy without 0.10 K of additional warming counts as negative. The controller tries each combination at most four times.

## Predictive heating and load forecast

Enable native control first. Under **Reconfigure → Edit learning options only**, enable **Model predictive control (MPC)**. Use external room thermometers, outdoor temperature and a meter for the whole split system. Fan and economic permissions are separate. Turning MPC off restores the conventional controller and retains the learned model.

Every 30 seconds the integration considers eight 15-minute intervals for the complete installation. It compares holding the current settings with permitted changes, including one adjacent fan level or one device temperature step. It executes only the first move and checks the device echo. When the room is comfortably warm it can lower the fan, even if the previous speed was selected manually before control resumed. A quieter setting persists. A cold assist is temporary. Manual pauses, fan limits, quiet hours, feedback, defrost and the shared 15-minute change interval still apply. The existing controller owns heat starts, explicit heat requests, protected returns and fallback corrections. MPC cannot switch a device off. An old power reading can support a forecast for up to 30 minutes. New predictive adjustments require a meter report no older than five minutes.

The local model predicts room changes and one shared electrical load. It learns from observed settings and their transitions, including interactions between outdoor temperature, fan level and setpoint steps. A missing measurement is excluded as a learning target. Sparse observations carry uncertainty. Historical associations do not demonstrate savings. Data survive a tariff change. A different sensor mapping starts a new model.

Each room sensor exposes the joint decision in `mpc_decision`. The two-hour energy and cost estimates describe one scenario for the whole installation. Do not sum values across rooms or cycles. An incomplete price forecast suppresses the euro total. See [the EOS load interface](EOS.md) for the quarter-hour power forecast and how to avoid counting the AC twice.

## Away and vacation

Native installations expose four Home Assistant controls. Set **Return** to a future local date and time, then choose **Vacation**. Choose **Away** for shorter absences, with or without a deadline. Choosing **Home** cancels the trip and clears the deadline. Settings survive a restart and an expired trip returns to Home. Defaults are Home, an 18 °C setback floor and a 60-minute recovery budget for undated absences.

The controller keeps learning in Home mode. The comfort sensor exposes `building_model` and `occupancy_plan`. A temporary band can change only while away or on vacation. If the building has insufficient evidence, ClimatIQ keeps your usual comfort range. Only the existing local controller may send commands. Automatic heating starts still require your per-room permission.

See [absence strategy and limits](HEATING_CORE.md#absence-strategy-and-limits) for recovery estimates and fallback behavior.
