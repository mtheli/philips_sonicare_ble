# custom_components/philips_sonicare/binary_sensor.py
from __future__ import annotations

import logging
from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorDeviceClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from homeassistant.helpers.entity import EntityCategory

from .coordinator import PhilipsSonicareCoordinator
from .entity import PhilipsSonicareEntity, PhilipsBrushHeadEntity, PhilipsConnectionEntity
from .const import (
    DOMAIN,
    CONF_SERVICES,
    CONF_TRANSPORT_TYPE,
    CONDOR_PORT_BRUSHHEAD,
    SVC_SENSOR,
    SVC_BRUSHHEAD,
    SVC_CONDOR,
    TRANSPORT_ESP_BRIDGE,
    TRANSPORT_MQTT_GATEWAY,
    condor_serves_port,
    learned_condor_ports,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Philips Sonicare binary sensors based on a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    services = {s.lower() for s in entry.data.get(CONF_SERVICES, [])}

    entities = [
        SonicareIsBrushingBinarySensor(coordinator, entry),
        SonicareIsChargingBinarySensor(coordinator, entry),
    ]

    # Pressure alert requires Sensor/IMU service
    if SVC_SENSOR.lower() in services:
        entities.append(SonicarePressureAlertBinarySensor(coordinator, entry))

    # Counterfeit brush head sensor (brush head sub-device). On Condor this
    # follows the BrushHead port, which not every handle enumerates; the
    # service gate applies until a port list has been learned.
    is_condor = SVC_CONDOR.lower() in services
    serves_brushhead = condor_serves_port(
        learned_condor_ports(entry.data) if is_condor else None,
        CONDOR_PORT_BRUSHHEAD,
        default=True,
    )
    if SVC_BRUSHHEAD.lower() in services or (is_condor and serves_brushhead):
        entities.append(SonicareBrushHeadCounterfeitSensor(coordinator, entry))

    # Connection sub-device sensors
    entities.append(SonicareBleConnectedSensor(coordinator, entry))
    if entry.data.get(CONF_TRANSPORT_TYPE) == TRANSPORT_ESP_BRIDGE:
        entities.append(SonicareBridgeAliveSensor(coordinator, entry))
    if entry.data.get(CONF_TRANSPORT_TYPE) == TRANSPORT_MQTT_GATEWAY:
        entities.append(SonicareGatewayOnlineSensor(coordinator, entry))

    async_add_entities(entities)


class SonicareIsBrushingBinarySensor(PhilipsSonicareEntity, BinarySensorEntity):
    """Binary sensor showing if the toothbrush is currently brushing."""

    _attr_translation_key = "is_brushing"
    _attr_icon = "mdi:toothbrush-electric"

    def __init__(
        self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_is_brushing"

    @property
    def is_on(self) -> bool:
        """Return True if the toothbrush is currently brushing.

        True when handle_state_value == 2 (run) OR brushing_state_value == 1 (on).
        """
        if not self.coordinator.data:
            return False

        handle_state = self.coordinator.data.get("handle_state_value")
        brushing_state = self.coordinator.data.get("brushing_state_value")

        return handle_state == 2 or brushing_state == 1


class SonicareIsChargingBinarySensor(PhilipsSonicareEntity, BinarySensorEntity):
    """Binary sensor showing if the toothbrush is charging."""

    _attr_translation_key = "is_charging"
    _attr_device_class = BinarySensorDeviceClass.BATTERY_CHARGING

    def __init__(
        self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_is_charging"

    @property
    def is_on(self) -> bool:
        """Return True if the toothbrush is currently charging.

        True when handle_state_value == 3 (charge).
        """
        if not self.coordinator.data:
            return False

        return self.coordinator.data.get("handle_state_value") == 3


class SonicarePressureAlertBinarySensor(PhilipsSonicareEntity, BinarySensorEntity):
    """Binary sensor showing if too much pressure is applied."""

    _attr_translation_key = "pressure_alert"
    _attr_icon = "mdi:alert-circle"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(
        self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_pressure_alert"

    @property
    def available(self) -> bool:
        if not self.coordinator.data:
            return False
        return self.coordinator.data.get("brushing_state") == "on"

    @property
    def is_on(self) -> bool | None:
        """Return True if overpressure is detected (alarm byte == 2)."""
        if not self.coordinator.data:
            return None
        alarm = self.coordinator.data.get("pressure_alarm")
        if alarm is None:
            return None
        return alarm == 2


class SonicareBridgeAliveSensor(PhilipsConnectionEntity, BinarySensorEntity):
    """Binary sensor showing whether the ESP32 bridge is reachable."""

    _attr_translation_key = "esp_bridge_alive"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_esp_bridge_alive"

    @property
    def is_on(self) -> bool:
        return self.coordinator.transport.is_bridge_alive


class SonicareGatewayOnlineSensor(PhilipsConnectionEntity, BinarySensorEntity):
    """Whether the MQTT gateway is online (its ``status`` topic).

    Separate from ``ble_connected``: the gateway can be online while the
    brush is not connected to it.
    """

    _attr_translation_key = "mqtt_gateway_online"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_mqtt_gateway_online"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # The gateway can come online without the brush, which the
        # coordinator does not report; listen to the transport directly.
        add = getattr(self.coordinator.transport, "add_online_listener", None)
        if add is not None:
            self.async_on_remove(add(self.async_write_ha_state))

    @property
    def is_on(self) -> bool:
        return self.coordinator.transport.is_bridge_alive


class SonicareBleConnectedSensor(PhilipsConnectionEntity, BinarySensorEntity):
    """BLE connection status on the ESP Bridge sub-device."""

    _attr_translation_key = "ble_connected"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_ble_connected"

    @property
    def is_on(self) -> bool:
        return self.coordinator.transport.is_device_connected


class SonicareBrushHeadCounterfeitSensor(PhilipsBrushHeadEntity, BinarySensorEntity):
    """Binary sensor that turns on when a counterfeit brush head is suspected.

    Raises after 30 seconds of active brushing with no valid NFC serial.
    Clears immediately when a valid serial is detected.
    """

    _attr_translation_key = "brushhead_counterfeit"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:shield-alert-outline"
    _data_key = "brushhead_counterfeit"

    def __init__(
        self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_counterfeit"

    @property
    def is_on(self) -> bool:
        if not self.coordinator.data:
            return False
        return bool(self.coordinator.data.get("brushhead_counterfeit", False))

    @property
    def available(self) -> bool:
        return self.coordinator.data is not None
