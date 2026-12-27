# <img src="custom_components/climatiq/brand/icon.png" width="48" height="48" alt=""> ClimatIQ

<img align="right" width="290" src="docs/ac/room-card.png" alt="Living room at 22.3 °C with an indicator inside the comfort range">

**Room comfort and local heating control for single-split and multi-split air conditioners in Home Assistant.**

Set a comfort range for each room. See how warm it is by the sofa, adjust the indoor unit and tell ClimatIQ when the room feels cold or the fan sounds too loud.

ClimatIQ trusts the external room sensor. It can raise or lower the setpoint across the full device range within 16–30 °C. It follows the device’s step size. ClimatIQ learns each room sensor's typical report interval. Once a sensor misses three of its usual reports (at most 30 minutes; 30 minutes while the interval is still unknown), native control opens a Home Assistant Repairs issue. The next valid report clears it.

- **One view per outdoor unit.** Group indoor units and see which rooms are outside their comfort range.
- **You're in control.** Manual setpoint and fan changes pause heating control for 30 minutes. Switching a unit off manually prevents automatic restarts until you return control.
- **Local by design.** The app plans and checks heating commands. The integration keeps device IDs and Home Assistant permissions local to Home Assistant.

**Experimental** · Setup starts without automatic commands. Use **Shadow control** to observe the real heating planner with the card controls locked.

[Get started](#get-started) · [Choose a control mode](#choose-a-control-mode) · [Documentation](#documentation)

## Get started

Use Home Assistant OS with Apps on an amd64 or aarch64 host. Your indoor units must already be available as `climate` entities.

### 1. Install the app

[![Add the ClimatIQ app repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fkreativmonkey%2Fclimatiq)

If the button does not open your instance, add `https://github.com/kreativmonkey/climatiq` under **Settings → Apps → Install app → ⋮ → Repositories**. Confirm the repository, find **ClimatIQ** under **Settings → Apps**, then install and start it. The app includes the heating planner and command checks. It needs no Home Assistant token.

### 2. Install the integration

[![Open ClimatIQ in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=kreativmonkey&repository=climatiq&category=integration)

Download the custom integration and restart Home Assistant. If the repository is missing, add `https://github.com/kreativmonkey/climatiq` as a custom **Integration** repository in Marketplace or HACS. For a manual installation, copy [`custom_components/climatiq`](custom_components/climatiq) into your Home Assistant `config/custom_components/` directory and restart.

<br clear="right">

### 3. Connect your rooms

[![Add the ClimatIQ integration to Home Assistant](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=climatiq)

Open **Settings → Devices & services → Add integration → ClimatIQ**.

1. Confirm the app URL. If Home Assistant cannot suggest one, enter the app’s internal URL on port 8099. Keep the unauthenticated API on a trusted network.
2. Create one entry per outdoor unit. Group all indoor units connected to it. Each indoor unit can belong to only one entry.
3. Set a comfort range for each room. Check the suggested room thermometer or pick one manually. Without a separate thermometer, you can monitor the unit’s own reading. Native heating requires an external room sensor.
4. Check the comfort sensors against the room readings. Outdoor temperature and humidity are optional inputs for the defrost estimate.

### 4. Add cards to your dashboard

Refresh Home Assistant, edit a dashboard and choose **Add card**. Search for **ClimatIQ** and pick a room or system from the dropdown. The visual editor cards follow your Home Assistant language. No YAML is needed.

| Card | What it shows |
| --- | --- |
| Room | Temperature and a marker in the comfort band. Tap to open the [room dialog](docs/ac/room-dialog.png). |
| System | Shared outdoor conditions, optional defrost estimate and optional electricity readings. Each multi-split system appears once in the picker. |
| Flow | [Live equipment diagram](docs/ac/flow-card.png) with room temperatures, unit states, total power and today's energy. |
| Why? | What ClimatIQ is doing with a room and why, in plain language, with the expected temperature for the next two hours. |

To generate a new dashboard, paste the [dashboard template](custom_components/climatiq/dashboard.yaml) into the raw configuration editor of an empty dashboard.

## Choose a control mode

| Goal | Setting | What happens |
| --- | --- | --- |
| Monitor comfort | Leave **Shadow control** off during initial setup | ClimatIQ reports room conditions. You can adjust supported devices manually. |
| Check proposed changes | Enable **Shadow control** | The planner runs without sending commands. Card controls are locked and feedback remains available. |
| Let ClimatIQ adjust heating | Confirm **Native** under **Reconfigure → Switch control mode only** | The integration checks device responses. Automatic starts and stops need separate permissions. |

Before enabling Native, disable other automations that control these units and review the [heating requirements](docs/heating.md#enable-native-heating). Switching back to Shadow leaves devices at their current settings, including units that are off.

## Fan control and quiet mode

Choose **Quiet control** for each indoor unit. Check the suggested switch, preset or fan mode. You can pick another switch or type the exact mode name. Select **None** to clear it. Existing rooms start with **None**.

Enable fan assistance in **Reconfigure → Edit learning options only**. Quiet is one step below the lowest allowed fan speed. A warm room can enter quiet at night. Outside fan hours, the unit can leave quiet only below the room minimum. Noise or draft feedback blocks increases for 24 hours. Defrost also blocks increases.

Shadow shows proposals only. Native checks each change. A manual toggle pauses control for 30 minutes. Check `quiet_control` on the room sensor for the current state and last decision.

## Documentation

| Task | Guide |
| --- | --- |
| Use cards, give feedback and interpret measurements | [Integration guide](docs/ac/INTEGRATION.md) |
| Test the planner, authorize heating or diagnose a pause | [Heating control](docs/heating.md) |
| Configure tariffs, solar production, fan trials or absences | [Planning and energy](docs/planning.md) |
| Understand the building model and forecast errors | [Heating model](docs/HEATING_CORE.md) |
| Read the system power forecast | [AC consumption forecast](docs/EOS.md) |
| Seed a new room model with measured data | [Room history import](docs/history.md) |
| Inspect the local app and its HTTP requests | [App and API reference](app/DOCS.md) |
| Build and test the integration | [Contributing](CONTRIBUTING.md) |

## Report a problem

Download the diagnostics under **Settings → Devices & services → ClimatIQ → ⋮ → Download diagnostics** and attach the file to a [new issue](https://github.com/kreativmonkey/climatiq/issues/new/choose).

The file has two parts:

- **ClimatIQ (`data`)** replaces entity IDs with aliases such as `climate_1` and hides names, addresses and absence plans. It contains timestamps, up to 48 hours of room temperatures and setpoints, current sensor readings, and the manufacturer, model and mode names of your devices. Lower temperatures and setpoints can still suggest when nobody was home. Manufacturer and model names you entered yourself, for example for MQTT devices, are included as written.
- **Home Assistant** adds system details such as its version and time zone, and a list of your custom integrations.

Read the file before you publish it. Remove identifying details and private measurements from logs.
