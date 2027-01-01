"""Button platform: a new brush head, on a handle that cannot tell."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN, reckons_head_wear
from .coordinator import PhilipsSonicareCoordinator
from .entity import PhilipsBrushHeadEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Philips Sonicare buttons."""
    if reckons_head_wear(entry.data):
        coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        async_add_entities([SonicareNewBrushHeadButton(coordinator, entry)])


class SonicareNewBrushHeadButton(PhilipsBrushHeadEntity, ButtonEntity):
    """Starts the wear of the brush head over from now."""

    _attr_translation_key = "brushhead_new"
    _attr_icon = "mdi:autorenew"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_new"

    @property
    def available(self) -> bool:
        """Kept in Home Assistant alone: the brush can be asleep."""
        return True

    async def async_press(self) -> None:
        self.coordinator.async_head_changed(dt_util.utcnow())
