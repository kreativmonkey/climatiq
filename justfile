default:
    @just --list

# The HA pytest fixture patches habluetooth.util.recover_adapter, removed in 10.
ha-setup:
    uv venv --allow-existing --python 3.14 .venv
    uv pip install --python .venv/bin/python pytest-homeassistant-custom-component==0.13.375 habluetooth==9.0.0 home-assistant-frontend==20260930.5 playwright==1.65.2
    PLAYWRIGHT_SKIP_BROWSER_GC=1 .venv/bin/python -m playwright install chromium --only-shell

ha-package:
    python3 scripts/package_ha.py

ha-smoke: ha-package
    uv venv --allow-existing --python 3.14 .analysis/ha-dec
    uv pip install --python .analysis/ha-dec/bin/python homeassistant==2026.12.2 home-assistant-frontend==20261125.5
    .analysis/ha-dec/bin/python -I integration_tests/smoke_ha.py

ha-check: ha-package
    ruff check --isolated custom_components app integration_tests scripts/package_ha.py scripts/prepare_history.py scripts/import_mpc.py
    ruff format --isolated --check custom_components app integration_tests scripts/package_ha.py scripts/prepare_history.py scripts/import_mpc.py
    PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest -c /dev/null -p no:cacheprovider -q integration_tests/test_server.py integration_tests/test_control.py integration_tests/test_room_regulator.py integration_tests/test_economy.py integration_tests/test_fan.py
    .venv/bin/python -m pytest -c /dev/null -p no:cacheprovider --asyncio-mode=auto -q integration_tests/test_integration.py integration_tests/test_actions.py integration_tests/test_diagnostics.py integration_tests/test_native.py integration_tests/test_control_loop.py integration_tests/test_takeover.py integration_tests/test_heat_start.py integration_tests/test_shadow.py integration_tests/test_metrics.py integration_tests/test_performance.py integration_tests/test_monitoring.py integration_tests/test_comfort.py integration_tests/test_thermal.py integration_tests/test_inference.py integration_tests/test_learning_options.py integration_tests/test_quality.py integration_tests/test_cadence.py integration_tests/test_power_freshness.py integration_tests/test_energy_plan.py integration_tests/test_thermal_store.py integration_tests/test_learning.py integration_tests/test_economic_slots.py integration_tests/test_economic.py integration_tests/test_fan_native.py integration_tests/test_fan_trials.py integration_tests/test_fan_levels.py integration_tests/test_fan_cycle.py integration_tests/test_short_cycle.py integration_tests/test_mpc_*.py
    PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest -c /dev/null -p no:cacheprovider -q integration_tests/test_card.py

import? 'operations.local'
