"""Connection state of the MARS export."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import MarsConfigEntry
from .entity import HubEntity
from .tms import TmsCoordinator, TmsEntity, is_tms


async def async_setup_entry(
    hass: HomeAssistant, entry: MarsConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if is_tms(entry):
        t: TmsCoordinator = entry.runtime_data
        async_add_entities(TmsSourceOk(t, i) for i in range(len(t.sources)))
        return
    async_add_entities([MarsConnection(entry.runtime_data, "connection")])


class MarsConnection(HubEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.data and self.coordinator.data.mars_ok)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        d = self.coordinator.data
        return {
            "fehler": d.mars_error if d else None,
            "gespeicherte_vorstellungen": len(self.coordinator.book),
            "kinoserver_kalender": {
                f"kino{n}": self.coordinator.calendars.get(n) for n in self.coordinator.calendars
            },
            "kinoserver_ok": {f"kino{n}": ok for n, ok in (d.server_ok.items() if d else [])},
        }


class TmsSourceOk(TmsEntity, BinarySensorEntity):
    """One Kasse of a TMS export reachable."""

    _attr_translation_key = "tms_source_ok"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: TmsCoordinator, idx: int) -> None:
        super().__init__(coordinator, f"source{idx + 1}_ok")
        self.idx = idx
        self._attr_translation_placeholders = {"n": str(idx + 1)}

    @property
    def is_on(self) -> bool:
        d = self.coordinator.data
        return bool(d and d.sources[self.idx].ok)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        d = self.coordinator.data
        st = d.sources[self.idx] if d else None
        return {
            "kasse": self.coordinator.sources[self.idx].label,
            "quelle": st.via if st else None,
            "fehler": st.error if st else None,
            "vorstellungen": len(st.shows) if st else 0,
        }
