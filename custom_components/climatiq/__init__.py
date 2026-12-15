"""ClimatIQ installation lifecycle."""

from pathlib import Path

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import Platform

DOMAIN = "climatiq"
PLATFORMS = [Platform.SENSOR]


async def async_setup(hass, config):
    """Load cards once, including when several installations use the same backend."""
    path = "/climatiq/climatiq-card.js"
    script = Path(__file__).with_name("climatiq-card.js")
    await hass.http.async_register_static_paths(
        [StaticPathConfig(path, str(script), False)]
    )
    frontend.add_extra_js_url(hass, path)
    from .actions import register

    register(hass)
    return True


async def async_setup_entry(hass, entry):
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
