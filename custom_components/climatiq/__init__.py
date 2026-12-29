"""ClimatIQ installation lifecycle."""

from hashlib import sha256
from pathlib import Path

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.exceptions import ConfigEntryError

DOMAIN = "climatiq"
NATIVE_PLATFORMS = [
    Platform.SENSOR,
    Platform.SELECT,
    Platform.DATETIME,
    Platform.NUMBER,
]


async def async_setup(hass, config):
    """Load cards once, including when several installations use the same backend."""
    scripts = [
        Path(__file__).with_name(name)
        for name in ("climatiq-card.js", "climatiq-history.js")
    ]
    await hass.http.async_register_static_paths(
        [StaticPathConfig(f"/climatiq/{s.name}", str(s), False) for s in scripts]
    )
    # Each module URL changes when that file's contents change.
    for script in scripts:
        content = await hass.async_add_executor_job(script.read_bytes)
        digest = sha256(content).hexdigest()[:16]
        frontend.add_extra_js_url(hass, f"/climatiq/{script.name}?v={digest}")
    from .actions import register

    register(hass)
    return True


def legacy_entry(entry):
    """The original device integration used the same domain and schema version."""
    return "units" not in entry.data and "devices" in entry.data


def native_enabled(data):
    """Match the coordinator's Shadow precedence for conflicting flags."""
    return data.get("native_control") is True and data.get("shadow_control") is not True


def _revoke_starts(data):
    data["automatic_heat"] = []
    if "automatic_selection" in data:
        data["automatic_selection"] = []


async def async_setup_entry(hass, entry):
    if legacy_entry(entry):
        raise ConfigEntryError(
            "This entry belongs to the retired device integration. Disable it and add a new ClimatIQ system. Its original settings are preserved.",
            translation_domain=DOMAIN,
            translation_key="legacy_entry",
        )
    from .coordinator import ClimatIQCoordinator
    from .selection_repairs import async_setup_selection_issues

    # Older flows could leave start permissions behind in Shadow or monitoring.
    if not native_enabled(entry.data) and (
        entry.data.get("automatic_heat") or entry.data.get("automatic_selection")
    ):
        data = dict(entry.data)
        _revoke_starts(data)
        hass.config_entries.async_update_entry(entry, data=data)

    coordinator = ClimatIQCoordinator(hass, entry)
    if coordinator.native:
        from .trip import async_setup_trip

        trip = await async_setup_trip(hass, entry, coordinator)
        await coordinator.habitat.load()
        await coordinator.native.load()
        if coordinator.native.mpc:
            await coordinator.native.mpc.load()
            if coordinator.reference:
                await coordinator.reference.load()
    await async_setup_selection_issues(hass, entry, coordinator.native)
    await coordinator.learning.load()
    await coordinator.async_config_entry_first_refresh()

    async def checkpoint(_):
        await coordinator.learning.save(force=True)
        if coordinator.habitat:
            await coordinator.habitat.save()
        if coordinator.native and coordinator.native.mpc:
            await coordinator.native.mpc.save()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, checkpoint)
    )
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(
        entry, NATIVE_PLATFORMS if coordinator.native else [Platform.SENSOR]
    )
    if "recorder" in hass.config.components:
        entry.async_create_background_task(
            hass, coordinator.seed_cadence(), "ClimatIQ report cadence"
        )
    if coordinator.native:
        trip.schedule()
        coordinator.native.start()
        if coordinator.native.mpc and "recorder" in hass.config.components:
            entry.async_create_background_task(
                hass, coordinator.native.mpc.learn_activity(), "ClimatIQ room use"
            )
        if (
            coordinator.native.mpc
            and entry.data.get("power_sensor")
            and "recorder" in hass.config.components
        ):
            entry.async_create_background_task(
                hass,
                coordinator.native.mpc.seed_profile(coordinator),
                "ClimatIQ meter history",
            )
            entry.async_create_background_task(
                hass,
                coordinator.native.mpc.seed_runs(),
                "ClimatIQ start and stop history",
            )
    return True


async def async_unload_entry(hass, entry):
    native = entry.runtime_data.native
    if native:
        await native.stop()
    unloaded = await hass.config_entries.async_unload_platforms(
        entry, NATIVE_PLATFORMS if native else [Platform.SENSOR]
    )
    if native and not unloaded:
        native.running = True
    if unloaded:
        entry.runtime_data.clear_sensor_issues()
        await entry.runtime_data.learning.save(force=True)
        if entry.runtime_data.habitat:
            await entry.runtime_data.habitat.save()
        if native and native.mpc:
            await native.mpc.save()
    return unloaded


async def async_remove_entry(hass, entry):
    from .actions import history
    from .comfort_metrics import comfort_metrics_store
    from .ha_host import controller_store, entry_store, thermal_store
    from .selection_repairs import clear_selection_issue
    from .trip import trip_store

    await entry_store(hass, entry.entry_id, "building").async_remove()
    await comfort_metrics_store(hass, entry.entry_id).async_remove()
    await trip_store(hass, entry.entry_id).async_remove()
    await thermal_store(hass, entry.entry_id).async_remove()
    await history(hass, entry.entry_id).async_remove()
    await controller_store(hass, entry.entry_id).async_remove()
    clear_selection_issue(hass, entry)

    await entry_store(hass, entry.entry_id, "reference").async_remove()
    await entry_store(hass, entry.entry_id, "mpc").async_remove()
