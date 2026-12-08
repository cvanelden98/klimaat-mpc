"""Select entities: CV strategy and night/away behaviour."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import KlimaatEntity, controlled_rooms
from .manager import KlimaatManager, Room

CV_LABELS = {
    "off": "Uit",
    "assist": "Bijspringen als airco het niet trekt",
    "assist_primary": "Bijspringen + primair onder drempel",
}
STEADY_FAN_LABELS = {"silent": "Stil", "low": "Laag", "medium": "Middel"}
NIGHT_FAN_LABELS = {"auto": "Automatisch", "low": "Laag", "silent": "Stil"}
SETBACK_LABELS = {
    "auto": "Airco blijft aan (verwarmen of koelen)",
    "optimal": "MPC mag airco uitzetten",
    "regime": "Airco blijft aan (seizoen)",
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    mgr: KlimaatManager = entry.runtime_data
    ents: list[SelectEntity] = []
    for room in controlled_rooms(mgr):
        if room.cv and room.airco:
            ents.append(RoomSelect(mgr, room, "cv_strategy", "CV-strategie", CV_LABELS, "mdi:radiator"))
        if room.airco:
            ents.append(RoomSelect(mgr, room, "setback_mode", "Gedrag nacht/afwezig", SETBACK_LABELS,
                                   "mdi:weather-night"))
            ents.append(RoomSelect(mgr, room, "steady_fan", "Ventilator bij constant draaien", STEADY_FAN_LABELS,
                                   "mdi:fan-speed-1"))
            ents.append(RoomSelect(mgr, room, "night_fan", "Ventilator 's nachts", NIGHT_FAN_LABELS,
                                   "mdi:fan-chevron-down"))
    add(ents)


class RoomSelect(KlimaatEntity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, mgr: KlimaatManager, room: Room, key: str, name: str, labels: dict[str, str], icon: str):
        super().__init__(mgr, room, key)
        self._attr_name = name
        self._labels = labels
        self._attr_options = list(labels.values())
        self._attr_icon = icon

    @property
    def current_option(self) -> str | None:
        return self._labels.get(self.room.settings.get(self._key))

    async def async_select_option(self, option: str) -> None:
        for k, v in self._labels.items():
            if v == option:
                self.mgr.set_room(self.room.area_id, self._key, k)
                return
