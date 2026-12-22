# custom_components/philips_sonicare/select.py
from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import TrackStates, async_track_state_change_filtered

from .coordinator import PhilipsSonicareCoordinator
from .const import DOMAIN, BRUSHING_MODES, INTENSITIES, supports_mode_write
from .brushheads import PERSON_DOMAIN, is_head, person_id
from .entity import PhilipsBrushHeadEntity, PhilipsSonicareEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Philips Sonicare select entities."""
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    model = entry.data.get("model") or ""
    entities: list[SelectEntity] = []
    # Condor (HX742X+) PutProps lands in a later phase; model-based
    # gating alone would still try to wire a Classic-flavoured select on
    # a Condor device (mode labels differ between the two protocols),
    # so also gate on the coordinator's write-capability flag.
    if supports_mode_write(model) and coordinator.supports_writes:
        entities.append(SonicareBrushingModeSelect(coordinator, entry))
        entities.append(SonicareIntensitySelect(coordinator, entry))

    if coordinator.fetches_heads:
        entities.append(SonicareBrushHeadPersonSelect(coordinator, entry))

    async_add_entities(entities)


class SonicareWriteSelectEntity(PhilipsSonicareEntity, SelectEntity):
    """Base class for writable select entities — unavailable during brushing."""

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self.coordinator.data:
            state = self.coordinator.data.get("brushing_state")
            if state == "on":
                return False
        return True


class SonicareBrushingModeSelect(SonicareWriteSelectEntity):
    """Select entity to set the brushing mode for the next session."""

    _attr_translation_key = "brushing_mode_select"
    _attr_icon = "mdi:toothbrush-electric"

    def __init__(
        self,
        coordinator: PhilipsSonicareCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushing_mode_select"

    @property
    def options(self) -> list[str]:
        """Return all known brushing modes."""
        return list(BRUSHING_MODES.values())

    @property
    def current_option(self) -> str | None:
        """Return the currently selected mode."""
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushing_mode")

    async def async_select_option(self, option: str) -> None:
        """Set the brushing mode."""
        await self.coordinator.async_set_brushing_mode(option)


class SonicareIntensitySelect(SonicareWriteSelectEntity):
    """Select entity to set the brushing intensity."""

    _attr_translation_key = "intensity_select"
    _attr_icon = "mdi:speedometer"

    def __init__(
        self,
        coordinator: PhilipsSonicareCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_intensity_select"

    @property
    def options(self) -> list[str]:
        return list(INTENSITIES.values())

    @property
    def current_option(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("intensity")

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_intensity(option)


UNASSIGNED = "unassigned"


class SonicareBrushHeadPersonSelect(PhilipsBrushHeadEntity, SelectEntity):
    """Whose the brush head on the handle is.

    Of the head read last: a sleeping handle says nothing about one put on
    since. ``brushhead_serial`` names the head this is about.
    """

    _attr_translation_key = "brushhead_person"
    _attr_icon = "mdi:account"

    def __init__(
        self,
        coordinator: PhilipsSonicareCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_person"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _persons_changed(event) -> None:
            old, new = event.data["old_state"], event.data["new_state"]
            # Not every move between home and away.
            if old is None or new is None or old.name != new.name:
                self.async_write_ha_state()

        self.async_on_remove(async_track_state_change_filtered(
            self.hass, TrackStates(False, set(), {PERSON_DOMAIN}), _persons_changed,
        ).async_remove)

    @property
    def _serial(self) -> str | None:
        serial = (self.coordinator.data or {}).get("brushhead_serial")
        return serial if is_head(serial) else None

    def _persons(self) -> dict[str, str]:
        """Entity id by the name offered; two of one name are told apart."""
        states = sorted(self.hass.states.async_all(PERSON_DOMAIN),
                        key=lambda s: (s.name.casefold(), s.entity_id))
        names = [s.name for s in states]
        return {
            (s.name if names.count(s.name) == 1 and s.name != UNASSIGNED
             else f"{s.name} ({s.entity_id})"): s.entity_id
            for s in states
        }

    @property
    def options(self) -> list[str]:
        return [UNASSIGNED, *self._persons()]

    @property
    def current_option(self) -> str | None:
        owners = self.coordinator.head_owners
        if self._serial is None or owners is None:
            return None
        person = owners.person(self._serial)
        return next((name for name, entity_id in self._persons().items()
                     if entity_id == person), UNASSIGNED)

    @property
    def extra_state_attributes(self) -> dict:
        owners = self.coordinator.head_owners
        return {
            "brushhead_serial": self._serial,
            "person": owners.person(self._serial) if owners else None,
            "not_persons": owners.excluded(self._serial) if owners else [],
        }

    async def async_select_option(self, option: str) -> None:
        serial, owners = self._serial, self.coordinator.head_owners
        if serial is None or owners is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_brushhead")
        if option == UNASSIGNED:
            await owners.async_clear(serial)
        else:
            pid = person_id(self.hass, self._persons()[option])
            if pid is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="no_person",
                    translation_placeholders={"person": option})
            await owners.async_assign(serial, pid)
        for loaded in self.hass.data[DOMAIN].values():
            loaded["coordinator"].async_update_listeners()
