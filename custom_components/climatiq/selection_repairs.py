"""Surface unresolved automatic device selection in Home Assistant Repairs."""

import logging

from homeassistant.core import callback, valid_entity_id
from homeassistant.helpers import issue_registry as ir

from . import DOMAIN

_LOGGER = logging.getLogger(__name__)


def _issue_id(entry):
    return f"device_selection_{entry.entry_id}"


def _entities(values):
    if not isinstance(values, (dict, list, tuple)):
        return set()
    return {
        entity
        for entity in values
        if isinstance(entity, str)
        and entity.startswith("climate.")
        and valid_entity_id(entity)
    }


@callback
def update_selection_issues(hass, entry, data):
    """Report a revoked restart permission or an unresolved mode command."""
    if not isinstance(data, dict):
        return
    permitted = set()
    if entry.data.get("native_control") and not entry.data.get("shadow_control"):
        permitted = _entities(entry.data.get("automatic_selection")) & _entities(
            entry.data.get("automatic_heat")
        )
    affected = (_entities(data.get("auto_stopped")) - permitted) | _entities(
        data.get("selection_attention")
    )
    if affected:
        ir.async_create_issue(
            hass,
            DOMAIN,
            _issue_id(entry),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="device_selection_attention",
            translation_placeholders={"devices": ", ".join(sorted(affected))},
        )
    else:
        clear_selection_issue(hass, entry)


@callback
def clear_selection_issue(hass, entry):
    """Delete the warning when there are no outstanding devices."""
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry))


async def async_setup_selection_issues(hass, entry, native):
    """Refresh the warning even when the new mode has no native controller."""
    if native is not None:
        update_selection_issues(hass, entry, native.data)
        return
    if (
        "automatic_selection" not in entry.data
        and ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry)) is None
    ):
        return

    from .ha_host import controller_store

    try:
        data = await controller_store(hass, entry.entry_id).async_load()
    except Exception:
        _LOGGER.warning(
            "Unable to read stored device selection for Repairs", exc_info=True
        )
        return
    update_selection_issues(hass, entry, {} if data is None else data)
