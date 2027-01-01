# custom_components/philips_sonicare/sensor.py
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from homeassistant.components.sensor import (
    SensorEntity,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.const import UnitOfTime, PERCENTAGE
from homeassistant.util import dt as dt_util

from .coordinator import PhilipsSonicareCoordinator
from .transport import _scanner_name_by_source
from homeassistant.components.bluetooth import async_last_service_info

from .const import (
    HANDLE_CLOCK_DATE_MIN,
    DOMAIN,
    HANDLE_STATES,
    BRUSHING_MODES,
    BRUSHING_STATES,
    INTENSITIES,
    PRESSURE_ALARM_STATES,
    BRUSHHEAD_TYPES,
    BRUSHHEAD_TYPE_FAMILY,
    CONF_TRANSPORT_TYPE,
    CONF_SERVICES,
    CONF_BLUETOOTH_ADAPTER,
    BLUETOOTH_ADAPTER_AUTO,
    CONDOR_PORT_BRUSHHEAD,
    CONDOR_PORT_SENSORDATA,
    CONDOR_PORT_SESSIONSTORAGE,
    condor_serves_port,
    learned_condor_ports,
    TRANSPORT_ESP_BRIDGE,
    TRANSPORT_MQTT_GATEWAY,
    SVC_BRUSHHEAD,
    SVC_CONDOR,
    SVC_STORAGE,
    SVC_SENSOR,
    SECTORS_PREMIUM,
    supports_stored_sessions,
    reckons_head_wear,
    condor_keeps_sessions,
    uses_direct_session_read,
    number_of_sectors_for_model,
    current_sector,
    sector_sequence,
    sector_step_seconds,
)
from .condor_adapter import CONDOR_BRUSHING_MODES, CONDOR_KIDS_BRUSHING_MODES
from .entity import PhilipsSonicareEntity, PhilipsBrushHeadEntity, PhilipsConnectionEntity

# Union of every brushing-mode label the integration may receive. Classic
# (Prestige) and Condor (HX742X+) share the 0..5 ordinal but use different
# labels for modes 1, 2 and 4 (e.g. ``white_plus`` vs ``white``). The
# read-only sensor accepts both label sets so SensorDeviceClass.ENUM
# validation passes regardless of which protocol drives the device.
ALL_BRUSHING_MODE_LABELS: list[str] = list(
    dict.fromkeys(
        list(BRUSHING_MODES.values())
        + list(CONDOR_BRUSHING_MODES.values())
        + list(CONDOR_KIDS_BRUSHING_MODES.values())
    )
)
BRUSHING_MODE_VALUE_BY_LABEL: dict[str, int] = {
    **{v: k for k, v in BRUSHING_MODES.items()},
    **{v: k for k, v in CONDOR_BRUSHING_MODES.items()},
    # Both ids of Extra Gentle carry the same label; the lower one is meant.
    **{v: k for k, v in reversed(CONDOR_KIDS_BRUSHING_MODES.items())},
}

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Philips Sonicare sensors based on a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    services = {s.lower() for s in entry.data.get(CONF_SERVICES, [])}

    model = entry.data.get("model") or ""
    is_kids = model.upper().startswith("HX63")
    is_condor = SVC_CONDOR.lower() in services

    # On Condor the service UUID says only that the handle speaks the
    # protocol, not which ports it serves. Where a port list has been learned
    # it decides; until then the service gate applies unchanged, so an entry
    # that has never connected keeps the entities it already had.
    condor_ports = learned_condor_ports(entry.data) if is_condor else None
    serves_brushhead = condor_serves_port(
        condor_ports, CONDOR_PORT_BRUSHHEAD, default=True
    )
    serves_sensordata = condor_serves_port(
        condor_ports, CONDOR_PORT_SENSORDATA, default=True
    )
    # No Condor handle ever got these two, so an unlearned entry keeps not
    # having them — this only ever adds.
    serves_sessionstorage = condor_serves_port(
        condor_ports, CONDOR_PORT_SESSIONSTORAGE, default=False
    )

    entities: list[PhilipsSonicareEntity] = [
        # Toothbrush handle sensors
        SonicareBatterySensor(coordinator, entry),
        SonicareHandleStateSensor(coordinator, entry),
        SonicareBrushingModeSensor(coordinator, entry),
        SonicareIntensitySensor(coordinator, entry),
        SonicareBrushingTimeSensor(coordinator, entry),
        SonicareRoutineLengthSensor(coordinator, entry),
        SonicareRoutineCountdownSensor(coordinator, entry),
        SonicareNumberOfSectorsSensor(coordinator, entry),
        SonicareSectorSensor(coordinator, entry),
        SonicareModelNumberSensor(coordinator, entry),
        SonicareFirmwareSensor(coordinator, entry),
        SonicareLastSeenSensor(coordinator, entry),
        SonicareActivitySensor(coordinator, entry),
        SonicareAdapterSensor(coordinator, entry),
        SonicareAdapterTypeSensor(coordinator, entry),
    ]

    # Classic-only handle counters with no Condor equivalent:
    #  - Motor Runtime: the Condor protocol exposes no cumulative
    #    motor-runtime field, so the sensor could only ever read Unknown
    #    (Issue #23).
    #  - Handle Time: on Classic this is a Uint32 operating-seconds counter;
    #    on Condor the same name is the handle's real-time clock (a wall-clock
    #    timestamp), which free-runs until something sets it and then reads
    #    as an implausible multi-hundred-day "duration" (Issue #23). Where
    #    the session history is kept, the integration sets it on connect;
    #    either way it is not a duration, not telemetry.
    # Stale entities created by earlier versions on Condor devices are
    # cleaned up once by async_migrate_entry (config-entry minor_version 2).
    if not is_condor:
        entities.append(SonicareMotorRuntimeSensor(coordinator, entry))
        entities.append(SonicareHandleTimeSensor(coordinator, entry))

    # Not available on Kids devices (HX63xx)
    if not is_kids:
        entities.append(SonicareBrushingStateSensor(coordinator, entry))
        entities.append(SonicareSessionIdSensor(coordinator, entry))

    # Storage service sensors (session history)
    if SVC_STORAGE.lower() in services:
        entities.extend([
            SonicareLatestSessionIdSensor(coordinator, entry),
            SonicareSessionCountSensor(coordinator, entry),
        ])
    elif is_condor and serves_sessionstorage:
        # The SessionStorage port carries LatestID and Count, and the adapter
        # has always mapped both — they were unreachable only because the
        # sensors were gated on a Classic service no Condor handle has.
        entities.extend([
            SonicareLatestSessionIdSensor(coordinator, entry),
            SonicareSessionCountSensor(coordinator, entry),
        ])
    elif supports_stored_sessions(model, services):
        # A Kids handle keeps the same session records without a storage
        # service to put them in, so the service is the wrong thing to ask
        # about. It has no session counter, though.
        entities.append(SonicareLatestSessionIdSensor(coordinator, entry))

    # The record of a past session. Read through an exchange the Condor
    # protocol does not share.
    if supports_stored_sessions(model, services) and not is_condor:
        entities.extend([
            SonicareLastSessionSensor(coordinator, entry),
            SonicareLastSessionDurationSensor(coordinator, entry),
        ])
        # The handle records pressure with each session only where it has a
        # pressure sensor, and keeps it behind the selectable exchange only.
        if SVC_SENSOR.lower() in services and not uses_direct_session_read(model):
            entities.append(SonicareLastSessionHighPressureSensor(coordinator, entry))
        entities.append(SonicareSessionHistorySensor(coordinator, entry))
    elif is_condor and condor_keeps_sessions(entry.data):
        # The same records, on the SessionStorage port.
        entities.extend([
            SonicareLastSessionSensor(coordinator, entry),
            SonicareLastSessionDurationSensor(coordinator, entry),
        ])
        if serves_sensordata:
            entities.append(SonicareLastSessionHighPressureSensor(coordinator, entry))
        entities.append(SonicareSessionHistorySensor(coordinator, entry))

    # Sensor/IMU service sensors (pressure, temperature)
    if SVC_SENSOR.lower() in services:
        entities.extend([
            SonicarePressureSensor(coordinator, entry),
            SonicarePressureStateSensor(coordinator, entry),
            SonicareTemperatureSensor(coordinator, entry),
        ])
    elif is_condor and serves_sensordata:
        # Condor exposes the same pressure-state and temperature telemetry
        # through the SensorData.b port, but not the raw pressure grams value
        # (its firmware streams the on-change state frame only), so the raw
        # pressure sensor is omitted here.
        entities.extend([
            SonicarePressureStateSensor(coordinator, entry),
            SonicareTemperatureSensor(coordinator, entry),
        ])

    # Brush head sub-device sensors (NFC brush head detection).
    #
    # Classic devices expose a dedicated GATT service (SVC_BRUSHHEAD) and
    # populate all nine NFC chars. Condor (HX742X+) delivers a subset via
    # the BrushHead JSON port — Serial / Limit / Usage / RingId /
    # NfcTagVersion confirmed live on FW 1.8.20.0; Date / Type / Payload
    # are Classic-only and the sensors for them would stay unavailable,
    # so they're omitted on Condor.
    if SVC_BRUSHHEAD.lower() in services:
        entities.extend([
            SonicareBrushHeadWearSensor(coordinator, entry),
            SonicareBrushHeadSessionsSensor(coordinator, entry),
            SonicareBrushHeadUsageSensor(coordinator, entry),
            SonicareBrushHeadLimitSensor(coordinator, entry),
            SonicareBrushHeadSerialSensor(coordinator, entry),
            SonicareBrushHeadDateSensor(coordinator, entry),
            SonicareBrushHeadRingIdSensor(coordinator, entry),
            SonicareBrushHeadNfcVersionSensor(coordinator, entry),
            SonicareBrushHeadTypeSensor(coordinator, entry),
            SonicareBrushHeadPayloadSensor(coordinator, entry),
        ])
    elif is_condor and serves_brushhead:
        entities.extend([
            SonicareBrushHeadWearSensor(coordinator, entry),
            SonicareBrushHeadSessionsSensor(coordinator, entry),
            SonicareBrushHeadUsageSensor(coordinator, entry),
            SonicareBrushHeadLimitSensor(coordinator, entry),
            SonicareBrushHeadSerialSensor(coordinator, entry),
            SonicareBrushHeadRingIdSensor(coordinator, entry),
            SonicareBrushHeadNfcVersionSensor(coordinator, entry),
        ])

    elif reckons_head_wear(entry.data):
        # Nothing read from the head: reckoned from the sessions since it
        # was changed, see button.py and date.py.
        entities.extend([
            SonicareBrushHeadWearSensor(coordinator, entry),
            SonicareBrushHeadSessionsSensor(coordinator, entry),
            SonicareBrushHeadUsageSensor(coordinator, entry),
        ])

    # RSSI sensor (direct BLE only — a bridge or gateway has no
    # advertisement RSSI here)
    if entry.data.get(CONF_TRANSPORT_TYPE) not in (
        TRANSPORT_ESP_BRIDGE, TRANSPORT_MQTT_GATEWAY,
    ):
        entities.append(SonicareRssiSensor(coordinator, entry))
        entities.append(SonicareAdapterSelectionSensor(coordinator, entry))

    # ESP bridge sub-device sensor (only for ESP transport)
    if entry.data.get(CONF_TRANSPORT_TYPE) == TRANSPORT_ESP_BRIDGE:
        entities.append(SonicareBridgeVersionSensor(coordinator, entry))
        entities.append(SonicareBridgeBuildSensor(coordinator, entry))
        entities.append(SonicareBridgeChipSensor(coordinator, entry))
        entities.append(SonicareBridgeBootTimeSensor(coordinator, entry))

    async_add_entities(entities)

    if entry.data.get(CONF_TRANSPORT_TYPE) == TRANSPORT_ESP_BRIDGE:
        _add_pairing_sensor_once_reported(coordinator, entry, async_add_entities)


def _add_pairing_sensor_once_reported(
    coordinator: PhilipsSonicareCoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the pairing sensor with the bridge's first report.

    Bridges before firmware 1.17.0 never send one; there the sensor would
    stay unknown for good.
    """
    remove: Callable[[], None] | None = None

    @callback
    def _check() -> None:
        nonlocal remove
        if getattr(coordinator.transport, "pairing", None) is None:
            return
        if remove is not None:
            remove()
            remove = None
        async_add_entities([SonicareBridgePairingSensor(coordinator, entry)])

    if getattr(coordinator.transport, "pairing", None) is not None:
        _check()
        return
    remove = coordinator.async_add_listener(_check)
    entry.async_on_unload(lambda: remove() if remove is not None else None)


# ---------------------------------------------------------------------------
# Battery
# ---------------------------------------------------------------------------
class SonicareBatterySensor(PhilipsSonicareEntity, SensorEntity):
    """Battery level sensor."""

    _attr_translation_key = "battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _data_key = "battery"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_battery"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("battery")


# ---------------------------------------------------------------------------
# Handle State
# ---------------------------------------------------------------------------
class SonicareHandleStateSensor(PhilipsSonicareEntity, SensorEntity):
    """Handle state sensor (off, standby, run, charge, ...)."""

    _attr_translation_key = "handle_state"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(HANDLE_STATES.values())
    _data_key = "handle_state"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_handle_state"

    def _restore_from_state(self, state: str) -> None:
        if self.coordinator.data is None:
            self.coordinator.data = {}
        self.coordinator.data["handle_state"] = state
        reverse = {v: k for k, v in HANDLE_STATES.items()}
        if state in reverse:
            self.coordinator.data["handle_state_value"] = reverse[state]

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("handle_state")

    @property
    def icon(self) -> str:
        state = self.coordinator.data.get("handle_state") if self.coordinator.data else None
        if state == "run":
            return "mdi:toothbrush-electric"
        if state == "charge":
            return "mdi:battery-charging"
        if state == "standby":
            return "mdi:toothbrush"
        return "mdi:toothbrush"


# ---------------------------------------------------------------------------
# Brushing Mode
# ---------------------------------------------------------------------------
class SonicareBrushingModeSensor(PhilipsSonicareEntity, SensorEntity):
    """Brushing mode sensor — accepts both Classic and Condor labels."""

    _attr_translation_key = "brushing_mode"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ALL_BRUSHING_MODE_LABELS
    _data_key = "brushing_mode"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushing_mode"
        self._model = entry.data.get("model") or ""

    @property
    def extra_state_attributes(self) -> dict | None:
        """How the mode paces the routine: which zones, and for how long.

        Both belong to the mode rather than to the sector reading: they
        change when somebody switches routine, not while brushing, and they
        are known before a session starts - the sector reads `no_sector`
        until the motor runs, but the mode is there all along, so a display
        can lay out the routine in advance.

        `sector_sequence` lists one zone per pacing step, repeats included:
        everything else about the pacing follows from it. `step_times_seconds`
        adds the one thing it cannot say - how long a step lasts - and is
        the length to divide a progress bar by. Where the mode is not known
        neither is published, and a consumer falls back to whatever it did
        before.
        """
        if not self.coordinator.data:
            return None
        mode = self.coordinator.data.get("brushing_mode")
        attributes: dict = {}
        sequence = sector_sequence(self._model, mode)
        if sequence is not None:
            attributes["sector_sequence"] = sequence
        steps = sector_step_seconds(
            self._model, mode, self.coordinator.data.get("routine_length")
        )
        if steps is not None:
            attributes["step_times_seconds"] = steps
        return attributes or None

    def _restore_from_state(self, state: str) -> None:
        if self.coordinator.data is None:
            self.coordinator.data = {}
        self.coordinator.data["brushing_mode"] = state
        if state in BRUSHING_MODE_VALUE_BY_LABEL:
            self.coordinator.data["brushing_mode_value"] = (
                BRUSHING_MODE_VALUE_BY_LABEL[state]
            )

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushing_mode")


# ---------------------------------------------------------------------------
# Brushing State
# ---------------------------------------------------------------------------
class SonicareBrushingStateSensor(PhilipsSonicareEntity, SensorEntity):
    """Brushing state sensor (off, on, pause)."""

    _attr_translation_key = "brushing_state"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(BRUSHING_STATES.values())
    _data_key = "brushing_state"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushing_state"

    def _restore_from_state(self, state: str) -> None:
        if self.coordinator.data is None:
            self.coordinator.data = {}
        self.coordinator.data["brushing_state"] = state
        reverse = {v: k for k, v in BRUSHING_STATES.items()}
        if state in reverse:
            self.coordinator.data["brushing_state_value"] = reverse[state]

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushing_state")


# ---------------------------------------------------------------------------
# Intensity
# ---------------------------------------------------------------------------
class SonicareIntensitySensor(PhilipsSonicareEntity, SensorEntity):
    """Intensity sensor (low, medium, high)."""

    _attr_translation_key = "intensity"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(INTENSITIES.values())
    _data_key = "intensity"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_intensity"

    def _restore_from_state(self, state: str) -> None:
        if self.coordinator.data is None:
            self.coordinator.data = {}
        self.coordinator.data["intensity"] = state
        reverse = {v: k for k, v in INTENSITIES.items()}
        if state in reverse:
            self.coordinator.data["intensity_value"] = reverse[state]

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("intensity")


# ---------------------------------------------------------------------------
# Brushing Time
# ---------------------------------------------------------------------------
class SonicareBrushingTimeSensor(PhilipsSonicareEntity, SensorEntity):
    """Current brushing time in seconds."""

    _attr_translation_key = "brushing_time"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 0
    _data_key = "brushing_time"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushing_time"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushing_time")


# ---------------------------------------------------------------------------
# Routine Length
# ---------------------------------------------------------------------------
class SonicareRoutineLengthSensor(PhilipsSonicareEntity, SensorEntity):
    """Routine length in seconds."""

    _attr_translation_key = "routine_length"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 0
    _data_key = "routine_length"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_routine_length"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("routine_length")


# ---------------------------------------------------------------------------
# Routine Countdown
# ---------------------------------------------------------------------------
class SonicareRoutineCountdownSensor(PhilipsSonicareEntity, SensorEntity):
    """Remaining brushing time (routine_length - brushing_time)."""

    _attr_translation_key = "routine_countdown"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 0
    _data_key = "brushing_time"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_routine_countdown"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        # Only show countdown during active brushing
        brushing = (
            self.coordinator.data.get("brushing_state") == "on"
            or self.coordinator.data.get("handle_state_value") == 2
        )
        if not brushing:
            return None
        routine = self.coordinator.data.get("routine_length")
        elapsed = self.coordinator.data.get("brushing_time")
        if routine is None or elapsed is None:
            return None
        return max(0, routine - elapsed)


# ---------------------------------------------------------------------------
# Number of Sectors (static per model)
# ---------------------------------------------------------------------------
class SonicareNumberOfSectorsSensor(PhilipsSonicareEntity, SensorEntity):
    """Number of brushing sectors (zones) for this model."""

    _attr_translation_key = "number_of_sectors"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:grid"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_number_of_sectors"
        self._sectors = number_of_sectors_for_model(entry.data.get("model") or "")

    @property
    def native_value(self) -> int:
        return self._sectors


# ---------------------------------------------------------------------------
# Sector (current, derived from brushing time)
# ---------------------------------------------------------------------------
class SonicareSectorSensor(PhilipsSonicareEntity, SensorEntity):
    """Current brushing sector, derived from elapsed time and the
    mode-specific visit sequence (so White+/Gum Health revisits are
    reported as the original anatomical sector, not a 7th/8th step)."""

    _attr_translation_key = "sector"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [
        f"sector_{i}" for i in range(1, SECTORS_PREMIUM + 1)
    ] + ["success", "no_sector"]
    _attr_icon = "mdi:map-marker"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_sector"
        self._model = entry.data.get("model") or ""

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        brushing = (
            self.coordinator.data.get("brushing_state") == "on"
            or self.coordinator.data.get("handle_state_value") == 2
        )
        elapsed = self.coordinator.data.get("brushing_time")
        routine = self.coordinator.data.get("routine_length")
        mode = self.coordinator.data.get("brushing_mode")
        if not brushing or elapsed is None or elapsed <= 0:
            return "no_sector"
        if routine is None or routine <= 0:
            return "no_sector"
        if elapsed >= routine:
            return "success"
        sector = current_sector(self._model, mode, elapsed, routine)
        if sector is None:
            return "no_sector"
        return f"sector_{sector}"


# ---------------------------------------------------------------------------
# Session ID
# ---------------------------------------------------------------------------
class SonicareSessionIdSensor(PhilipsSonicareEntity, SensorEntity):
    """Current session ID."""

    _attr_translation_key = "session_id"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:identifier"
    _data_key = "session_id"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_session_id"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("session_id")


# ---------------------------------------------------------------------------
# Latest Session ID
# ---------------------------------------------------------------------------
class SonicareLatestSessionIdSensor(PhilipsSonicareEntity, SensorEntity):
    """Latest session ID."""

    _attr_translation_key = "latest_session_id"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:identifier"
    _data_key = "latest_session_id"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_latest_session_id"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("latest_session_id")


# ---------------------------------------------------------------------------
# Last Session
# ---------------------------------------------------------------------------
def _routine_shape(model: str, record: dict) -> dict:
    """The pacing of a recorded routine, as far as the record can say.

    The order is left out where the mode is unknown: a sequence is a claim
    about which zones were announced, and inventing one would put zones in
    a recap that never came up. The step lengths survive that case as the
    even split every sequenceless mode uses anyway, and are left out only
    where the routine length itself is missing.
    """
    mode = record.get("brushing_mode")
    shape: dict = {}
    sequence = sector_sequence(model, mode)
    if sequence is not None:
        shape["sector_sequence"] = sequence
    steps = sector_step_seconds(model, mode, record.get("routine_length"))
    if steps is not None:
        shape["step_times_seconds"] = steps
    return shape


class SonicareLastSessionSensor(PhilipsSonicareEntity, SensorEntity):
    """When the handle's most recent stored session began.

    The state is a time rather than a duration because the handle's own
    record has no wall clock in it - what it counts is its own uptime, and a
    handle whose clock was never set counts from zero. Placing the session in
    real time takes a second reading of that same counter.

    The start rather than the end, because the start is what the handle
    stamps on the record; the end is the start plus ``duration_seconds``,
    which is right beside it. Anything reading this sensor gets the measured
    quantity and can do that sum itself.

    The session itself is in the attributes: how long it ran, what it was
    aiming for, and how it was set up. That keeps one reading for the session
    instead of one per field, and the reading carries a time, which is what
    "when did I last brush" actually asks.
    """

    _attr_translation_key = "last_session"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:timer-check-outline"
    _data_key = "last_session"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_last_session"
        self._model = entry.data.get("model") or ""

    def _record(self) -> dict | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("last_session")

    @property
    def native_value(self) -> datetime | None:
        record = self._record()
        if not record:
            return None
        # Stored as text so it survives the round trip through the config
        # entry store, which has no notion of a datetime.
        return dt_util.parse_datetime(record.get("started_at") or "")

    @property
    def extra_state_attributes(self) -> dict | None:
        record = self._record()
        if not record:
            return None
        return {
            "session_id": record.get("session_id"),
            # Which kind of account this is: ``retained_session`` was read
            # from the handle's own store, ``observed`` was written by this
            # integration from watching the session end - the same session,
            # but counted from the outside and without a number, until the
            # handle files its own and that one takes over. The first name
            # is the one the other integration exposing a record uses, so
            # anything reading both has a single word to test.
            "source": record.get("source"),
            "duration_seconds": record.get("duration"),
            # Named as the other integration that files a record names them,
            # so anything reading a session has one spelling to know rather
            # than one per handle. What a Sonicare calls the routine length
            # is the same number an Oral-B calls the target duration.
            "target_duration_seconds": record.get("routine_length"),
            "mode": record.get("brushing_mode"),
            "intensity": record.get("intensity"),
            # How the routine that ran was paced, under the same names the
            # mode carries them. Repeated here because a recap outlives the
            # session it describes: by the time anything draws it, the
            # handle may be set to another mode, and taking the pacing from
            # there would divide a Gum Health session into a Clean one's
            # steps. Derived from the two fields above rather than stored,
            # so an old record gains them without a migration.
            **_routine_shape(getattr(self, "_model", ""), record),
            # True where a session has finished that this record is not.
            # Ordinarily the gap it names is filled instead: the session is
            # written down as it ends and `source` says so. This is what is
            # left when that could not happen - a session whose end was seen
            # but whose length never was, because the link came up midway
            # through it or Home Assistant restarted. Then the older record
            # is all there is, and saying so beats presenting it as the
            # session somebody just brushed.
            "superseded": bool(record.get("superseded")),
            # How the state was arrived at, because the ways differ in what
            # they are worth: ``session_end`` was watched happening and
            # ``handle_date`` is the date the handle stamped it with, both
            # accurate to seconds; ``handle_clock`` was worked out from the
            # handle's own counter and lands within about a minute. A session
            # that can be placed no way at all is not filed, since this
            # reading is a time and an invented one would be read as real.
            "time_source": record.get("time_source"),
            # How far the handle's clock was off for this session, already
            # taken off the start. Left out where it was right.
            **({"clock_off_seconds": record["clock_off_seconds"]}
               if record.get("clock_off_seconds") else {}),
            # How long the session was brushed too hard, as the handle filed
            # it. Left out rather than set to nothing where there is no
            # reading: a missing reading read as zero would pass for a
            # session brushed gently throughout.
            **_pressure_seconds(record),
        }


def _pressure_seconds(record: dict) -> dict:
    """``pressure_seconds`` of a record, or nothing where it has no reading."""
    pressure = record.get("pressure")
    if isinstance(pressure, dict):
        seconds = pressure.get("too_high_seconds")
        if isinstance(seconds, (int, float)):
            return {"pressure_seconds": seconds}
    return {}


# ---------------------------------------------------------------------------
# Last Session Duration
# ---------------------------------------------------------------------------
class SonicareLastSessionDurationSensor(PhilipsSonicareEntity, SensorEntity):
    """How long the most recent stored session ran.

    Its own reading rather than only an attribute: this is the number worth
    plotting, and the one an automation asks about.
    """

    _attr_translation_key = "last_session_duration"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_icon = "mdi:timer-outline"
    _data_key = "last_session"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_last_session_duration"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return (self.coordinator.data.get("last_session") or {}).get("duration")


# ---------------------------------------------------------------------------
# Last Session High Pressure Time
# ---------------------------------------------------------------------------
class SonicareLastSessionHighPressureSensor(PhilipsSonicareEntity, SensorEntity):
    """How long the most recent stored session was brushed too hard.

    From what the handle filed beside the session rather than the live
    stream, so it is there whether or not anybody was connected while
    brushing. Its own reading rather than only an attribute, so that it can
    be plotted per session.
    """

    _attr_translation_key = "last_session_high_pressure"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _attr_icon = "mdi:arrow-collapse-down"
    _data_key = "last_session"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_last_session_high_pressure"

    def _recording(self) -> dict | None:
        if not self.coordinator.data:
            return None
        record = self.coordinator.data.get("last_session") or {}
        pressure = record.get("pressure") or {}
        # No reading is no reading, not a reading of zero.
        if "too_high_seconds" not in pressure:
            return None
        return pressure

    @property
    def native_value(self) -> float | None:
        pressure = self._recording()
        return pressure["too_high_seconds"] if pressure else None

    @property
    def extra_state_attributes(self) -> dict | None:
        pressure = self._recording()
        if not pressure:
            return None
        record = self.coordinator.data.get("last_session") or {}
        return {
            # Which session the reading belongs to, and when it began, so a
            # chart can place it on the session rather than on the moment
            # the reading arrived.
            "session_id": record.get("session_id"),
            "started_at": record.get("started_at"),
        }


# ---------------------------------------------------------------------------
# Session Count
# ---------------------------------------------------------------------------
class SonicareSessionCountSensor(PhilipsSonicareEntity, SensorEntity):
    """Total session count."""

    _attr_translation_key = "session_count"
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_icon = "mdi:counter"
    _data_key = "session_count"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_session_count"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("session_count")


# ---------------------------------------------------------------------------
# Motor Runtime
# ---------------------------------------------------------------------------
class SonicareMotorRuntimeSensor(PhilipsSonicareEntity, SensorEntity):
    """Total motor runtime in seconds."""

    _attr_translation_key = "motor_runtime"
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 0
    _attr_icon = "mdi:engine"
    _data_key = "motor_runtime"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_motor_runtime"

    # Ten years of brushing come to a few million seconds. Some handles read
    # a count that jumped by a date in Unix seconds (seen on an HX9992 at
    # 1.79e9) and has counted on from there: no runtime can be read from it,
    # and its jump would spoil the long-term statistics.
    PLAUSIBLE_MAX_S = 1_000_000_000

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        value = self.coordinator.data.get("motor_runtime")
        if isinstance(value, (int, float)) and value >= self.PLAUSIBLE_MAX_S:
            return None
        return value


# ---------------------------------------------------------------------------
# Brush Head Wear %
# ---------------------------------------------------------------------------
class SonicareBrushHeadWearSensor(PhilipsBrushHeadEntity, SensorEntity):
    """Brush head wear percentage."""

    _attr_translation_key = "brushhead_wear"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:chart-donut"
    _data_key = "brushhead_wear_pct"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_wear"

    @property
    def native_value(self) -> float | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushhead_wear_pct")


# ---------------------------------------------------------------------------
# Brush Head Usage
# ---------------------------------------------------------------------------
class SonicareBrushHeadUsageSensor(PhilipsBrushHeadEntity, SensorEntity):
    """Brush head lifetime usage (raw value)."""

    _attr_translation_key = "brushhead_usage"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:timer-sand"
    _data_key = "brushhead_lifetime_usage"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_usage"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushhead_lifetime_usage")


# ---------------------------------------------------------------------------
# Brush Head Limit
# ---------------------------------------------------------------------------
class SonicareBrushHeadLimitSensor(PhilipsBrushHeadEntity, SensorEntity):
    """Brush head lifetime limit (raw value)."""

    _attr_translation_key = "brushhead_limit"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:timer-sand-complete"
    _data_key = "brushhead_lifetime_limit"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_limit"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushhead_lifetime_limit")


# ---------------------------------------------------------------------------
# Brush Head Serial
# ---------------------------------------------------------------------------
class SonicareBrushHeadSerialSensor(PhilipsBrushHeadEntity, SensorEntity):
    """Brush head serial number."""

    _attr_translation_key = "brushhead_serial"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:barcode"
    _data_key = "brushhead_serial"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_serial"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        serial = self.coordinator.data.get("brushhead_serial")
        # Defensive: never surface the all-zeros "no chip read" placeholder as a
        # real serial (matches the coordinator's _is_valid_serial() logic).
        if serial and not any(c not in "0:" for c in serial):
            return None
        return serial


# ---------------------------------------------------------------------------
# Brush Head Date
# ---------------------------------------------------------------------------
class SonicareBrushHeadDateSensor(PhilipsBrushHeadEntity, SensorEntity):
    """Brush head production date."""

    _attr_translation_key = "brushhead_date"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:calendar"
    _data_key = "brushhead_date"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_date"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushhead_date")


# ---------------------------------------------------------------------------
# Brush Head Ring ID
# ---------------------------------------------------------------------------
class SonicareBrushHeadRingIdSensor(PhilipsBrushHeadEntity, SensorEntity):
    """Brush head NFC ring ID."""

    _attr_translation_key = "brushhead_ring_id"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:nfc-variant"
    _data_key = "brushhead_ring_id"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_ring_id"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushhead_ring_id")


# ---------------------------------------------------------------------------
# Brush Head NFC Version
# ---------------------------------------------------------------------------
class SonicareBrushHeadNfcVersionSensor(PhilipsBrushHeadEntity, SensorEntity):
    """Brush head NFC chip version."""

    _attr_translation_key = "brushhead_nfc_version"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:nfc"
    _data_key = "brushhead_nfc_version"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_nfc_version"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushhead_nfc_version")


# ---------------------------------------------------------------------------
# Brush Head Sessions Left
# ---------------------------------------------------------------------------
class SonicareBrushHeadSessionsSensor(PhilipsBrushHeadEntity, SensorEntity):
    """Estimated brushing sessions left on the head."""

    _attr_translation_key = "brushhead_sessions_left"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:counter"
    _data_key = "brushhead_sessions_left"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_sessions_left"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushhead_sessions_left")


# ---------------------------------------------------------------------------
# Brush Head Type
# ---------------------------------------------------------------------------
class SonicareBrushHeadTypeSensor(PhilipsBrushHeadEntity, SensorEntity):
    """Brush head type (adaptive_clean, sensitive, ...)."""

    _attr_translation_key = "brushhead_type"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(BRUSHHEAD_TYPES.values())
    _attr_icon = "mdi:toothbrush"
    _data_key = "brushhead_type"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_type"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushhead_type")

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        family = BRUSHHEAD_TYPE_FAMILY.get(self.native_value)
        if not family:
            return None
        letter, name = family
        return {"family_letter": letter, "family_name": name}


# ---------------------------------------------------------------------------
# Brush Head NFC Payload (raw hex)
# ---------------------------------------------------------------------------
class SonicareBrushHeadPayloadSensor(PhilipsBrushHeadEntity, SensorEntity):
    """Brush head NFC payload (raw hex data)."""

    _attr_translation_key = "brushhead_payload"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:nfc-variant"
    _data_key = "brushhead_payload"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_brushhead_payload"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("brushhead_payload")


# ---------------------------------------------------------------------------
# Model Number
# ---------------------------------------------------------------------------
class SonicareModelNumberSensor(PhilipsSonicareEntity, SensorEntity):
    """Model number."""

    _attr_translation_key = "model_number"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:information-outline"
    _data_key = "model_number"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_model_number"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("model_number")


# ---------------------------------------------------------------------------
# Firmware
# ---------------------------------------------------------------------------
class SonicareFirmwareSensor(PhilipsSonicareEntity, SensorEntity):
    """Firmware revision."""

    _attr_translation_key = "firmware"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:chip"
    _data_key = "firmware"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_firmware"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("firmware")


# ---------------------------------------------------------------------------
# Last Seen
# ---------------------------------------------------------------------------
class SonicareLastSeenSensor(PhilipsConnectionEntity, SensorEntity):
    """Last time the device was seen."""

    _attr_translation_key = "last_seen"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _data_key = "last_seen"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_last_seen"

    @property
    def native_value(self) -> datetime | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("last_seen")

    @property
    def available(self) -> bool:
        """Always available so the user can see when the device was last seen."""
        return True


# ---------------------------------------------------------------------------
# Activity (composite state derived from handle_state + brushing_state)
# ---------------------------------------------------------------------------
_ACTIVITY_STATES = [
    "initializing", "off", "standby", "brushing", "paused", "charging", "syncing",
]

_ACTIVITY_ICONS = {
    "initializing": "mdi:loading",
    "off": "mdi:power-standby",
    "standby": "mdi:toothbrush",
    "brushing": "mdi:toothbrush-electric",
    "paused": "mdi:pause-circle-outline",
    "charging": "mdi:battery-charging-outline",
    "syncing": "mdi:sync",
}


class SonicareActivitySensor(PhilipsSonicareEntity, SensorEntity):
    """Composite activity sensor derived from handle_state + brushing_state."""

    _attr_translation_key = "activity"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = _ACTIVITY_STATES

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_activity"

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self) -> str:
        data = self.coordinator.data
        if not data:
            return "off"

        if data.get("_connecting"):
            return "initializing"

        handle = data.get("handle_state")
        brushing = data.get("brushing_state")

        if handle == "run" or brushing == "on":
            return "brushing"
        if brushing == "pause":
            return "paused"
        # Stored sessions being fetched: the handle is awake for that, not
        # for anybody holding it.
        if self.coordinator.sync_progress:
            return "syncing"
        if handle == "charge":
            return "charging"
        if handle == "standby":
            return "standby"
        return "off"

    @property
    def icon(self) -> str:
        return _ACTIVITY_ICONS.get(self.native_value, "mdi:help-circle")


# ---------------------------------------------------------------------------
# Pressure (from sensor data stream 0x4130)
# ---------------------------------------------------------------------------
class SonicarePressureSensor(PhilipsSonicareEntity, SensorEntity):
    """Pressure sensor from IMU data stream (value in grams)."""

    _attr_translation_key = "pressure"
    _attr_icon = "mdi:arrow-collapse-down"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "g"
    _data_key = "pressure"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_pressure"

    @property
    def available(self) -> bool:
        if not self.coordinator.data:
            return False
        return self.coordinator.data.get("brushing_state") == "on"

    @property
    def native_value(self) -> int | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("pressure")


# ---------------------------------------------------------------------------
# Temperature (from sensor data stream 0x4130)
# ---------------------------------------------------------------------------
class SonicareTemperatureSensor(PhilipsSonicareEntity, SensorEntity):
    """Temperature sensor from IMU data stream."""

    _attr_translation_key = "temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = "\u00b0C"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _data_key = "temperature"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_temperature"

    @property
    def available(self) -> bool:
        if not self.coordinator.data:
            return False
        return self.coordinator.data.get("brushing_state") == "on"

    @property
    def native_value(self) -> float | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("temperature")


# ---------------------------------------------------------------------------
# Pressure State (from sensor data stream 0x4130)
# ---------------------------------------------------------------------------
class SonicarePressureStateSensor(PhilipsSonicareEntity, SensorEntity):
    """Pressure state enum (ok, optimal, too_high)."""

    _attr_translation_key = "pressure_state"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(PRESSURE_ALARM_STATES.values())
    _attr_icon = "mdi:arrow-collapse-down"
    _data_key = "pressure_state"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_pressure_state"

    @property
    def available(self) -> bool:
        if not self.coordinator.data:
            return False
        return self.coordinator.data.get("brushing_state") == "on"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get("pressure_state")


# ---------------------------------------------------------------------------
# Session history
# ---------------------------------------------------------------------------
class SonicareSessionHistorySensor(PhilipsSonicareEntity, SensorEntity):
    """The sessions collected from the handle's store.

    The state is how many are held, with a start or without - so it climbs
    with every one fetched and ends at the count the handle reports; how
    many of them have no start is in ``undated``. The newest with a start
    are listed in ``sessions``, newest first. The list is not recorded: it
    changes with every session and the recorder would keep a copy each time.
    """

    _attr_translation_key = "session_history"
    _attr_icon = "mdi:history"
    _attr_state_class = SensorStateClass.TOTAL
    _unrecorded_attributes = frozenset({
        "sessions", "fetching", "brushheads_waiting", "brushheads_done",
        "brushheads_total"})

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_session_history"

    @property
    def native_value(self) -> int:
        return len(self.coordinator.history.sessions)

    @property
    def extra_state_attributes(self) -> dict:
        history = self.coordinator.history
        return {
            "sessions": history.recent(),
            "undated": len(history.sessions) - sum(
                1 for v in history.sessions.values() if v.get("started_at")
            ),
            # Changes when a session is given to somebody, which leaves the
            # count as it was.
            "updated_at": history.updated_at,
            **self._sync_attributes(),
            **self._head_attributes(),
        }

    def _head_attributes(self) -> dict:
        """What tells a card that whose session is whose has changed."""
        coord = self.coordinator
        if not coord.fetches_heads:
            return {}
        owners = coord.head_owners
        progress = coord.head_progress
        return {
            "sessions_with_brushhead": sum(
                1 for s in coord.history.sessions.values()
                if s.get("brushhead_serial")
            ),
            "brushheads_updated": owners.updated if owners else None,
            # Still to fetch, and how far a run fetching them has got.
            "brushheads_waiting": coord.history.heads_waiting,
            **({"brushheads_done": progress["done"],
                "brushheads_total": progress["total"]} if progress else {}),
        }

    def _sync_attributes(self) -> dict:
        """Progress of fetching stored sessions, while that runs."""
        progress = self.coordinator.sync_progress
        if not progress:
            return {"syncing": False,
                    "fetching": bool(getattr(self.coordinator, "fetching_quietly", False))}
        return {
            "syncing": True,
            "sync_done": progress["done"],
            "sync_total": progress["total"],
            "sync_started": progress["started"],
        }


# ---------------------------------------------------------------------------
# Handle clock
# ---------------------------------------------------------------------------
class SonicareHandleTimeSensor(PhilipsSonicareEntity, SensorEntity):
    """The time on the handle's clock, where it is set to the date.

    The integration sets it on connect, so this mostly reads the moment of
    the last connect. A clock still counting from zero - never set, or reset
    by a flat battery - has no date to show, and reads as unknown.
    """

    _attr_translation_key = "handle_time"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:clock-outline"
    _data_key = "handle_time"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_handle_time"

    @property
    def native_value(self) -> datetime | None:
        if not self.coordinator.data:
            return None
        value = self.coordinator.data.get("handle_time")
        if not isinstance(value, int) or value < HANDLE_CLOCK_DATE_MIN:
            return None
        return datetime.fromtimestamp(value, timezone.utc)


# ---------------------------------------------------------------------------
# RSSI (BLE signal strength, direct BLE only)
# ---------------------------------------------------------------------------
class SonicareRssiSensor(PhilipsConnectionEntity, SensorEntity):
    """BLE RSSI signal strength."""

    _attr_translation_key = "rssi"
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = "dBm"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_rssi"

    @property
    def native_value(self) -> int | None:
        # When actively connected, prefer the RSSI from the scanner carrying
        # the link — the global advert cache may show a stronger signal on a
        # different scanner that isn't serving the connection.
        live_rssi = self.coordinator.transport.connection_rssi
        if live_rssi is not None:
            return live_rssi
        service_info = async_last_service_info(self.hass, self._device_id)
        if service_info is None or service_info.rssi is None:
            return None
        # -127 is habluetooth/BlueZ sentinel for "no fresh advertisement"
        if service_info.rssi <= -127:
            return None
        return service_info.rssi


# ---------------------------------------------------------------------------
# Adapter (host hciN / ESPHome proxy name / ESP bridge name)
# ---------------------------------------------------------------------------
class SonicareAdapterSensor(PhilipsConnectionEntity, SensorEntity):
    """Adapter currently carrying the BLE connection."""

    _attr_translation_key = "adapter"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:bluetooth-connect"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_adapter"
        self._fixed_source = entry.options.get(CONF_BLUETOOTH_ADAPTER, BLUETOOTH_ADAPTER_AUTO)

    @property
    def native_value(self) -> str | None:
        path = self.coordinator.transport.connection_path
        if path or self._fixed_source == BLUETOOTH_ADAPTER_AUTO:
            return path
        # A fixed adapter is the only path there can be, so name it even
        # while the toothbrush is asleep.
        return _scanner_name_by_source(self.hass, self._fixed_source) or self._fixed_source


class SonicareAdapterTypeSensor(PhilipsConnectionEntity, SensorEntity):
    """Classification of the active BLE transport.

    Surfaces the same enum the coordinator uses internally to decide
    whether an eager-SMP probe-read is required before the subscribe
    burst. Useful as a diagnostic when troubleshooting connection
    quality across mixed adapter setups.
    """

    _attr_translation_key = "adapter_type"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["direct_ble", "esp_bridge", "stock_proxy", "mqtt_gateway", "unknown"]
    _attr_icon = "mdi:transit-connection-variant"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_adapter_type"

    @property
    def native_value(self) -> str:
        return self.coordinator.adapter_type


class SonicareAdapterSelectionSensor(PhilipsConnectionEntity, SensorEntity):
    """Whether Home Assistant picks the adapter or the option fixes one.

    Direct BLE only. Changing the option reloads the entry, so reading
    the options here is always current.
    """

    _attr_translation_key = "adapter_selection"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["automatic", "fixed"]
    _attr_icon = "mdi:bluetooth-settings"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_adapter_selection"
        self._source = entry.options.get(CONF_BLUETOOTH_ADAPTER, BLUETOOTH_ADAPTER_AUTO)

    @property
    def native_value(self) -> str:
        return "automatic" if self._source == BLUETOOTH_ADAPTER_AUTO else "fixed"

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        if self._source == BLUETOOTH_ADAPTER_AUTO:
            return None
        # The name is only known while the scanner is registered.
        name = _scanner_name_by_source(self.hass, self._source)
        return {"fixed_adapter": name or self._source, "source": self._source}


# ---------------------------------------------------------------------------
# ESP Bridge Version (on bridge sub-device)
# ---------------------------------------------------------------------------
class SonicareBridgeVersionSensor(PhilipsConnectionEntity, SensorEntity):
    """ESP bridge firmware component version."""

    _attr_translation_key = "bridge_version"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:chip"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_bridge_version"

    @property
    def native_value(self) -> str | None:
        transport = self.coordinator.transport
        return getattr(transport, "bridge_version", None)


# ---------------------------------------------------------------------------
# ESP Bridge Build (on bridge sub-device)
# ---------------------------------------------------------------------------
class SonicareBridgeBuildSensor(PhilipsConnectionEntity, SensorEntity):
    """Build environment of the running bridge firmware.

    The same bridge version can sit on different ESPHome/ESP-IDF stacks,
    which behave differently at runtime (Bluedroid fixes ship via ESP-IDF)
    — so surface what the firmware was actually compiled with. Reported by
    bridge firmware >= 1.10.0; stays unknown on older firmware.
    """

    _attr_translation_key = "bridge_build"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:hammer-wrench"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_bridge_build"

    @property
    def native_value(self) -> str | None:
        transport = self.coordinator.transport
        esphome = getattr(transport, "esphome_version", None)
        idf = getattr(transport, "idf_version", None)
        parts = []
        if esphome:
            parts.append(f"ESPHome {esphome}")
        if idf:
            parts.append(f"IDF {idf}")
        return " / ".join(parts) if parts else None

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        transport = self.coordinator.transport
        attrs = {}
        if esphome := getattr(transport, "esphome_version", None):
            attrs["esphome_version"] = esphome
        if idf := getattr(transport, "idf_version", None):
            attrs["idf_version"] = idf
        return attrs or None


# ---------------------------------------------------------------------------
# ESP Bridge Chip (on bridge sub-device)
# ---------------------------------------------------------------------------
class SonicareBridgeChipSensor(PhilipsConnectionEntity, SensorEntity):
    """Chip of the bridge and where it resolves rotating addresses.

    Chips other than the classic ESP32 resolve rotating addresses in the
    Bluetooth controller unless the firmware is built with
    -DCONFIG_BT_BLE_RPA_SUPPORTED=0 (see the rotating-address known issue).
    Reported by bridge firmware >= 1.14.2; stays unknown on older firmware.
    """

    _attr_translation_key = "bridge_chip"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:chip"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_bridge_chip"

    @property
    def native_value(self) -> str | None:
        chip = getattr(self.coordinator.transport, "chip", None)
        if not chip:
            return None
        # "esp32s3" → "ESP32-S3", "esp32" stays "ESP32".
        name = chip.upper()
        if name.startswith("ESP32") and len(name) > 5:
            name = f"ESP32-{name[5:]}"
        return name

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        addr_res = getattr(self.coordinator.transport, "addr_res", None)
        if not addr_res:
            return None
        return {
            "address_resolution": {
                "host": "host",
                "ctrl": "controller",
                "ctrl_priv": "controller_privacy",
            }.get(addr_res, addr_res)
        }


# ---------------------------------------------------------------------------
# Pairing between ESP bridge and brush (on bridge sub-device)
# ---------------------------------------------------------------------------
class SonicareBridgePairingSensor(PhilipsConnectionEntity, SensorEntity):
    """Whether the bridge can still use its pairing with the brush.

    Tells a sleeping brush from one the bridge lost. Reported by bridge
    firmware >= 1.17.0.
    """

    _attr_translation_key = "bridge_pairing"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["paired", "auth_failed", "not_paired", "not_required"]
    _attr_icon = "mdi:key-link"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_bridge_pairing"

    @property
    def native_value(self) -> str | None:
        return self.coordinator.bridge_pairing_state

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        pairing = getattr(self.coordinator.transport, "pairing", None)
        if pairing is None:
            return None
        attrs: dict[str, Any] = {"failed_connections": pairing.fail_count}
        if pairing.fail_reason:
            attrs["last_failure"] = pairing.fail_reason
        return attrs


# ---------------------------------------------------------------------------
# ESP Bridge Last Boot (on bridge sub-device)
# ---------------------------------------------------------------------------
class SonicareBridgeBootTimeSensor(PhilipsConnectionEntity, SensorEntity):
    """ESP bridge boot timestamp (refreshed only on detected restart)."""

    _attr_translation_key = "bridge_boot_time"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:restart"

    def __init__(self, coordinator: PhilipsSonicareCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{self._device_id}_bridge_boot_time"

    @property
    def native_value(self) -> datetime | None:
        transport = self.coordinator.transport
        return getattr(transport, "bridge_boot_time", None)
