"""Date platform: when the brush head was changed, on a handle that cannot tell."""

from __future__ import annotations

from datetime import date

from homeassistant.components.date import DateEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN, reckons_head_wear
from .coordinator import PhilipsSonicareCoordinator
from .entity import PhilipsBrushHeadEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Philips Sonicare dates."""
    if reckons_head_wear(entry.data):
        coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        async_add_entities([SonicareBrushHeadChangedDate(coordinator, entry)])


class SonicareBrushHeadChangedDate(PhilipsBrushHeadEntity, DateEntity):
    """The day the wear of the brush head is counted from."""

    _attr_translation_key = "brushhead_changed"
    _attr_icon = "mdi:calendar-sync"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_changed"

    @property
    def available(self) -> bool:
        """Kept in Home Assistant alone: the brush can be asleep."""
        return True

    @property
    def native_value(self) -> date | None:
        changed = self.coordinator.history.head_changed_at
        return dt_util.as_local(changed).date() if changed else None

    async def async_set_value(self, value: date) -> None:
        if value > dt_util.now().date():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="head_changed_in_future")
        # A slip of the year, such as 0026: no later than the first brushes.
        value = max(value, date(2000, 1, 1))
        # The same day again keeps the time the button noted.
        if value != self.native_value:
            self.coordinator.async_head_changed(dt_util.start_of_local_day(value))
