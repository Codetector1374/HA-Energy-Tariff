"""Versioned electricity tariffs for Home Assistant."""

import probatio as vol

from homeassistant.const import Platform
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .runtime import TariffCoordinator

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.SENSOR]


async def async_setup(hass, config):
    async def recalculate(call):
        entry = hass.config_entries.async_get_entry(call.data['entry_id'])
        if not entry or entry.domain != DOMAIN or not hasattr(entry, 'runtime_data'):
            raise ServiceValidationError('Select a loaded Energy Tariff entry')
        try:
            await entry.runtime_data.recalculate(
                call.data['start'], call.data.get('previous_imports', []),
                call.data.get('previous_exports', []), call.data.get('extend_export', False),
            )
        except (ValueError, OSError) as exc:
            raise ServiceValidationError(str(exc)) from exc

    async_register_admin_service(hass, DOMAIN, 'recalculate', recalculate, vol.Schema({
        vol.Required('entry_id'): cv.string,
        vol.Required('start'): cv.date,
        vol.Optional('previous_imports'): cv.entity_ids,
        vol.Optional('previous_exports'): cv.entity_ids,
        vol.Optional('extend_export'): cv.boolean,
        vol.Required('confirm'): vol.In([True]),
    }))
    return True


async def _reload(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass, entry):
    entry.runtime_data = coordinator = TariffCoordinator(hass, entry)
    await coordinator.start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def async_unload_entry(hass, entry):
    coordinator = entry.runtime_data
    async with coordinator.lock:
        coordinator.closed = True
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return True
    coordinator.closed = False
    return False
