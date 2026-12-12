from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import PhilipsSonicareCoordinator
from .transport import EspBridgeTransport
from .const import DOMAIN, supports_settings_write
from .entity import PhilipsConnectionEntity, PhilipsSonicareEntity

_LOGGER = logging.getLogger(__name__)

SETTINGS_BIT_ADAPTIVE_INTENSITY = 0x1000
SETTINGS_BIT_SCRUBBING_FEEDBACK = 0x0800
SETTINGS_BIT_PRESSURE_FEEDBACK = 0x0200

# How long the bridge stays off the brush when the connection is switched off.
# The bridge ends the release by itself afterwards, so a forgotten switch
# cannot cut the brush off for good.
RELEASE_TIMEOUT_S = 600


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Philips Sonicare switch entities."""
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    if isinstance(coordinator.transport, EspBridgeTransport):
        async_add_entities([SonicareBridgeConnectionSwitch(coordinator, entry)])

    model = entry.data.get("model") or ""
    if not supports_settings_write(model):
        return

    # Condor devices won't accept settings-bitmask writes until the
    # PutProps flow lands, so skip wiring the switches altogether.
    if not coordinator.supports_writes:
        return

    async_add_entities([
        SonicareSettingsSwitch(
            coordinator, entry,
            "adaptive_intensity",
            SETTINGS_BIT_ADAPTIVE_INTENSITY,
            "mdi:auto-fix",
        ),
        SonicareSettingsSwitch(
            coordinator, entry,
            "scrubbing_feedback",
            SETTINGS_BIT_SCRUBBING_FEEDBACK,
            "mdi:vibrate",
        ),
        SonicareSettingsSwitch(
            coordinator, entry,
            "pressure_feedback",
            SETTINGS_BIT_PRESSURE_FEEDBACK,
            "mdi:gauge",
        ),
    ])


class SonicareSettingsSwitch(PhilipsSonicareEntity, SwitchEntity):
    """Switch entity for a single settings bit on characteristic 0x4420."""

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self.coordinator.data:
            state = self.coordinator.data.get("brushing_state")
            if state == "on":
                return False
        return True

    def __init__(
        self,
        coordinator: PhilipsSonicareCoordinator,
        entry: ConfigEntry,
        key: str,
        bit_mask: int,
        icon: str,
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_{key}"
        self._attr_translation_key = key
        self._attr_icon = icon
        self._bit_mask = bit_mask

    @property
    def is_on(self) -> bool | None:
        if not self.coordinator.data:
            return None
        settings = self.coordinator.data.get("settings_bitmask")
        if settings is None:
            return None
        return bool(settings & self._bit_mask)

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_write_settings_bit(self._bit_mask, True)
        settings = self.coordinator.data.get("settings_bitmask", 0)
        self.coordinator.data["settings_bitmask"] = settings | self._bit_mask
        self.coordinator.async_set_updated_data(self.coordinator.data)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_write_settings_bit(self._bit_mask, False)
        settings = self.coordinator.data.get("settings_bitmask", 0)
        self.coordinator.data["settings_bitmask"] = settings & ~self._bit_mask
        self.coordinator.async_set_updated_data(self.coordinator.data)


class SonicareBridgeConnectionSwitch(PhilipsConnectionEntity, SwitchEntity):
    """Lets the ESP bridge connect to the brush, or keeps it off for a while.

    Off sends ble_release: the bridge disconnects and leaves the brush alone
    for RELEASE_TIMEOUT_S, so the Philips app can connect, then returns on
    its own. On ends the release early (ble_connect).
    """

    _attr_translation_key = "bridge_connection"

    def __init__(
        self,
        coordinator: PhilipsSonicareCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_bridge_connection"

    @property
    def _transport(self) -> EspBridgeTransport:
        return self.coordinator.transport

    @property
    def available(self) -> bool:
        # Bridge firmware before the release services can't do this, and
        # an offline bridge can't report or change the release.
        return (
            self._transport.supports_release and self._transport.is_bridge_alive
        )

    @property
    def is_on(self) -> bool:
        return not self._transport.released

    @property
    def icon(self) -> str:
        return "mdi:bluetooth-off" if self._transport.released else "mdi:bluetooth-connect"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # release_until: when a timed release ends (None while connected or
        # released until ble_connect); release_forever: released until
        # ble_connect (timeout_s -1).
        until = self._transport.release_until
        return {
            "release_until": until.isoformat() if until else None,
            "release_forever": self._transport.release_forever,
        }

    async def async_turn_off(self, **kwargs) -> None:
        await self._transport.release(RELEASE_TIMEOUT_S)

    async def async_turn_on(self, **kwargs) -> None:
        await self._transport.end_release()
