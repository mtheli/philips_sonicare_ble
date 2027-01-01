# custom_components/philips_sonicare/__init__.py
from __future__ import annotations

import json
import logging
from typing import Any

import voluptuous as vol

import homeassistant.helpers.config_validation as cv
from homeassistant.util import dt as dt_util

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components.bluetooth import async_rediscover_address
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)

from .const import (
    HANDLE_CLOCK_DATE_MIN,
    DOMAIN,
    CONF_ADDRESS,
    CONF_AREA,
    CONF_AREA_PICKED,
    CONF_SERVICES,
    CONDOR_PORT_BRUSHHEAD,
    CONDOR_PORT_SENSORDATA,
    CONDOR_PORT_SESSIONSTORAGE,
    condor_serves_port,
    supports_stored_sessions,
    reckons_head_wear,
    learned_condor_ports,
    CONF_TRANSPORT_TYPE,
    TRANSPORT_ESP_BRIDGE,
    TRANSPORT_MQTT_GATEWAY,
    CONF_ESP_DEVICE_NAME,
    CONF_ESP_BRIDGE_ID,
    CONF_BOND_ADDRESS,
    CONF_PENDING_IDENTITY,
    CONF_PIPELINED_READS,
    CONF_BLUETOOTH_ADAPTER,
    CONF_SESSION_BRUSHHEADS,
    DEFAULT_SESSION_BRUSHHEADS,
    DEFAULT_PIPELINED_READS,
    CHAR_SERVICE_MAP,
    SVC_CONDOR,
)
from . import capture
from .brushheads import (
    PERSON_DOMAIN,
    async_get_owners,
    async_remove_owners,
    normalize_serial,
    person_entity,
    person_id,
)
from .coordinator import PhilipsSonicareCoordinator, async_remove_stored_data
from .exceptions import TransportError
from .helpers import async_get_own_device, esphome_service_id
from .transport import (
    BleakTransport,
    EspBridgeTransport,
    async_unpair_bridge_slot,
    UNPAIR_OK,
    UNPAIR_UNAVAILABLE,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.UPDATE,
    Platform.BUTTON,
    Platform.DATE,
]

SERVICE_READ_CHARACTERISTIC = "read_characteristic"
SERVICE_WRITE_CHARACTERISTIC = "write_characteristic"
SERVICE_FORCE_WAKE = "force_wake"
SERVICE_CAPTURE_GATT = "capture_gatt"
SERVICE_SET_CLOCK_BASIS = "set_clock_basis"
SERVICE_ESTIMATE_RUN = "estimate_run"
SERVICE_GET_SESSIONS = "get_sessions"
SERVICE_RETRY_SESSIONS = "retry_sessions"
SERVICE_SET_DATE_SKEW = "set_date_skew"
# Ten years: a brush can come with a date of its own that is months off.
MAX_DATE_SKEW_S = 10 * 365 * 86400
SERVICE_ASSIGN_BRUSHHEAD = "assign_brushhead"
SERVICE_ASSIGN_SESSION = "assign_session"
# Ends the listener _watch_people sets up.
_PEOPLE_WATCH = f"{DOMAIN}_people_watch"


def _history_coordinator(
    hass: HomeAssistant, call: ServiceCall,
) -> tuple[Any, dict[str, Any] | None]:
    """The coordinator a session-history action names, or why there is none."""
    entry_id = call.data.get("entry_id")
    entity_id = call.data.get("entity_id")
    if entity_id:
        # Any entity of the brush names it: easier to look up than the entry
        # id, and a chart already shows one of them.
        ent = er.async_get(hass).async_get(entity_id)
        if ent is None or ent.platform != DOMAIN or not ent.config_entry_id:
            return None, {"status": "no_device", "sessions": []}
        entry_id = ent.config_entry_id
    if entry_id and entry_id not in hass.data.get(DOMAIN, {}):
        # Not the first entry instead: another brush's sessions would pass
        # for the ones asked for.
        return None, {"status": "no_device", "sessions": []}
    if not entry_id and len(hass.data.get(DOMAIN, {})) > 1:
        # Nothing names the brush and there is more than one: the first
        # one's sessions would pass for whichever was meant.
        return None, {"status": "ambiguous", "sessions": []}
    coord = _get_coordinator(hass, entry_id)
    if not coord:
        return None, {"status": "no_device", "sessions": []}
    if not coord.keeps_history:
        return None, {"status": "no_history", "address": coord.address,
                      "entry_id": coord.entry.entry_id, "sessions": []}
    return coord, None


async def _check_control(hass: HomeAssistant, call: ServiceCall, coord: Any) -> None:
    """Refuse a user who may not control the brush whose session is meant."""
    if call.context.user_id is None:
        return
    user = await hass.auth.async_get_user(call.context.user_id)
    entity_id = call.data.get("entity_id") or er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{coord.entry.data.get(CONF_ADDRESS)}_session_history")
    if user is None or not (
            user.permissions.check_entity(entity_id, POLICY_CONTROL)
            if entity_id else user.is_admin):
        raise Unauthorized(
            context=call.context, entity_id=entity_id, permission=POLICY_CONTROL)


def _watch_people(hass: HomeAssistant) -> None:
    """Have the cards ask again once a person with sessions is renamed or gone.

    Sessions hold the person's id, so nothing is changed in them.
    """
    @callback
    def _changed(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        data = event.data
        if not data["entity_id"].startswith(f"{PERSON_DOMAIN}.") or not (
                data["action"] == "remove" or "old_entity_id" in data):
            return
        for loaded in hass.data.get(DOMAIN, {}).values():
            coord = loaded["coordinator"]
            if coord.history.assigned_people:
                coord.history.touch()
                coord.async_update_listeners()

    hass.data[_PEOPLE_WATCH] = hass.bus.async_listen(
        er.EVENT_ENTITY_REGISTRY_UPDATED, _changed)


def _get_coordinator(hass: HomeAssistant, entry_id: str | None):
    """Resolve coordinator from entry_id or use first available."""
    if entry_id and entry_id in hass.data[DOMAIN]:
        return hass.data[DOMAIN][entry_id]["coordinator"]
    first = next(iter(hass.data[DOMAIN].values()), None)
    return first["coordinator"] if first else None


def _async_get_esphome_device(
    dev_reg: dr.DeviceRegistry, esp_mac: str, esp_entry: ConfigEntry
) -> dr.DeviceEntry | None:
    """Return the ESPHome node's own device entry, never a composite.

    HA 2026.8 split every device that belonged to more than one config entry.
    An ESP running bluetooth_proxy is exactly that case — its device entry was
    shared by the esphome and bluetooth entries — so a lookup by MAC connection
    alone now matches both splits and is answered with a synthesized read-only
    composite whose id no longer refers to a registered device. Passing that id
    as via_device_id is deprecated: it resolves to an arbitrary split today and
    stops resolving in HA 2027.8. Scoping the lookup to the ESPHome entry makes
    it unambiguous — connections are unique within a config entry.

    async_get_device_by_connection is itself new in 2026.8, hence the fallback:
    on older cores the split doesn't exist and the plain lookup is correct.
    """
    if hasattr(dev_reg, "async_get_device_by_connection"):
        return dev_reg.async_get_device_by_connection(
            (dr.CONNECTION_NETWORK_MAC, esp_mac), esp_entry.entry_id
        )
    return dev_reg.async_get_device(
        connections={(dr.CONNECTION_NETWORK_MAC, esp_mac)}
    )


def _async_link_via_esp_device(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Link the Sonicare device to its ESP32 bridge in the device registry."""
    esp_device_name = entry.data[CONF_ESP_DEVICE_NAME]
    dev_reg = dr.async_get(hass)

    # Find the ESPHome config entry matching our bridge device name.
    # ESPHome stores device_name in mDNS form (atom-lite); we store it
    # in service-id form (atom_lite). Normalize the entry side and compare.
    esp_mac: str | None = None
    esp_entry: ConfigEntry | None = None
    target = esphome_service_id(esp_device_name)
    for esphome_entry in hass.config_entries.async_entries("esphome"):
        entry_name = esphome_service_id(esphome_entry.data.get("device_name", ""))
        if entry_name == target:
            esp_mac = esphome_entry.unique_id
            esp_entry = esphome_entry
            break

    if not esp_mac or esp_entry is None:
        _LOGGER.debug("ESPHome config entry for '%s' not found", esp_device_name)
        return

    esp_device = _async_get_esphome_device(dev_reg, esp_mac, esp_entry)
    if not esp_device:
        _LOGGER.debug("ESPHome device for '%s' not in registry", esp_device_name)
        return

    device_id = entry.data.get(CONF_ADDRESS) or esp_device_name

    # Link Sonicare toothbrush device → ESPHome device
    sonicare_device = async_get_own_device(dev_reg, device_id, entry.entry_id)
    if sonicare_device:
        dev_reg.async_update_device(sonicare_device.id, via_device_id=esp_device.id)
        _LOGGER.info("Linked Sonicare device to ESP bridge '%s'", esp_device_name)

    # Link ESP Bridge sub-device → ESPHome device
    bridge_device = async_get_own_device(
        dev_reg, f"{device_id}_bridge", entry.entry_id
    )
    if bridge_device:
        dev_reg.async_update_device(bridge_device.id, via_device_id=esp_device.id)
        _LOGGER.info("Linked Bridge sub-device to ESP '%s'", esp_device_name)


def _async_link_sub_devices(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Hang the Brush Head and Connection sub-devices under the brush.

    DeviceInfo(via_device=…) is deprecated since HA 2026.8 and its replacement,
    via_device_id, needs the parent's registry id — which the entities cannot
    know when they are built. The devices exist once the platforms are set up,
    so the link is made here instead. Only an unset link is filled: the ESP
    bridge path moves the Connection device under the ESPHome node, and that
    must survive a restart.
    """
    device_id = entry.data.get(
        CONF_ADDRESS, entry.data.get(CONF_ESP_DEVICE_NAME, "unknown")
    )
    dev_reg = dr.async_get(hass)
    main_device = async_get_own_device(dev_reg, device_id, entry.entry_id)
    if main_device is None:
        _LOGGER.debug(
            "Sonicare device '%s' not in registry, sub-devices left unlinked",
            device_id,
        )
        return
    for suffix in ("_brushhead", "_bridge"):
        sub_device = async_get_own_device(
            dev_reg, f"{device_id}{suffix}", entry.entry_id
        )
        if sub_device is not None and sub_device.via_device_id is None:
            dev_reg.async_update_device(sub_device.id, via_device_id=main_device.id)


def _async_apply_picked_area(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Give the devices the area picked during setup, once.

    Forgotten afterwards: from then on it is changed on the devices, and an
    area renamed or deleted later must not come back with a restart. Set even
    where there is one, which a brush set up before brings along.
    """
    if not (area_id := entry.data.get(CONF_AREA_PICKED)):
        return
    if ar.async_get(hass).async_get_area(area_id):
        dev_reg = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
            dev_reg.async_update_device(device.id, area_id=area_id)
    hass.config_entries.async_update_entry(
        entry, data={k: v for k, v in entry.data.items() if k != CONF_AREA_PICKED}
    )


def _async_apply_yaml_area(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Fill the device's area_id from CONF_AREA when unset.

    DeviceInfo.suggested_area only applies at device-creation time, so
    upgrading an existing install with a new YAML ``area:`` value won't
    move the device on its own. We fill the gap here — but only when
    area_id is currently None, to avoid overwriting a user's manual
    assignment. Sub-devices (Connection, Brush Head) inherit the same
    area so the whole device group stays grouped in the HA UI.
    """
    area_name = entry.data.get(CONF_AREA)
    if not area_name:
        return

    device_id = entry.data.get(CONF_ADDRESS) or entry.data.get(CONF_ESP_DEVICE_NAME)
    if not device_id:
        return

    dev_reg = dr.async_get(hass)
    device = async_get_own_device(dev_reg, device_id, entry.entry_id)
    if device is None:
        return

    area = ar.async_get(hass).async_get_or_create(area_name)

    if device.area_id is None:
        dev_reg.async_update_device(device.id, area_id=area.id)
        _LOGGER.info("Applied YAML area '%s' to Sonicare device", area_name)

    # Sub-devices belong to the same config_entry; the ESP host device lives
    # in its own esphome entry and won't appear here. The Connection sub-device
    # has its ``via_device_id`` rewired to the ESP host (see
    # ``_async_link_via_esp_device``), so we deliberately don't filter on it.
    for sub_device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        if sub_device.id == device.id:
            continue
        if sub_device.area_id is not None:
            continue
        dev_reg.async_update_device(sub_device.id, area_id=area.id)
        _LOGGER.info(
            "Applied YAML area '%s' to sub-device '%s'", area_name, sub_device.name
        )


# Entities that exist on Condor only when the handle serves a given port.
# Suffixes are the unique-id tails the platforms build from the device id.
_BRUSHHEAD_ENTITIES: tuple[tuple[str, str], ...] = (
    ("sensor", "brushhead_wear"),
    ("sensor", "brushhead_usage"),
    ("sensor", "brushhead_limit"),
    ("sensor", "brushhead_serial"),
    ("sensor", "brushhead_ring_id"),
    ("sensor", "brushhead_nfc_version"),
    ("sensor", "brushhead_sessions_left"),
    ("binary_sensor", "brushhead_counterfeit"),
    ("select", "brushhead_person"),
)
# The ones a handle without a tag reader still has, reckoned from its sessions.
_RECKONED_ENTITIES = {
    "brushhead_wear", "brushhead_usage", "brushhead_sessions_left"}
_SENSORDATA_ENTITIES: tuple[tuple[str, str], ...] = (
    ("sensor", "pressure_state"),
    ("sensor", "temperature"),
)


@callback
def _async_drop_unserved_condor_entities(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Remove registry rows for Condor ports this handle does not serve.

    Without this, an entity that stops being created just lingers as an
    orphan: present in the registry, never written to, indistinguishable from
    one waiting for data.

    Every gate here defaults to "serves it" while no port list has been
    learned. That is the opposite default from the platforms for
    ``SessionStorage`` — deliberately, because the two sides fail safe in
    opposite directions: not creating an entity is reversible, removing one
    is not.
    """
    services = {s.lower() for s in entry.data.get(CONF_SERVICES, [])}
    if SVC_CONDOR.lower() not in services:
        return
    ports = learned_condor_ports(entry.data)
    model = entry.data.get("model") or ""

    unserved: list[tuple[str, str]] = []
    drop_brushhead_device = not condor_serves_port(
        ports, CONDOR_PORT_BRUSHHEAD, default=True
    )
    if drop_brushhead_device:
        reckoned = reckons_head_wear(entry.data)
        unserved.extend(
            e for e in _BRUSHHEAD_ENTITIES
            if not (reckoned and e[1] in _RECKONED_ENTITIES))
        drop_brushhead_device = not reckoned
    if not condor_serves_port(ports, CONDOR_PORT_SENSORDATA, default=True):
        unserved.extend(_SENSORDATA_ENTITIES)
    if not condor_serves_port(ports, CONDOR_PORT_SESSIONSTORAGE, default=True):
        # The session counter only ever comes from this port. The latest-id
        # sensor has a second source — a Kids handle keeps the records without
        # a storage service — so it survives where that fallback applies.
        unserved.append(("sensor", "session_count"))
        if not supports_stored_sessions(model, services):
            unserved.append(("sensor", "latest_session_id"))

    if not unserved:
        return

    ent_reg = er.async_get(hass)
    device_id = entry.data.get(
        CONF_ADDRESS, entry.data.get(CONF_ESP_DEVICE_NAME, "unknown")
    )
    for platform, suffix in unserved:
        entity_id = ent_reg.async_get_entity_id(
            platform, DOMAIN, f"{device_id}_{suffix}"
        )
        if entity_id:
            ent_reg.async_remove(entity_id)
            _LOGGER.debug("Removed %s: the handle does not serve its port", entity_id)

    if drop_brushhead_device:
        _async_drop_brushhead_subdevice(hass, entry, device_id)


@callback
def _async_drop_brushhead_subdevice(
    hass: HomeAssistant, entry: ConfigEntry, device_id: str
) -> None:
    """Remove the now-empty Brush Head sub-device.

    Home Assistant only prunes devices that nothing references, and this one
    is still referenced by the config entry — so dropping its last entity
    would otherwise leave an empty sub-device sitting under the handle.
    """
    dev_reg = dr.async_get(hass)
    device = async_get_own_device(dev_reg, f"{device_id}_brushhead", entry.entry_id)
    if device is None:
        return
    dev_reg.async_remove_device(device.id)
    _LOGGER.debug(
        "Removed the Brush Head sub-device: handle does not serve the %s port",
        CONDOR_PORT_BRUSHHEAD,
    )


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate an existing config entry to the current schema."""
    if entry.version > 1:
        # Downgraded from a future major version — refuse rather than guess.
        return False

    if entry.minor_version < 2:
        # 0.15.1 (#23): Motor Runtime and Handle Time have no meaning on the
        # Condor protocol and were removed from the entity set. Drop the stale
        # registry rows earlier versions created; Classic devices keep them.
        _async_migrate_drop_condor_classic_sensors(hass, entry)
        hass.config_entries.async_update_entry(entry, minor_version=2)

    _LOGGER.debug(
        "Migrated entry %s to version %s.%s",
        entry.entry_id,
        entry.version,
        entry.minor_version,
    )
    return True


@callback
def _async_migrate_drop_condor_classic_sensors(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Remove the Classic-only Motor Runtime / Handle Time sensors on Condor.

    Added in 0.15.1. Safe to delete once all Condor users have run >= 0.15.1
    (from ~0.17.0 onward this only ever no-ops).
    """
    services = {s.lower() for s in entry.data.get(CONF_SERVICES, [])}
    if SVC_CONDOR.lower() not in services:
        return

    ent_reg = er.async_get(hass)
    device_id = entry.data.get(
        CONF_ADDRESS, entry.data.get(CONF_ESP_DEVICE_NAME, "unknown")
    )
    for suffix in ("motor_runtime", "handle_time"):
        entity_id = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{device_id}_{suffix}"
        )
        if entity_id:
            ent_reg.async_remove(entity_id)
            _LOGGER.debug(
                "Migration 0.15.1: removed Classic-only sensor %s on Condor device",
                entity_id,
            )


@callback
def _async_migrate_to_identity(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Re-key an ESP bridge entry from its bond address to the brush's identity.

    The coordinator records the identity as pending once a bridge (firmware
    1.15.0+) reports one that differs from the entry's address, which is the
    bond address of a brush with a rotating address. Here, before any
    platform registers its entities, the entities, devices and the entry move
    to the identity: entity_ids stay, so history, names and areas carry over.
    Everything is checked first; on any collision nothing changes.
    """
    identity = entry.data.get(CONF_PENDING_IDENTITY)
    old = entry.data.get(CONF_ADDRESS)
    if not identity:
        return
    data = dict(entry.data)
    data.pop(CONF_PENDING_IDENTITY)
    if not old or identity.upper() == old.upper():
        hass.config_entries.async_update_entry(entry, data=data)
        return

    def _rekey(value: str) -> str | None:
        if value == old:
            return identity
        if value.startswith(f"{old}_"):
            return identity + value[len(old):]
        return None

    def _give_up(reason: str) -> None:
        # Drop the pending identity, or every setup would try again; the
        # entry keeps working on its bond address.
        _LOGGER.warning(
            "%s: not switching to the toothbrush identity %s: %s",
            old, identity, reason,
        )
        hass.config_entries.async_update_entry(entry, data=data)

    for other in hass.config_entries.async_entries(DOMAIN):
        if other.entry_id != entry.entry_id and other.unique_id == identity:
            _give_up(f"entry '{other.title}' already uses it")
            return

    ent_reg = er.async_get(hass)
    entity_moves: list[tuple[str, str]] = []
    for ent in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        new_uid = _rekey(ent.unique_id)
        if new_uid is None:
            continue
        if ent_reg.async_get_entity_id(ent.domain, DOMAIN, new_uid):
            _give_up(f"an entity with unique_id {new_uid} exists")
            return
        entity_moves.append((ent.entity_id, new_uid))

    dev_reg = dr.async_get(hass)
    device_moves: list[tuple[str, set, set]] = []
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        identifiers = {
            (domain, _rekey(value) or value) if domain == DOMAIN else (domain, value)
            for domain, value in device.identifiers
        }
        connections = {
            (kind, identity)
            if kind == dr.CONNECTION_BLUETOOTH and value.upper() == old.upper()
            else (kind, value)
            for kind, value in device.connections
        }
        if identifiers == device.identifiers and connections == device.connections:
            continue
        for identifier in identifiers - device.identifiers:
            taken = async_get_own_device(dev_reg, identifier[1], entry.entry_id)
            if taken is not None and taken.id != device.id:
                _give_up(f"a device with identifier {identifier[1]} exists")
                return
        device_moves.append((device.id, identifiers, connections))

    for entity_id, new_uid in entity_moves:
        ent_reg.async_update_entity(entity_id, new_unique_id=new_uid)
    for device_id, identifiers, connections in device_moves:
        dev_reg.async_update_device(
            device_id, new_identifiers=identifiers, new_connections=connections
        )

    from homeassistant.helpers import issue_registry as ir

    # The repair issues are keyed by the address; their checks re-create
    # them under the identity if they still apply.
    ir.async_delete_issue(
        hass, DOMAIN, f"esp_bridge_rotating_address_{old.lower()}"
    )
    ir.async_delete_issue(hass, DOMAIN, f"brushhead_counterfeit_{old}")
    ir.async_delete_issue(
        hass, DOMAIN, f"stock_proxy_encryption_{old.lower()}"
    )
    ir.async_delete_issue(hass, DOMAIN, f"esp_bridge_pairing_{old.lower()}")

    data[CONF_ADDRESS] = identity
    data.setdefault(CONF_BOND_ADDRESS, old)
    hass.config_entries.async_update_entry(entry, unique_id=identity, data=data)
    _LOGGER.info(
        "%s: switched to the toothbrush identity %s (%d entities, %d devices)",
        old, identity, len(entity_moves), len(device_moves),
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Philips Sonicare from a config entry."""
    if entry.data.get(CONF_TRANSPORT_TYPE) == TRANSPORT_ESP_BRIDGE:
        _async_migrate_to_identity(hass, entry)
    address = entry.data.get("address", "")
    transport_type = entry.data.get(CONF_TRANSPORT_TYPE)

    if transport_type == TRANSPORT_ESP_BRIDGE:
        esp_device_name = entry.data[CONF_ESP_DEVICE_NAME]
        esp_bridge_id = entry.data.get(CONF_ESP_BRIDGE_ID, "")
        transport = EspBridgeTransport(
            hass,
            address,
            esp_device_name,
            esp_bridge_id,
            pipelined_reads_enabled=lambda: entry.options.get(
                CONF_PIPELINED_READS, DEFAULT_PIPELINED_READS
            ),
        )
    elif transport_type == TRANSPORT_MQTT_GATEWAY:
        from .mqtt_transport import MqttGatewayTransport

        transport = MqttGatewayTransport(hass, address)
    else:
        transport = BleakTransport(
            hass,
            address,
            bluetooth_adapter=lambda: entry.options.get(CONF_BLUETOOTH_ADAPTER),
            bond_address=entry.data.get(CONF_BOND_ADDRESS),
        )

    coordinator = PhilipsSonicareCoordinator(hass, entry, transport)
    coordinator.head_owners = await async_get_owners(hass)

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {"coordinator": coordinator}

    # Non-blocking first refresh — the toothbrush sleeps most of the time,
    # so blocking startup for a device that may not be reachable is not worth it.
    # Entities come up with the persisted last-known values (or "Unknown" on a
    # fresh install) until the device next wakes up.
    await coordinator.async_load_stored_data()
    coordinator.async_set_updated_data(coordinator.data or {})

    _async_drop_unserved_condor_entities(hass, entry)
    if not entry.options.get(
        CONF_SESSION_BRUSHHEADS, DEFAULT_SESSION_BRUSHHEADS
    ):
        # Left over from when the option was on.
        ent_reg = er.async_get(hass)
        if stale := ent_reg.async_get_entity_id(
            "select", DOMAIN, f"{address}_brushhead_person"
        ):
            ent_reg.async_remove(stale)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _async_link_sub_devices(hass, entry)

    # Link device to ESP bridge in device registry
    if transport_type == TRANSPORT_ESP_BRIDGE:
        _async_link_via_esp_device(hass, entry)

    _async_apply_picked_area(hass, entry)
    _async_apply_yaml_area(hass, entry)

    # Start polling/live monitoring after platforms are registered
    await coordinator.async_start()

    # Register debug services (only once)
    _char_schema = vol.Schema({
        vol.Required("characteristic_uuid"): vol.Any(str, [str]),
        vol.Optional("entry_id"): str,
    })

    async def _read_uuids(coord, raw_input) -> tuple[str, dict[str, dict]]:
        """Read one or more characteristics."""
        if isinstance(raw_input, list):
            uuids = [u.strip().lower() for u in raw_input]
        else:
            uuids = [u.strip().lower() for u in raw_input.split(",")]

        if not coord.transport.is_connected:
            return "not_connected", {u: {"value": None, "bytes": 0} for u in uuids}

        results = {}
        for char_uuid in uuids:
            try:
                raw = await coord.transport.read_char(char_uuid)
            except Exception as e:
                _LOGGER.error("Failed to read characteristic %s: %s", char_uuid, e)
                results[char_uuid] = {"value": None, "bytes": 0, "error": str(e)}
                continue
            if raw is None:
                entry_result: dict[str, Any] = {"value": None, "bytes": 0}
                error = getattr(coord.transport, "pop_read_error", lambda u: None)(char_uuid)
                if error:
                    entry_result["error"] = error
                results[char_uuid] = entry_result
            else:
                results[char_uuid] = {"value": raw.hex(), "bytes": len(raw), "_raw": raw}
        has_errors = any("error" in r for r in results.values())
        has_data = any(r.get("value") is not None for r in results.values())
        if has_errors:
            status = "partial" if has_data else "error"
        else:
            status = "ok"
        return status, results

    if not hass.services.has_service(DOMAIN, SERVICE_READ_CHARACTERISTIC):
        async def handle_read_characteristic(call: ServiceCall) -> ServiceResponse:
            """Read GATT characteristics and return parsed values."""
            coord = _get_coordinator(hass, call.data.get("entry_id"))
            if not coord:
                return {"status": "no_device", "results": {}, "parsed": {}}

            status, results = await _read_uuids(coord, call.data["characteristic_uuid"])

            # Parse requested characteristics in isolation
            to_parse = {uuid: r["_raw"] for uuid, r in results.items() if "_raw" in r}
            parsed = {}
            if to_parse:
                saved_data = coord.data
                try:
                    coord.data = {}
                    parsed_data = coord._process_results(to_parse)
                finally:
                    coord.data = saved_data
                for key, val in parsed_data.items():
                    if key == "last_seen":
                        continue
                    parsed[key] = val

            clean = {uuid: {k: v for k, v in r.items() if k != "_raw"} for uuid, r in results.items()}
            return {"status": status, "results": clean, "parsed": parsed}

        hass.services.async_register(
            DOMAIN, SERVICE_READ_CHARACTERISTIC, handle_read_characteristic,
            schema=_char_schema, supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_WRITE_CHARACTERISTIC):
        async def handle_write_characteristic(call: ServiceCall) -> ServiceResponse:
            """Write a hex value to a BLE GATT characteristic."""
            coord = _get_coordinator(hass, call.data.get("entry_id"))
            if not coord:
                return {"status": "no_device"}

            raw_uuid = call.data["characteristic_uuid"]
            char_uuid = raw_uuid.strip().lower() if isinstance(raw_uuid, str) else raw_uuid
            hex_value = call.data["value"].replace(" ", "")

            if not coord.transport.is_connected:
                return {"status": "not_connected", "characteristic": char_uuid}

            try:
                payload = bytes.fromhex(hex_value)
            except ValueError:
                return {"status": "error", "error": f"Invalid hex value: {hex_value}"}

            try:
                await coord.transport.write_char(char_uuid, payload)
            except Exception as e:
                _LOGGER.error("Failed to write characteristic %s: %s", char_uuid, e)
                return {"status": "error", "characteristic": char_uuid, "error": str(e)}

            return {
                "status": "ok",
                "characteristic": char_uuid,
                "written": hex_value,
                "bytes": len(payload),
            }

        hass.services.async_register(
            DOMAIN, SERVICE_WRITE_CHARACTERISTIC, handle_write_characteristic,
            schema=vol.Schema({
                vol.Required("characteristic_uuid"): str,
                vol.Required("value"): str,
                vol.Optional("entry_id"): str,
            }),
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_SET_DATE_SKEW):
        async def handle_set_date_skew(call: ServiceCall) -> ServiceResponse:
            """Move the starts of sessions stamped on a clock set wrong."""
            coord = _get_coordinator(hass, call.data.get("entry_id"))
            if not coord:
                return {"status": "no_device"}
            first, last = call.data["first_session"], call.data["last_session"]
            if last < first:
                return {"status": "bad_range"}
            return coord.add_date_skew(call.data["offset"], first, last)

        hass.services.async_register(
            DOMAIN, SERVICE_SET_DATE_SKEW, handle_set_date_skew,
            schema=vol.Schema({
                vol.Optional("entry_id"): str,
                vol.Required("offset"): vol.All(
                    vol.Coerce(int), vol.Range(min=-MAX_DATE_SKEW_S, max=MAX_DATE_SKEW_S)
                ),
                vol.Required("first_session"): vol.All(vol.Coerce(int), vol.Range(min=1)),
                vol.Required("last_session"): vol.All(vol.Coerce(int), vol.Range(min=1)),
            }),
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_ESTIMATE_RUN):
        async def handle_estimate_run(call: ServiceCall) -> ServiceResponse:
            """Date a run of held sessions from an estimated start.

            For a count that restarted from zero and was never read: no
            reading places it, but where it lay can be worked out from
            elsewhere. Its sessions are marked as estimated.
            """
            coord = _get_coordinator(hass, call.data.get("entry_id"))
            if not coord:
                return {"status": "no_device"}
            first, last = call.data["first_session"], call.data["last_session"]
            if last < first:
                return {"status": "bad_range"}
            # Without a zone, the time is Home Assistant's own.
            started_at = dt_util.as_utc(call.data["started_at"]).timestamp()
            return coord.estimate_run(first, last, started_at)

        hass.services.async_register(
            DOMAIN, SERVICE_ESTIMATE_RUN, handle_estimate_run,
            schema=vol.Schema({
                vol.Optional("entry_id"): str,
                vol.Required("first_session"): vol.All(vol.Coerce(int), vol.Range(min=1)),
                vol.Required("last_session"): vol.All(vol.Coerce(int), vol.Range(min=1)),
                vol.Required("started_at"): cv.datetime,
            }),
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_SET_CLOCK_BASIS):
        async def handle_set_clock_basis(call: ServiceCall) -> ServiceResponse:
            """Date held sessions by a reading of the handle's count.

            For a handle whose clock was set to the date by something else
            before this integration read its count: the sessions stamped on
            that count are held without a start until the reading is known.
            """
            coord = _get_coordinator(hass, call.data.get("entry_id"))
            if not coord:
                return {"status": "no_device"}
            if not coord.keeps_history:
                return {"status": "no_history"}
            # Without a zone, the time is Home Assistant's own.
            read_at = dt_util.as_utc(call.data["read_at"])
            placed = coord.add_clock_basis(
                call.data["clock"], int(read_at.timestamp()),
                call.data["up_to_session"],
            )
            return {"status": "ok", "address": coord.address, "placed": placed}

        hass.services.async_register(
            DOMAIN, SERVICE_SET_CLOCK_BASIS, handle_set_clock_basis,
            schema=vol.Schema({
                vol.Optional("entry_id"): str,
                vol.Required("clock"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=HANDLE_CLOCK_DATE_MIN - 1)
                ),
                vol.Required("read_at"): cv.datetime,
                vol.Required("up_to_session"): vol.All(vol.Coerce(int), vol.Range(min=1)),
            }),
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_GET_SESSIONS):
        async def handle_get_sessions(call: ServiceCall) -> ServiceResponse:
            """Return the brushing sessions held in the session history.

            Every one with a start, oldest first - the sensor lists only the
            newest. For a chart or a card over more than a few days.
            """
            coord, refused = _history_coordinator(hass, call)
            if refused:
                return refused
            start = call.data.get("start")
            end = call.data.get("end")
            sessions = coord.history.between(
                dt_util.as_utc(start) if start else None,
                dt_util.as_utc(end) if end else None,
            )
            owners = coord.head_owners
            for session in sessions:
                # Only where the head was asked for: without the key it was
                # not, with None the brush read none.
                if "brushhead_serial" in session:
                    session["person"] = owners.person(session["brushhead_serial"])
                    if session["person"]:
                        session["person_source"] = "brushhead"
                # Given to somebody by hand: that goes before the head. A
                # person deleted since no longer counts.
                if given := person_entity(
                        hass, coord.history.assigned(session.get("session_uid"))):
                    session["person"] = given
                    session["person_source"] = "manual"
            return {
                "status": "ok",
                "address": coord.address,
                "entry_id": coord.entry.entry_id,
                "sessions": sessions,
                # Whether the head of each session is fetched, and every
                # head seen so far, whatever range was asked for.
                "fetches_brushheads": coord.fetches_heads,
                "brushheads": owners.describe(coord.history.between()),
            }

        hass.services.async_register(
            DOMAIN, SERVICE_GET_SESSIONS, handle_get_sessions,
            schema=vol.Schema({
                vol.Exclusive("entry_id", "brush"): str,
                vol.Exclusive("entity_id", "brush"): cv.entity_id,
                vol.Optional("start"): cv.datetime,
                vol.Optional("end"): cv.datetime,
            }),
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_ASSIGN_BRUSHHEAD):
        async def handle_assign_brushhead(call: ServiceCall) -> ServiceResponse:
            """Say whose a brush head is, or whose it is not.

            For every Sonicare entry at once. With neither person given,
            what was said about the head is forgotten.
            """
            serial = call.data["serial"]
            owners = await async_get_owners(hass)

            def _id(entity_id: str) -> str:
                pid = person_id(hass, entity_id)
                if pid is None:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN, translation_key="no_person",
                        translation_placeholders={"person": entity_id})
                return pid

            if person := call.data.get("person"):
                await owners.async_assign(serial, _id(person))
            elif not_person := call.data.get("not_person"):
                await owners.async_exclude(serial, _id(not_person))
            else:
                await owners.async_clear(serial)
            for loaded in hass.data[DOMAIN].values():
                loaded["coordinator"].async_update_listeners()
            return {
                "status": "ok",
                "serial": serial,
                "person": owners.person(serial),
                "not_persons": owners.excluded(serial),
            }

        def _serial(value: Any) -> str:
            try:
                return normalize_serial(value)
            except ValueError as err:
                raise vol.Invalid(str(err)) from err

        hass.services.async_register(
            DOMAIN, SERVICE_ASSIGN_BRUSHHEAD, handle_assign_brushhead,
            schema=vol.Schema({
                vol.Required("serial"): _serial,
                vol.Exclusive("person", "whose"): cv.entity_domain(PERSON_DOMAIN),
                vol.Exclusive("not_person", "whose"): cv.entity_domain(PERSON_DOMAIN),
            }),
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_ASSIGN_SESSION):
        async def handle_assign_session(call: ServiceCall) -> ServiceResponse:
            """Say whose a single session was, whatever else would name.

            Without a person that is taken back. Everything refused raises:
            a card has to know that nothing was saved.
            """
            coord, refused = _history_coordinator(hass, call)
            if refused:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="no_session_history")
            await _check_control(hass, call, coord)
            pid = None
            if person := call.data.get("person"):
                pid = person_id(hass, person)
                if pid is None:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN, translation_key="no_person",
                        translation_placeholders={"person": person})
            uid = call.data["session_uid"]
            try:
                changed = coord.history.assign(uid, pid)
            except LookupError as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="no_session",
                    translation_placeholders={"session_uid": uid}) from err
            if changed:
                coord.async_update_listeners()
            return {"status": "ok", "session_uid": uid, "person": person or None}

        hass.services.async_register(
            DOMAIN, SERVICE_ASSIGN_SESSION, handle_assign_session,
            schema=vol.Schema({
                vol.Exclusive("entry_id", "brush"): str,
                vol.Exclusive("entity_id", "brush"): cv.entity_id,
                vol.Required("session_uid"): vol.All(str, vol.Match(r"[a-f0-9]{32}\Z")),
                vol.Optional("person"): vol.Any(
                    None, "", cv.entity_domain(PERSON_DOMAIN)),
            }),
            supports_response=SupportsResponse.OPTIONAL,
        )
        _watch_people(hass)

    if not hass.services.has_service(DOMAIN, SERVICE_RETRY_SESSIONS):
        async def handle_retry_sessions(call: ServiceCall) -> ServiceResponse:
            """Ask again for the stored sessions that were skipped.

            A session that went unanswered on several connects in a row is
            given up on, so the ones below it can still be fetched. This
            takes that back - and the ones the brush said it does not keep -
            and starts fetching them now if the brush is connected,
            otherwise on its next connect.
            """
            coord, refused = _history_coordinator(hass, call)
            if refused:
                return refused
            ids = coord.history.forget_skipped()
            # Counted on this link already would not count again; the
            # brush gets the full number of connects once more.
            coord._unanswered_on_link.difference_update(ids)
            connected = coord.transport.is_connected
            task = getattr(coord, "_backfill_task", None)
            if task is not None and not task.done():
                # A run under way has its list already: these wait for the
                # next one.
                connected = False
            _LOGGER.info(
                "%s: asking again for %d skipped stored session(s)%s",
                coord.address, len(ids),
                "" if connected else " on the next connect",
            )
            if ids and connected:
                coord._start_backfill()
            return {
                "status": "ok",
                "address": coord.address,
                "entry_id": coord.entry.entry_id,
                "sessions": ids,
                "fetching_now": bool(ids and connected),
            }

        hass.services.async_register(
            DOMAIN, SERVICE_RETRY_SESSIONS, handle_retry_sessions,
            schema=vol.Schema({
                vol.Exclusive("entry_id", "brush"): str,
                vol.Exclusive("entity_id", "brush"): cv.entity_id,
            }),
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_FORCE_WAKE):
        async def handle_force_wake(call: ServiceCall) -> ServiceResponse:
            """Manually trigger the coordinator wake path.

            Stand-in for the BlueZ D-Bus RSSI listener on transports that
            can't fire it (stock bluetooth_proxy without a parallel hci0).
            Used to exercise the reconnect / live-monitoring path during
            debugging when the device's static advertisements get
            deduplicated and the natural wake-via-ADV doesn't fire.
            """
            coord = _get_coordinator(hass, call.data.get("entry_id"))
            if not coord:
                return {"status": "no_device"}
            already_connected = coord.transport.is_connected
            _LOGGER.info(
                "%s: manual wake via force_wake service "
                "(connected=%s)",
                coord.address,
                already_connected,
            )
            coord._handle_wake()
            return {
                "status": "ok",
                "address": coord.address,
                "was_connected": already_connected,
            }

        hass.services.async_register(
            DOMAIN, SERVICE_FORCE_WAKE, handle_force_wake,
            schema=vol.Schema({
                vol.Optional("entry_id"): str,
            }),
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_CAPTURE_GATT):
        async def handle_capture_gatt(call: ServiceCall) -> ServiceResponse:
            """Capture the GATT table plus all readable values as a fixture."""
            entry_id = call.data.get("entry_id")
            entries = hass.data.get(DOMAIN, {})
            if entry_id:
                if entry_id not in entries:
                    return {"status": "no_device", "reason": "unknown_entry_id"}
                coord = entries[entry_id]["coordinator"]
            else:
                # Without an entry_id: the first entry, a connected one first
                candidates = [
                    e["coordinator"] for e in entries.values()
                    if hasattr(e["coordinator"].transport, "list_gatt_table")
                ]
                if not candidates:
                    return {"status": "no_device"}
                coord = next(
                    (c for c in candidates if c.transport.is_connected), candidates[0]
                )
            transport = coord.transport
            chosen = {"entry_id": coord.entry.entry_id, "title": coord.entry.title}
            if not hasattr(transport, "list_gatt_table"):
                return {"status": "not_supported", **chosen}
            if not transport.is_connected:
                return {"status": "not_connected", **chosen}
            if transport.prefer_listed_services:
                # Another capture of this brush is still reading
                return {"status": "busy", **chosen}
            transport.prefer_listed_services = True
            try:
                services = await transport.list_gatt_table()
                if not services:
                    return {
                        "status": "error",
                        "reason": transport.last_list_error or "bridge_too_old_or_no_answer",
                        **chosen,
                    }
                readable = capture.readable_chars(services)
                values = await capture.async_read_values(transport, readable)
            finally:
                transport.prefer_listed_services = False
            condor: dict[str, Any] | None = None
            condor_error: str | None = None
            protocol = getattr(coord, "_protocol", None)
            if getattr(coord, "_use_condor", False) and protocol is not None:
                # The Condor ports go over the same link the coordinator uses
                async with coord._link_lock:
                    try:
                        if protocol._connected:
                            condor = await capture.async_read_condor(protocol._link)
                        else:
                            condor_error = "no Condor session open"
                    except TransportError as err:
                        condor_error = str(err)
            incomplete = [s["uuid"] for s in services if s.get("chars_error")]
            missing = sum(1 for u in readable if values.get(u) is None)
            if readable and missing == len(readable):
                # Nothing read at all (brush gone mid-capture): no file
                return {
                    "status": "not_connected" if not transport.is_connected else "no_data",
                    **chosen,
                }
            addresses = [
                coord.address,
                coord.entry.data.get(CONF_BOND_ADDRESS),
                coord.entry.data.get(CONF_PENDING_IDENTITY),
                getattr(transport, "_detected_mac", None),
                getattr(transport, "_bond_address", None),
            ]
            snapshot = capture.build_snapshot(
                services,
                values,
                source=coord.adapter_type,
                addresses=addresses,
            )
            if condor is not None:
                snapshot["condor"] = capture.scrub_condor(condor, values, addresses)
            model = snapshot["device_info"].get("Model Number") or coord.entry.data.get("model")
            filename = "philips_sonicare_capture_{}.json".format(
                "".join(c for c in (model or "") if c.isalnum()) or "unknown"
            )
            path = hass.config.path(filename)

            def _write() -> None:
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(snapshot, fh, indent=2, ensure_ascii=False)
                    fh.write("\n")

            response: dict[str, Any] = {
                **chosen,
                "status": "ok" if not missing and not incomplete else "partial",
                "unreadable": missing,
                # services whose characteristics the bridge could not list
                "incomplete_services": incomplete,
                # why the Condor ports are missing, if they are
                "condor_error": condor_error,
                "file": path,
                "capture": snapshot,
            }
            try:
                await hass.async_add_executor_job(_write)
            except OSError as err:
                _LOGGER.warning("Could not write GATT capture to %s: %s", path, err)
                response["file"] = None
                response["write_error"] = str(err)
            else:
                _LOGGER.info("GATT capture written to %s", path)
            return response

        hass.services.async_register(
            DOMAIN, SERVICE_CAPTURE_GATT, handle_capture_gatt,
            schema=vol.Schema({vol.Optional("entry_id"): str}),
            supports_response=SupportsResponse.ONLY,
        )

    _LOGGER.info("Philips Sonicare integration loaded - device: %s", address)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a Philips Sonicare config entry."""
    _LOGGER.info("Unloading Philips Sonicare integration started")

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False

    coordinator = hass.data[DOMAIN].pop(entry.entry_id)["coordinator"]
    await coordinator.async_shutdown()

    # Remove services if no more entries
    if not hass.data[DOMAIN]:
        for svc in (
            SERVICE_READ_CHARACTERISTIC,
            SERVICE_WRITE_CHARACTERISTIC,
            SERVICE_FORCE_WAKE,
            SERVICE_CAPTURE_GATT,
            SERVICE_SET_CLOCK_BASIS,
            SERVICE_ESTIMATE_RUN,
            SERVICE_GET_SESSIONS,
            SERVICE_RETRY_SESSIONS,
            SERVICE_SET_DATE_SKEW,
            SERVICE_ASSIGN_BRUSHHEAD,
            SERVICE_ASSIGN_SESSION,
        ):
            if hass.services.has_service(DOMAIN, svc):
                hass.services.async_remove(DOMAIN, svc)
        if stop := hass.data.pop(_PEOPLE_WATCH, None):
            stop()

    _LOGGER.info("Unloading Philips Sonicare integration finished")
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Release the device-side bond when the entry is permanently removed.

    Distinct from ``async_unload_entry`` (which fires on every reload /
    restart). Only ``async_remove_entry`` reflects the user's intent to
    delete the entry for good — the right hook for un-bonding the brush
    so the next setup attempt sees a clean slate.

    Two transport-specific paths:

    - **ESP bridge**: call the bridge's ``ble_unpair`` ESPHome service.
      That wipes the BLE bond and the NVS-persisted identity on the
      ESP, returning the bridge to ``pair_capable=true``.
    - **Direct BLE**: drop the host-side BlueZ bond via the same
      ``async_pair_and_trust``-companion D-Bus call we already use for
      stale-bond cleanup during pairing. Symmetric to the auto-pair path.

    Both branches are best-effort. If the ESP is offline or D-Bus is
    unreachable we log and return quietly — HA will delete the entry
    regardless of what this returns.

    Afterwards the brush is offered for Bluetooth discovery again.
    """
    await async_remove_stored_data(hass, entry.entry_id)
    if not any(e.entry_id != entry.entry_id
               for e in hass.config_entries.async_entries(DOMAIN)):
        await async_remove_owners(hass)

    # The rotating-address issue belongs to this entry's bond; with the entry
    # gone, nothing would ever re-check and clear it.
    if address := entry.data.get(CONF_ADDRESS):
        from homeassistant.helpers import issue_registry as ir

        ir.async_delete_issue(
            hass, DOMAIN, f"esp_bridge_rotating_address_{address.lower()}"
        )
        # Same for the proxy-encryption issue (#52): its coordinator is gone.
        ir.async_delete_issue(
            hass, DOMAIN, f"stock_proxy_encryption_{address.lower()}"
        )
        ir.async_delete_issue(
            hass, DOMAIN, f"esp_bridge_pairing_{address.lower()}"
        )

    try:
        await _async_release_bond(hass, entry)
    finally:
        # HA only re-offers a removed entry's device when the entry carries a
        # Bluetooth discovery key, which a brush added by hand and removed in
        # the same run never gets. Runs here rather than in
        # async_unload_entry: the entry is already gone, so the next
        # advertisement opens a fresh discovery instead of aborting as
        # already configured — and a reload no longer triggers it.
        if address := entry.data.get(CONF_ADDRESS) or entry.unique_id:
            async_rediscover_address(hass, address)


async def _async_release_bond(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the transport's BLE bond for a removed entry (best effort)."""
    transport = entry.data.get(CONF_TRANSPORT_TYPE)

    if transport == TRANSPORT_MQTT_GATEWAY:
        # The bond lives on the gateway, not on this host.
        return

    if transport == TRANSPORT_ESP_BRIDGE:
        esp_device_name = entry.data.get(CONF_ESP_DEVICE_NAME)
        if not esp_device_name:
            return
        esp_device_name = esphome_service_id(esp_device_name)
        bridge_id = entry.data.get(CONF_ESP_BRIDGE_ID, "")

        # Best-effort: clear the bridge-side bond, waiting for the
        # `unpaired` confirmation. Entry removal must not fail regardless
        # of the outcome (HA deletes the entry either way); an offline
        # bridge leaves its bond in place until the slot is reused.
        outcome = await async_unpair_bridge_slot(
            hass, esp_device_name, bridge_id
        )
        if outcome == UNPAIR_OK:
            _LOGGER.info(
                "Removed bond on ESP bridge %s for %s",
                esp_device_name,
                entry.unique_id or entry.data.get(CONF_ADDRESS, "<unknown>"),
            )
        elif outcome == UNPAIR_UNAVAILABLE:
            _LOGGER.info(
                "ESP bridge %s offline at remove time — skipping ble_unpair "
                "(bond on bridge stays)",
                esp_device_name,
            )
        return

    # Direct BLE — release host-side BlueZ bond.
    address = entry.data.get(CONF_ADDRESS)
    if not address:
        return
    from .dbus_pairing import async_remove_device, is_dbus_available
    if not is_dbus_available():
        _LOGGER.debug(
            "D-Bus unavailable — skipping host-side unpair for %s", address
        )
        return
    try:
        # No adapter given: drop the bond on every local adapter — after
        # a change of the Bluetooth adapter option there can be several.
        await async_remove_device(address)
    except Exception as err:  # noqa: BLE001 — removal must not fail
        _LOGGER.warning(
            "Host-side unpair failed during entry removal for %s: %s",
            address,
            err,
        )
