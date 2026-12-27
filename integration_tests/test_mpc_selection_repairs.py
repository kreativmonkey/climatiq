"""HA Repairs for device selection that needs manual follow-up."""

from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climatiq import DOMAIN, async_remove_entry
from custom_components.climatiq.ha_host import controller_store
from custom_components.climatiq.selection_repairs import (
    async_setup_selection_issues,
    update_selection_issues,
)

STOPPED = "climate.stopped_head"
UNCONFIRMED = "climate.unconfirmed_head"
STOP_TIME = "2026-01-01T12:00:00+00:00"


def issue(hass, entry):
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"device_selection_{entry.entry_id}"
    )


async def test_native_selection_repair_tracks_permission_and_handback(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "native_control": True,
            "automatic_selection": [STOPPED],
            "automatic_heat": [STOPPED],
        },
    )
    entry.add_to_hass(hass)
    data = {"auto_stopped": {STOPPED: STOP_TIME}}
    await async_setup_selection_issues(hass, entry, SimpleNamespace(data=data))
    assert issue(hass, entry) is None

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "automatic_heat": []}
    )
    data["selection_attention"] = {UNCONFIRMED: "unconfirmed_restart"}
    with patch.object(type(hass.services), "async_call") as services:
        update_selection_issues(hass, entry, data)
        warning = issue(hass, entry)
        assert warning.severity == ir.IssueSeverity.WARNING
        assert warning.is_fixable is False
        assert warning.translation_placeholders == {
            "devices": f"{STOPPED}, {UNCONFIRMED}"
        }
        data["auto_stopped"].clear()
        update_selection_issues(hass, entry, data)
        assert issue(hass, entry).translation_placeholders == {"devices": UNCONFIRMED}
        data["selection_attention"].clear()
        update_selection_issues(hass, entry, data)
        assert issue(hass, entry) is None
        services.assert_not_called()


async def test_shadow_setup_reports_persisted_stops_and_removal_clears_issue(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "native_control": False,
            "shadow_control": True,
            "automatic_selection": [],
            "automatic_heat": [],
        },
    )
    entry.add_to_hass(hass)
    saved = {
        "auto_stopped": {STOPPED: STOP_TIME},
        "selection_attention": {UNCONFIRMED: "unconfirmed_stop"},
    }
    await controller_store(hass, entry.entry_id).async_save(saved)
    with patch.object(type(hass.services), "async_call") as services:
        await async_setup_selection_issues(hass, entry, None)
        assert issue(hass, entry).translation_placeholders == {
            "devices": f"{STOPPED}, {UNCONFIRMED}"
        }
        assert await controller_store(hass, entry.entry_id).async_load() == saved
        await async_remove_entry(hass, entry)
        assert issue(hass, entry) is None
        services.assert_not_called()


async def test_unrelated_shadow_setup_does_not_read_native_state(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"shadow_control": True})
    entry.add_to_hass(hass)
    with patch(
        "custom_components.climatiq.ha_host.controller_store",
        side_effect=AssertionError,
    ):
        await async_setup_selection_issues(hass, entry, None)
    assert issue(hass, entry) is None
