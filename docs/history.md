# Importing measured room history

Use this optional procedure before the first start of a new room model. Back up the installation first. Run the helper locally in the [integration test environment](../CONTRIBUTING.md#set-up-and-test). Keep the files private. The entry file needs only the target `entry_id` and its `data` with unit and measurement mappings. Omit connection details and credentials.

## Prepare observations

For each configured indoor unit provide a list of observations, sorted by UTC epoch seconds. Use one fresh room measurement per five-minute interval, up to 2,016 rows from the past week. Leave gaps where data is missing. This example illustrates the format. Replace the timestamps with current observations.

```json
{
  "climate.living_room": [
    [1780000200, 21.3, {"mode":"heat","setpoint_c":22.0,"outdoor_c":4.1,"power_w":640}],
    [1780000500, 21.4, {"mode":"off","setpoint_c":22.0}]
  ]
}
```

Use degrees Celsius, watts, relative humidity in percent and airflow in m³/h. Keep optional measurements aligned to each observation. The helper replays heat and off observations in order to train the current model and validate earlier forecasts. It cannot convert arbitrary model weights or infer which historic adjustments were manual.

## Generate and install the seed

```sh
nix develop -c .venv/bin/python -m scripts.prepare_history entry.json observations.json seed.json
```

Before first start, place the output in `<config>/climatiq_import/<entry_id>.json` with access limited to Home Assistant. The integration only checks for a seed when no saved thermal state exists. It checks room membership and source fingerprints. Existing checkpoints take precedence. Never edit a running Home Assistant storage file.

## Verify the import

Verify `thermal_history` is `imported` and `thermal_storage` is `available` on each comfort sensor. Check `thermal_imported_samples` and `thermal_quality`, reload the entry and verify `restored`. Remove the staged copy once verified. The imported count records provenance while rolling training windows continue to change.

## Optional reference measurements

The optional `--references` argument accepts a JSON map from climate entity to fixed comparison points with `outdoor_c` and optional `power_w`, `delta_15_k` and `off_loss_k_h`. The nearest point within 1.5 K appears as `historical_reference`. Use these values only to compare against the original reference conditions. Power with one indoor unit running cannot predict the total for a multi-split system under different loads. No device requests, prior permissions, pending forecasts or third-party executable models are imported.
