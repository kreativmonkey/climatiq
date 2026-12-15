"""ClimatIQ installation lifecycle."""

from hashlib import sha256
from pathlib import Path

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import Platform
from homeassistant.exceptions import ConfigEntryError

DOMAIN = "climatiq"
PLATFORMS = [Platform.SENSOR]


async def async_setup(hass, config):
    """Load cards once, including when several installations use the same backend."""
    path = "/climatiq/climatiq-card.js"
    script = Path(__file__).with_name("climatiq-card.js")
    await hass.http.async_register_static_paths(
        [StaticPathConfig(path, str(script), False)]
    )
    # A new module URL forces browsers to load changed card code on next load.
    digest = sha256(await hass.async_add_executor_job(script.read_bytes)).hexdigest()
    frontend.add_extra_js_url(hass, f"{path}?v={digest[:16]}")
    from .actions import register

    register(hass)
    return True


def legacy_entry(entry):
    """The original device integration used the same domain and schema version."""
    return "units" not in entry.data and "devices" in entry.data


async def async_setup_entry(hass, entry):
    if legacy_entry(entry):
        raise ConfigEntryError(
            "This entry belongs to the retired device integration. Disable it and add a new ClimatIQ system. Its original settings are preserved.",
            translation_domain=DOMAIN,
            translation_key="legacy_entry",
        )
    from .coordinator import ClimatIQCoordinator

    coordinator = ClimatIQCoordinator(hass, entry)
    if coordinator.native:
        await coordinator.native.load()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if coordinator.native:
        coordinator.native.start()
    return True


async def async_unload_entry(hass, entry):
    native = entry.runtime_data.native
    if native:
        await native.stop()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if native and not unloaded:
        native.running = True
    return unloaded


async def async_remove_entry(hass, entry):
    from .actions import history
    from .native import controller_store

    await history(hass, entry.entry_id).async_remove()
    await controller_store(hass, entry.entry_id).async_remove()
