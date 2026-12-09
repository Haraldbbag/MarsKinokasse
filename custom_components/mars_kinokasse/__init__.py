"""MARS Kinokasse: ticket numbers from the MARS GetRoWo export, merged with the cinema server schedule."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

from .coordinator import MarsConfigEntry, MarsCoordinator
from .tms import TmsCoordinator, is_tms, register_views

PLATFORMS = [Platform.BINARY_SENSOR, Platform.CALENDAR, Platform.SENSOR]
TMS_PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: MarsConfigEntry) -> bool:
    if is_tms(entry):
        tms = TmsCoordinator(hass, entry)
        await tms.async_load()
        await tms.async_refresh()
        entry.runtime_data = tms
        register_views(hass)
        await hass.config_entries.async_forward_entry_setups(entry, TMS_PLATFORMS)
        entry.async_on_unload(entry.add_update_listener(_async_reload))
        return True
    coordinator = MarsCoordinator(hass, entry)
    await coordinator.async_load()
    # Never fail the setup: without MARS the calendar still shows the server shows.
    await coordinator.async_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: MarsConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: MarsConfigEntry) -> bool:
    if is_tms(entry):
        ir.async_delete_issue(hass, DOMAIN, f"unknown_screens_{entry.entry_id}")
        return await hass.config_entries.async_unload_platforms(entry, TMS_PLATFORMS)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
