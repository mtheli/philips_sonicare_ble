"""BLE transport abstraction for Philips Sonicare.

Two implementations:
- BleakTransport: Direct BLE via bleak
- EspBridgeTransport: Via ESP32 ESPHome bridge (service calls + events)
"""
from __future__ import annotations

import abc
import asyncio
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection as bleak_establish
from habluetooth.usage import HaBleakClientWithServiceCache

from homeassistant.components.bluetooth import (
    HaScanner,
    async_last_service_info,
    async_scanner_by_source,
    async_scanner_devices_by_address,
)

try:
    from homeassistant.components.bluetooth import async_current_scanners
except ImportError:  # pragma: no cover — older cores + the pinned CI
    async_current_scanners = None
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval

from packaging.version import Version

from .const import (
    BRIDGE_FIELD_IDENTITY_ADDRESS,
    BRIDGE_FIELD_PEER_IDENTITY,
    BRIDGE_PIPELINED_READS_VERSION,
    CHAR_SERVICE_MAP,
    BLUETOOTH_ADAPTER_AUTO,
)
from .exceptions import ProxyEncryptionError, TransportError

_LOGGER = logging.getLogger(__name__)
_RAW_LOGGER = logging.getLogger(__name__ + ".raw")
_RAW_LOGGER.setLevel(logging.WARNING)  # silent unless explicitly enabled
TRACE = 5

ESP_EVENT_NAME = "esphome.philips_sonicare_ble_data"


def _scanner_name_by_source(hass: HomeAssistant, source: str) -> str | None:
    """Look up a scanner by source MAC — works for ESPHome proxies."""
    try:
        scanner = async_scanner_by_source(hass, source)
        if scanner is not None:
            return getattr(scanner, "name", None)
    except Exception:  # noqa: BLE001
        return None
    return None


def _host_scanner_name_by_adapter(
    hass: HomeAssistant, address: str, adapter_id: str
) -> str | None:
    """Find the HA Host scanner bound to a BlueZ adapter (e.g. "hci0").

    The HA scanner registry keys Host scanners by their BT-MAC, not by the
    adapter name, so we look the scanner up indirectly via the devices it can
    see and match on the `adapter` attribute.
    """
    try:
        for sd in async_scanner_devices_by_address(hass, address, connectable=True):
            if getattr(sd.scanner, "adapter", None) == adapter_id:
                return getattr(sd.scanner, "name", None)
    except Exception:  # noqa: BLE001
        return None
    return None


def describe_connection_path(
    hass: HomeAssistant, client: BleakClient, device
) -> str:
    """Return the adapter label used for a BleakClient connection.

    Matches the name shown in Settings -> Devices -> Bluetooth. Uses private
    Bleak attributes to identify the backend; any upstream rename falls back
    to a best-effort label instead of breaking the connect flow.
    """
    try:
        # Primary: habluetooth's HaBleakClientWrapper sets _connected_scanner
        # on the client after a successful connect. This is the scanner that
        # actually carried the connection — more reliable than backend
        # introspection, and works for both host (BlueZ) and remote (ESPHome)
        # scanners without branching on backend type.
        connected_scanner = getattr(client, "_connected_scanner", None)
        if connected_scanner is not None:
            name = getattr(connected_scanner, "name", None)
            if name:
                return name
            source = getattr(connected_scanner, "source", None)
            if source:
                return source

        backend = getattr(client, "_backend", None)
        if backend is None:
            return "unknown"
        mod = type(backend).__module__ or ""
        address = getattr(device, "address", None) or "?"

        if "bluezdbus" in mod:
            adapter_id = "?"
            # Primary: live _device_info from the BlueZ backend
            try:
                info = getattr(backend, "_device_info", None)
                if info and "Adapter" in info:
                    adapter_id = info["Adapter"].rsplit("/", 1)[-1]
            except Exception:  # noqa: BLE001
                pass
            # Fallback 1: BLEDevice.details["path"] -> /org/bluez/hciN/dev_...
            if adapter_id == "?":
                try:
                    details = getattr(device, "details", None)
                    path = details.get("path") if isinstance(details, dict) else None
                    if isinstance(path, str) and path.startswith("/org/bluez/"):
                        adapter_id = path.split("/")[3]
                except Exception:  # noqa: BLE001
                    pass
            # Fallback 2: _adapter attr set in BleakClient constructor
            if adapter_id == "?":
                try:
                    adapter_attr = getattr(backend, "_adapter", None)
                    if isinstance(adapter_attr, str) and adapter_attr:
                        adapter_id = adapter_attr
                except Exception:  # noqa: BLE001
                    pass
            name = _host_scanner_name_by_adapter(hass, address, adapter_id)
            return name or adapter_id

        if "esphome" in mod:
            source = "?"
            try:
                details = getattr(device, "details", None)
                if isinstance(details, dict):
                    source = details.get("source") or "?"
            except Exception:  # noqa: BLE001
                pass
            name = _scanner_name_by_source(hass, source) if source != "?" else None
            return name or source

        return type(backend).__name__
    except Exception as err:  # noqa: BLE001
        return f"unknown ({err})"


def describe_available_paths(
    hass: HomeAssistant, address: str
) -> list[dict[str, object]]:
    """Connectable scanners currently seeing *address*, strongest first.

    Predicts habluetooth's backend choice before a connect exists:
    connects are ranked by an RSSI-based score, so the strongest entry
    here is the likely carrier. Each entry:
    ``{"name": str, "rssi": int | None, "is_local": bool}`` where
    ``is_local`` means the local BlueZ stack (``HaScanner``) as opposed
    to a remote scanner such as an ESPHome bluetooth_proxy.
    """
    paths: list[dict[str, object]] = []
    try:
        for sd in async_scanner_devices_by_address(hass, address, connectable=True):
            rssi = getattr(sd.advertisement, "rssi", None)
            # A BlueZ RSSI-invalidation event leaves a stale -127 entry in
            # the history without a packet on the air — that scanner does
            # NOT currently see the device, so listing it would present a
            # dead path as the likely carrier (same sentinel the sleep
            # gate keys on).
            if rssi is not None and rssi <= -127:
                continue
            scanner = sd.scanner
            name = (
                getattr(scanner, "name", None)
                or getattr(scanner, "source", None)
                or "?"
            )
            paths.append({
                "name": name,
                "source": getattr(scanner, "source", None),
                "rssi": rssi,
                "is_local": isinstance(scanner, HaScanner),
            })
    except Exception:  # noqa: BLE001 — preview only, never break the flow
        return []
    paths.sort(
        key=lambda p: p["rssi"] if isinstance(p["rssi"], int) else -999,
        reverse=True,
    )
    return paths


def register_advertisements(
    address: str, source: str | None, cb: Callable[[Any], None]
) -> Callable[[], None]:
    """Call ``cb`` for every packet of ``address`` received via ``source``.

    ``source`` None: via any scanner.

    Returns the cancel callable. Uses habluetooth's per-address callback,
    which fires for every packet and every scanner — local adapters
    included, which keep no per-device timestamps of their own, and
    packets the manager discards in favour of a stronger scanner. Raises
    LookupError when this core has no such callback.
    """
    try:
        from habluetooth import get_manager

        register = get_manager().async_register_advertisement_callback
    except Exception as err:  # noqa: BLE001 — older habluetooth
        raise LookupError(str(err) or type(err).__name__) from err
    wanted = source.upper() if source else None

    def _on_advertisement(service_info) -> None:
        if wanted is None or str(getattr(service_info, "source", "")).upper() == wanted:
            cb(service_info)

    return register(_on_advertisement, address.upper())


def watch_advertisements(
    address: str, source: str | None
) -> tuple[asyncio.Event, Callable[[], None]]:
    """Set an event on the next advertisement of ``address`` via ``source``.

    Returns (event, cancel). Raises LookupError like
    ``register_advertisements``; callers then go ahead without waiting.
    """
    event = asyncio.Event()
    return event, register_advertisements(
        address, source, lambda _service_info: event.set()
    )


def scanner_rssi(hass: HomeAssistant, address: str, source: str) -> int | None:
    """RSSI at which scanner ``source`` receives ``address`` now, if at all."""
    for path in describe_available_paths(hass, address):
        if str(path["source"] or "").upper() == source.upper():
            rssi = path["rssi"]
            return rssi if isinstance(rssi, int) else None
    return None


def describe_connectable_scanners(
    hass: HomeAssistant, address: str
) -> list[dict[str, object]]:
    """Every connectable scanner, for picking a fixed one.

    The brush sleeps most of the time, so a list of only the scanners
    hearing it right now would usually be empty. Scanners that do hear it
    come first, strongest first, with their RSSI; the rest follow by name
    with ``rssi`` None. Each entry: ``{"name", "source", "rssi",
    "is_local"}``.
    """
    heard = {
        p["source"]: p["rssi"]
        for p in describe_available_paths(hass, address)
        if p["source"]
    }
    if async_current_scanners is None:
        # Cores without the scanner list: offer what hears the brush now.
        return [
            p for p in describe_available_paths(hass, address) if p["source"]
        ]
    scanners: list[dict[str, object]] = []
    try:
        for scanner in async_current_scanners(hass):
            source = getattr(scanner, "source", None)
            if not source or not getattr(scanner, "connectable", False):
                continue
            scanners.append({
                "name": getattr(scanner, "name", None) or source,
                "source": source,
                "rssi": heard.get(source),
                "is_local": isinstance(scanner, HaScanner),
            })
    except Exception:  # noqa: BLE001 — options list only, never break the flow
        return []
    scanners.sort(
        key=lambda s: (
            s["rssi"] is None,
            -s["rssi"] if isinstance(s["rssi"], int) else 0,
            str(s["name"]).lower(),
        )
    )
    return scanners


def _scanner_device_label(item) -> str:
    """Return 'scanner (rssi dBm)' for a debug line, never raising."""
    scanner = getattr(item, "scanner", None)
    name = getattr(scanner, "name", None) or getattr(scanner, "source", "?")
    rssi = getattr(getattr(item, "advertisement", None), "rssi", None)
    return f"{name} ({rssi} dBm)"


def _is_invalid_rssi(item) -> bool:
    """True for the -127 sentinel BlueZ leaves after invalidating RSSI."""
    rssi = getattr(getattr(item, "advertisement", None), "rssi", None)
    return isinstance(rssi, int) and rssi <= -127


class _FixedScannerHaBleakClient(HaBleakClientWithServiceCache):
    """HA BLE client that connects only through one fixed scanner.

    Subclasses set ``_fixed_source``. When that scanner does not receive
    the brush or has no free slot, the connect fails — the message names
    the adapters that do receive it, so the log says why.
    """

    _fixed_source: str = ""

    def _async_get_best_available_backend_and_device(self, manager):
        """Return the fixed scanner's backend or raise BleakError.

        These are private habluetooth hooks; if they change, the normal
        selector runs with a warning rather than the brush going dark.
        """
        try:
            address = self._HaBleakClientWrapper__address  # noqa: SLF001
            backend_for_device = getattr(
                self, "_async_get_backend_for_ble_device"
            )
            all_devices = manager.async_scanner_devices_by_address(address, True)
            fixed = next(
                (
                    item for item in all_devices
                    if getattr(item.scanner, "source", None) == self._fixed_source
                    # A -127 entry is a BlueZ RSSI-invalidation leftover,
                    # not a packet: the adapter does not receive the brush.
                    and not _is_invalid_rssi(item)
                ),
                None,
            )
            others = ", ".join(
                _scanner_device_label(item)
                for item in all_devices
                if item is not fixed and not _is_invalid_rssi(item)
            ) or "none"
            if fixed is not None:
                backend = backend_for_device(
                    manager, fixed.scanner, fixed.ble_device
                )
                if backend is not None:
                    _LOGGER.debug(
                        "%s: connecting through fixed adapter %s; "
                        "other paths: %s",
                        address, _scanner_device_label(fixed), others,
                    )
                    return backend
                raise BleakError(
                    f"Bluetooth adapter {_scanner_device_label(fixed)} has no "
                    f"free connection slot for {address}"
                )
            lookup = getattr(manager, "async_scanner_by_source", None)
            fixed_scanner = lookup(self._fixed_source) if lookup else None
            raise BleakError(
                f"Bluetooth adapter "
                f"{getattr(fixed_scanner, 'name', None) or self._fixed_source}"
                f" does not receive "
                f"{address}; received by: {others}"
            )
        except (AttributeError, TypeError):
            _LOGGER.warning(
                "habluetooth private backend-selection API changed; "
                "ignoring the fixed Bluetooth adapter",
                exc_info=True,
            )
        return super()._async_get_best_available_backend_and_device(manager)


_FIXED_CLIENT_CLASSES: dict[str, type] = {}


def fixed_scanner_client_class(source: str | None) -> type:
    """Client class for ``establish_connection`` bound to a fixed scanner.

    ``None``/"auto" (or a habluetooth without the hooks) returns the plain
    ``BleakClient``, i.e. exactly the behaviour without the option. One
    subclass per source is cached so repeated connects reuse it.
    """
    if not source or source == BLUETOOTH_ADAPTER_AUTO:
        return BleakClient
    required_hooks = (
        "_async_get_best_available_backend_and_device",
        "_async_get_backend_for_ble_device",
    )
    if not all(
        hasattr(HaBleakClientWithServiceCache, hook) for hook in required_hooks
    ):
        return BleakClient
    cls = _FIXED_CLIENT_CLASSES.get(source)
    if cls is None:
        cls = type(
            "FixedScannerHaBleakClient",
            (_FixedScannerHaBleakClient,),
            {"_fixed_source": source},
        )
        _FIXED_CLIENT_CLASSES[source] = cls
    return cls


def local_adapter_source(client: BleakClient) -> str | None:
    """MAC of the local adapter that carries ``client``, or None.

    None for a proxy-carried connection or when habluetooth does not say
    which scanner connected. The adapter MAC is what BlueZ keys a bond
    on (via the adapter object) and what the Bluetooth adapter option
    stores.
    """
    if not is_local_bluez_connection(client):
        return None
    scanner = getattr(client, "_connected_scanner", None)
    source = getattr(scanner, "source", None)
    return str(source) if source else None


# ATT 0x05 Insufficient Authentication and 0x0F Insufficient Encryption, as
# bleak_esphome and BlueZ word them.
_AUTH_REFUSAL = re.compile(
    r"\berror=(?:5|15)\b|\b0x0?[5f]\b|insufficient (?:auth|enc)", re.IGNORECASE
)
_ENCRYPTION_REFUSAL = re.compile(
    r"\berror=15\b|\b0x0?f\b|insufficient enc", re.IGNORECASE
)


def is_auth_refusal(err: Exception | str) -> bool:
    """True when a GATT request was refused for want of a secure link."""
    return _AUTH_REFUSAL.search(str(err)) is not None


def is_encryption_refusal(err: Exception | str) -> bool:
    """True for ATT 0x0F alone, which starts no pairing on a stock proxy."""
    return _ENCRYPTION_REFUSAL.search(str(err)) is not None


def is_local_bluez_connection(client: BleakClient) -> bool:
    """Whether a BleakClient connection is carried by the local BlueZ stack.

    Bond state is per-controller: a bond in BlueZ says nothing about an
    ESPHome proxy's NVS and vice versa. habluetooth routes connects by
    RSSI, so even a "Direct BLE" probe may ride a remote scanner — any
    conclusion drawn from an auth error about the *BlueZ* bond is only
    valid when the connection actually went through BlueZ.
    """
    try:
        backend = getattr(client, "_backend", None)
        if backend is None:
            return False
        return "bluezdbus" in (type(backend).__module__ or "")
    except Exception:  # noqa: BLE001
        return False
ESP_STATUS_EVENT_NAME = "esphome.philips_sonicare_ble_status"
ESP_SERVICES_EVENT_NAME = "esphome.philips_sonicare_ble_services"
ESP_READ_TIMEOUT = 5.0
# Base budget for a pipelined poll batch: covers one bridge-side ATT
# watchdog stall (10 s) with margin; per-read time is added on top.
BATCH_READ_TIMEOUT_BASE = 15.0
ESP_HEARTBEAT_TIMEOUT = 45.0

# Return values of async_unpair_bridge_slot.
UNPAIR_OK = "unpaired"
UNPAIR_UNCONFIRMED = "unconfirmed"
UNPAIR_UNAVAILABLE = "unavailable"
UNPAIR_FAILED = "failed"


# Slots whose bond state we changed ourselves, keyed by (esp, bridge_id)
# with the time of the change. A config flow can outlive the state its
# probe was taken from — a discovery banner sits unopened while the user
# pairs or removes a brush elsewhere — and the flow objects holding those
# probes are not reachable from here. This is the hand-off point instead:
# whoever changes a slot records it, and the picker re-probes exactly the
# slots that went stale rather than everything.
DATA_CHANGED_SLOTS = "philips_sonicare_ble_changed_slots"


@callback
def note_slot_changed(
    hass: HomeAssistant, esp_device_name: str, bridge_id: str
) -> None:
    """Record that this slot's bond state just changed."""
    changed = hass.data.setdefault(DATA_CHANGED_SLOTS, {})
    changed[(esp_device_name.lower(), bridge_id.lower())] = time.monotonic()


@callback
def slot_changed_at(
    hass: HomeAssistant, esp_device_name: str, bridge_id: str
) -> float:
    """When this slot last changed, or 0.0 if we never touched it."""
    changed = hass.data.get(DATA_CHANGED_SLOTS) or {}
    return changed.get((esp_device_name.lower(), bridge_id.lower()), 0.0)


def _valid_address(raw: str | None) -> str:
    address = (raw or "").upper()
    return "" if address == "00:00:00:00:00:00" else address


def bridge_bond_address(data: Mapping[str, Any]) -> str:
    """The address a bridge slot's bond is filed under, or ""."""
    return _valid_address(data.get(BRIDGE_FIELD_IDENTITY_ADDRESS)) or (
        _valid_address(data.get("mac"))
    )


def bridge_identity(data: Mapping[str, Any]) -> str:
    """The identity of a bridge slot's brush, or "".

    peer_identity on bridges from firmware 1.15.0; older bridges only know
    the bond address, which is the identity for a brush with a fixed
    address and all they can offer for one with a rotating address.
    """
    return _valid_address(data.get(BRIDGE_FIELD_PEER_IDENTITY)) or (
        bridge_bond_address(data)
    )


async def async_unpair_bridge_slot(
    hass: HomeAssistant,
    esp_device_name: str,
    bridge_id: str,
    timeout: float = 4.0,
) -> str:
    """Clear a bridge slot's bond and wait for the bridge to confirm.

    Fires the slot's ``ble_unpair`` ESPHome service, then waits for the
    bridge's ``unpaired`` status event (deferred ~2 s on v1.3.2+ so the
    BLE stack can settle). Shared by the config-flow reset step and entry
    removal so both treat a silent failure the same way.

    Returns one of ``UNPAIR_OK`` (bridge confirmed), ``UNPAIR_UNCONFIRMED``
    (call succeeded but no event within ``timeout`` — the bridge may have
    wedged), ``UNPAIR_UNAVAILABLE`` (service missing, bridge offline), or
    ``UNPAIR_FAILED`` (the service call raised).
    """
    svc_name = f"{esp_device_name}_ble_unpair"
    if bridge_id:
        svc_name += f"_{bridge_id}"

    if not hass.services.has_service("esphome", svc_name):
        return UNPAIR_UNAVAILABLE

    unpair_done = asyncio.Event()

    @callback
    def _on_status(event: Event) -> None:
        data = event.data
        if data.get("status") != "unpaired":
            return
        # bridge_id compared case-insensitively (HA lowercases service names)
        if data.get("bridge_id", "").lower() != bridge_id.lower():
            return
        unpair_done.set()

    unsub = hass.bus.async_listen(ESP_STATUS_EVENT_NAME, _on_status)
    try:
        try:
            await hass.services.async_call(
                "esphome", svc_name, {}, blocking=True
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("ble_unpair on %s failed: %s", esp_device_name, err)
            return UNPAIR_FAILED

        try:
            await asyncio.wait_for(unpair_done.wait(), timeout=timeout)
            note_slot_changed(hass, esp_device_name, bridge_id)
            return UNPAIR_OK
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "ble_unpair on %s did not confirm within %.0fs",
                esp_device_name, timeout,
            )
            return UNPAIR_UNCONFIRMED
    finally:
        unsub()


class SonicareTransport(abc.ABC):
    """Abstract BLE transport for Philips Sonicare."""

    # Where a handle keeps a characteristic, when that differs from the
    # usual arrangement. Only the bridge transport needs it - it names the
    # service on every operation, while a direct connection looks the
    # characteristic up itself - but it belongs to the transport either way,
    # because it describes the device rather than the request.
    char_service_overrides: dict[str, str] = {}

    @abc.abstractmethod
    async def connect(self) -> None:
        """Establish persistent connection for live monitoring."""

    @abc.abstractmethod
    async def disconnect(self) -> None:
        """Disconnect and clean up."""

    @property
    @abc.abstractmethod
    def is_connected(self) -> bool:
        """Return True if the transport has an active connection."""

    @property
    def is_bridge_alive(self) -> bool:
        return self.is_connected

    @property
    def is_device_connected(self) -> bool:
        return self.is_connected

    @property
    def connection_path(self) -> str | None:
        """Label of the adapter/bridge currently carrying the connection."""
        return None

    @property
    def connection_rssi(self) -> int | None:
        """RSSI seen by the scanner currently carrying the connection.

        Distinct from ``async_last_service_info`` which returns the RSSI from
        whichever scanner has the freshest advertisement — that scanner may
        differ from the one serving the active link when multiple scanners
        see the device with different RSSI.
        """
        return None

    def has_characteristic(self, char_uuid: str) -> bool | None:
        """Whether the connected handle has it, None when that is not known."""
        return None

    @abc.abstractmethod
    async def read_char(self, char_uuid: str) -> bytes | None:
        """Read a single GATT characteristic."""

    @abc.abstractmethod
    async def read_chars(self, char_uuids: list[str]) -> dict[str, bytes | None]:
        """Read multiple GATT characteristics (polling pattern)."""

    @abc.abstractmethod
    async def write_char(self, char_uuid: str, data: bytes) -> None:
        """Write data to a GATT characteristic."""

    @abc.abstractmethod
    async def subscribe(self, char_uuid: str, cb: Callable[[str, bytes], None]) -> None:
        """Subscribe to notifications on a characteristic."""

    @abc.abstractmethod
    async def unsubscribe(self, char_uuid: str) -> None:
        """Unsubscribe from notifications on a characteristic."""

    @abc.abstractmethod
    async def unsubscribe_all(self) -> None:
        """Unsubscribe from all active notification subscriptions."""

    async def set_notify_throttle(self, ms: int) -> bool:
        """Set the notification throttle on the bridge (no-op for direct BLE).

        Returns whether the throttle is now in force - always, where there is
        none to set.
        """
        return True

    @property
    def auto_tx_ack(self) -> bool:
        """Whether the transport itself echoes Condor TX_ACK on e50b0003 notifies.

        Default False — direct-BLE keeps acking from the HA event loop, since
        BlueZ ↔ adapter latency is sub-millisecond and well within the brush's
        ~250 ms patience window. Overridden by EspBridgeTransport when the
        ESP bridge handles auto-ack itself (v1.6.0+).
        """
        return False

    @abc.abstractmethod
    def set_disconnect_callback(self, cb: Callable[[], None]) -> None:
        """Register a callback invoked when the connection drops."""


async def _cleanup_disconnected_client(client: BleakClient) -> None:
    """Close the private D-Bus connection bleak opened for this client.

    bleak only tears this down inside ``BleakClient.disconnect()`` — a
    remote disconnect (``disconnected_callback``) never calls it, so the
    connection is otherwise left open — and stays open, since dbus-fast
    registers its socket with the event loop (``loop.add_reader``), which
    keeps it alive until the process exits, not until Python garbage-collects it.
    Until it actually closes, BlueZ keeps every ``StartNotify``
    registration made on it alive, and re-arms them on the brush's next
    connect — each one then delivers its own copy of every notification
    (see GitHub issue #45).

    Also used at call sites where the client may still be connected: on a
    dead client, ``disconnect()`` is a fast no-op (skips BlueZ's
    ``Device1.Disconnect`` since the link is already down, then closes
    bleak's own bus). On a live one, it sends that D-Bus call and bleak
    bounds the wait for BlueZ's reply itself (its own internal 10s
    timeout) before closing the bus — an outer timeout here must not be
    shorter than that, or it cancels ``disconnect()`` before it reaches
    the bus-closing step, leaking the bus instead of closing it.
    """
    address = getattr(client, "address", "?")
    try:
        await client.disconnect()
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Bus cleanup for %s raised (ignored): %s", address, err)
    else:
        _LOGGER.debug("Bus cleanup for %s done", address)


# The query for the rest of the GATT table takes about 50 ms, up to 0.5 s on a
# busy host.
_TABLE_QUERY_TIMEOUT = 5.0


async def async_complete_gatt_table(client: BleakClient, address: str) -> None:
    """Pick up what BlueZ announces after it called the services resolved.

    With other D-Bus calls waiting, BlueZ sends ServicesResolved ahead of the
    GATT objects (bluez/bluez#3100). Bleak takes its table at that moment and
    keeps it, so the rest is "not found" for the whole connection (#69).

    The objects are queued in BlueZ by then, and it sends its queue before any
    reply. So once it has answered a call they have all arrived. The call has
    to go over the connection bleak gets the signals on, only there they are
    in order.

    When this can be removed again: docs/KNOWN_ISSUES.md.
    """
    if not is_local_bluez_connection(client):
        return
    try:
        from bleak.backends.bluezdbus.manager import get_global_bluez_manager
        from dbus_fast import Message

        backend = client._backend
        path = backend._device_path
        manager = await get_global_bluez_manager()
        if not manager._properties[path]["org.bluez.Device1"]["ServicesResolved"]:
            # A reconnect with the table bleak kept, completed back then.
            return
        before = len(client.services.characteristics)
        # Not to be kept if this fails, the next connect reads it anew.
        manager._services_cache.pop(path, None)
        async with asyncio.timeout(_TABLE_QUERY_TIMEOUT):
            await manager._bus.call(Message(
                destination="org.bluez",
                path=path,
                interface="org.freedesktop.DBus.Properties",
                member="Get",
                signature="ss",
                body=["org.bluez.Device1", "ServicesResolved"],
            ))
            backend.services = await manager.get_services(path, False, None)
        late = len(client.services.characteristics) - before
    except Exception as err:  # noqa: BLE001 — bleak internals, link stays usable
        _LOGGER.warning("%s: could not complete the GATT table: %r", address, err)
        return
    if late > 0:
        _LOGGER.info(
            "%s: BlueZ announced the services too early, %d characteristics "
            "were picked up afterwards", address, late,
        )


class BleakTransport(SonicareTransport):
    """Direct BLE transport using bleak."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        bluetooth_adapter: Callable[[], str | None] | None = None,
        bond_address: str | None = None,
    ) -> None:
        self._hass = hass
        self._address = address
        # The address the brush was paired under, when it differs from
        # the identity the entry is keyed on.
        self._bond_address = (
            bond_address.upper()
            if bond_address and bond_address.upper() != address.upper()
            else None
        )
        # Read on every connect, like the bridge's pipelined-reads switch.
        self._bluetooth_adapter = bluetooth_adapter or (lambda: None)
        self._client: BleakClient | None = None
        self._disconnect_cb: Callable[[], None] | None = None
        self._last_read_errors: dict[str, str] = {}
        self._connection_path: str | None = None
        self._connected_scanner = None
        # True when the client was handed in rather than opened here. The
        # lender closes it, so disconnect() must let go without closing.
        self._borrowed = False
        # Set while capture_gatt reads, so a second capture answers busy.
        self.prefer_listed_services = False
        self.last_list_error: str | None = None

    @classmethod
    def borrowing(
        cls, hass: HomeAssistant, address: str, client: BleakClient
    ) -> "BleakTransport":
        """Wrap a connected client someone else owns.

        The config flow already holds an open client when it probes a device;
        this lets protocol code run over that link without opening a second
        one. Closing the link stays the lender's job.
        """
        transport = cls(hass, address)
        transport._client = client
        transport._borrowed = True
        return transport

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    @property
    def connection_path(self) -> str | None:
        return self._connection_path if self.is_connected else None

    @property
    def connection_rssi(self) -> int | None:
        if not self.is_connected or self._connected_scanner is None:
            return None
        try:
            result = self._connected_scanner.get_discovered_device_advertisement_data(
                self._address
            )
        except Exception:  # noqa: BLE001
            return None
        if not result:
            return None
        _device, adv = result
        rssi = getattr(adv, "rssi", None)
        if rssi is None or rssi <= -127:
            return None
        return int(rssi)

    def _connect_device(self) -> BLEDevice | None:
        """BLEDevice to connect with, or None when the brush is not in range.

        After pairing in place, BlueZ keeps the device object it found
        the brush under and only changes its address to the identity.
        Bleak's scanner keeps listing that object under the old address
        until the scanner restarts, so no scanner offers the identity
        and every connect fails before reaching the radio. Connecting
        through the scanner's entry for the bond address reaches the
        same object.
        """
        service_info = async_last_service_info(self._hass, self._address)
        if not service_info:
            return None
        if self._bond_address is None or async_scanner_devices_by_address(
            self._hass, self._address, connectable=True
        ):
            return service_info.device
        for scanner_device in async_scanner_devices_by_address(
            self._hass, self._bond_address, connectable=True
        ):
            _LOGGER.debug(
                "%s: no scanner lists the identity yet; connecting through "
                "the bond address %s",
                self._address,
                self._bond_address,
            )
            return scanner_device.ble_device
        return service_info.device

    async def connect(self) -> None:
        if self.is_connected:
            # A second establish would orphan the live client, whose
            # disconnect callback could later clear the new one.
            return
        device = self._connect_device()
        if device is None:
            raise TransportError(f"Device {self._address} not in range")

        if self._client is not None:
            # The disconnected callback for this client was never
            # delivered (link already dead) — still need disconnect() to
            # close bleak's own D-Bus connection for it, or it leaks
            # (see _cleanup_disconnected_client).
            await _cleanup_disconnected_client(self._client)
            self._client = None

        def _on_disconnect(_client):
            _LOGGER.info("%s: connection lost", self._address)
            self._client = None
            self._connection_path = None
            self._connected_scanner = None
            # Scheduled before the disconnect callback: if that callback
            # raises, cleanup must still happen or _client leaks its bus.
            # _client is the now-dead client bleak handed us; self._client
            # is already None above, so nothing else still references it.
            self._hass.async_create_task(_cleanup_disconnected_client(_client))
            if self._disconnect_cb:
                self._disconnect_cb()

        self._client = client = await bleak_establish(
            fixed_scanner_client_class(self._bluetooth_adapter()),
            device,
            "philips_sonicare",
            disconnected_callback=_on_disconnect,
            timeout=30.0,
        )
        await async_complete_gatt_table(client, self._address)
        if self._client is not client:
            raise TransportError(f"Device {self._address} disconnected again")
        self._connected_scanner = getattr(self._client, "_connected_scanner", None)
        self._connection_path = describe_connection_path(
            self._hass, self._client, device
        )
        _LOGGER.info("%s: connected via %s", self._address, self._connection_path)

    def has_characteristic(self, char_uuid: str) -> bool | None:
        if not self.is_connected:
            return None
        try:
            return any(
                str(char.uuid).lower() == char_uuid.lower()
                for service in self._client.services
                for char in service.characteristics
            )
        except Exception:  # noqa: BLE001 — services not resolved
            return None

    async def pair(self, timeout: float) -> None:
        """Pair (or, with an existing bond, encrypt) the live connection.

        Used for stock ESPHome Bluetooth proxies, which only encrypt a
        link when asked to (#52). Raises ProxyEncryptionError when the
        proxy reports the pairing as failed, TransportError for anything
        that says nothing about the bond (timeout, link drop, firmware
        without pairing support).
        """
        if not self.is_connected:
            raise TransportError(f"Device {self._address} not connected")
        try:
            paired = await asyncio.wait_for(self._client.pair(), timeout=timeout)
        except asyncio.TimeoutError as err:
            raise TransportError(
                f"pairing through the Bluetooth proxy timed out after {timeout:.0f}s"
            ) from err
        except NotImplementedError as err:
            raise TransportError(
                "the Bluetooth proxy firmware does not support pairing"
            ) from err
        except Exception as err:  # noqa: BLE001 — raw API errors from bleak_esphome
            if "pairing failed" in str(err).lower():
                raise ProxyEncryptionError(
                    f"encryption through the Bluetooth proxy failed: {err}"
                ) from err
            raise TransportError(
                f"pairing through the Bluetooth proxy aborted: {err}"
            ) from err
        if paired is False:
            # Older bleak_esphome reported a failed pairing by return value.
            raise ProxyEncryptionError(
                "encryption through the Bluetooth proxy failed"
            )

    async def disconnect(self) -> None:
        if self._borrowed:
            # The client belongs to the caller (config flow); leave it open.
            self._client = None
            return
        # Not gated on is_connected (see _cleanup_disconnected_client):
        # practically unreachable with a stale client here, since
        # _on_disconnect already nulls self._client first, but kept
        # consistent with the rest of the file regardless.
        if self._client:
            await _cleanup_disconnected_client(self._client)
        self._client = None

    def pop_read_error(self, char_uuid: str) -> str | None:
        return self._last_read_errors.pop(char_uuid, None)

    async def list_gatt_table(
        self, timeout: float = 5.0
    ) -> list[dict[str, Any]] | None:
        """Return the GATT table of the live connection in the bridge's format.

        Bleak resolved the table while connecting, so nothing goes over
        the air here. Each service is ``{"uuid", "characteristics":
        [{"uuid", "properties", "value_handle"}]}``. BlueZ numbers a
        characteristic by its declaration handle, the ESPHome proxy
        backend by its value handle; both are turned into the value
        handle the bridge reports. Returns None when not connected.
        """
        self.last_list_error = None
        if not self.is_connected:
            self.last_list_error = "not_connected"
            return None
        backend = getattr(self._client, "_backend", None)
        declaration_handles = "bluezdbus" in (type(backend).__module__ or "")
        table: list[dict[str, Any]] = []
        try:
            for service in self._client.services:
                chars = []
                for char in service.characteristics:
                    handle = getattr(char, "handle", None)
                    if handle is not None and declaration_handles:
                        handle += 1
                    chars.append({
                        "uuid": str(char.uuid).lower(),
                        "properties": list(char.properties),
                        "value_handle": handle,
                    })
                table.append({"uuid": str(service.uuid).lower(), "characteristics": chars})
        except Exception as err:  # noqa: BLE001 — services not resolved
            _LOGGER.debug("GATT table not available: %s", err)
            self.last_list_error = str(err)
            return None
        return table

    async def read_chars_connected(
        self, char_uuids: list[str]
    ) -> dict[str, bytes | None]:
        """Read characteristics over the live connection, one after another.

        Unlike read_chars, which opens a connection of its own, this
        stops as soon as the brush disconnects. A characteristic that
        answers with 0 bytes comes back as b"", a failed read as None.
        """
        results: dict[str, bytes | None] = {}
        for char_uuid in char_uuids:
            if not self.is_connected:
                break
            try:
                # A blank value stays b"", unlike read_char
                results[char_uuid] = bytes(await self._client.read_gatt_char(char_uuid))
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug("Read failed for %s: %s", char_uuid, e)
                self._last_read_errors[char_uuid] = str(e)
                results[char_uuid] = None
        return results

    async def read_char(self, char_uuid: str) -> bytes | None:
        if not self.is_connected:
            return None
        try:
            value = await self._client.read_gatt_char(char_uuid)
            return bytes(value) if value else None
        except Exception as e:
            _LOGGER.debug("Read failed for %s: %s", char_uuid, e)
            self._last_read_errors[char_uuid] = str(e)
            return None

    async def read_chars(self, char_uuids: list[str]) -> dict[str, bytes | None]:
        results: dict[str, bytes | None] = {u: None for u in char_uuids}
        device = self._connect_device()
        if device is None:
            _LOGGER.debug("Device %s not in range", self._address)
            return results

        client: BleakClient | None = None
        try:
            client = await bleak_establish(
                fixed_scanner_client_class(self._bluetooth_adapter()),
                device, "philips_sonicare", timeout=30.0,
            )
            if not client or not client.is_connected:
                return results
            await async_complete_gatt_table(client, self._address)

            for uuid in char_uuids:
                try:
                    value = await client.read_gatt_char(uuid)
                    if value:
                        results[uuid] = bytes(value)
                except Exception as e:
                    _LOGGER.debug("Read failed for %s: %s", uuid, e)
        except Exception as err:
            _LOGGER.debug("BLE poll error (device likely sleeping): %s", err)
        finally:
            if client:
                await _cleanup_disconnected_client(client)
        return results

    async def write_char(self, char_uuid: str, data: bytes) -> None:
        if not self.is_connected:
            raise TransportError("Not connected")
        await self._client.write_gatt_char(char_uuid, data)

    async def subscribe(self, char_uuid: str, cb: Callable[[str, bytes], None]) -> None:
        if not self.is_connected:
            raise TransportError("Not connected")

        def _bleak_cb(_sender, data):
            if _RAW_LOGGER.isEnabledFor(logging.DEBUG):
                _RAW_LOGGER.debug(
                    "%s: notify %s %s",
                    self._address,
                    char_uuid,
                    data.hex() if data else "",
                )
            cb(char_uuid, data)

        await self._client.start_notify(char_uuid, _bleak_cb)

    async def unsubscribe(self, char_uuid: str) -> None:
        if not self.is_connected:
            return
        try:
            await self._client.stop_notify(char_uuid)
        except Exception:
            pass

    async def unsubscribe_all(self) -> None:
        pass

    def set_disconnect_callback(self, cb: Callable[[], None]) -> None:
        self._disconnect_cb = cb


@dataclass(frozen=True)
class BridgePairing:
    """What an ESP bridge knows about the pairing with its brush."""

    # The bridge holds a bond for the brush.
    paired: bool
    # Connections in a row whose encryption failed, and the last reason.
    fail_count: int = 0
    fail_reason: str | None = None
    # Outcome of the last encryption; None if there was none since the
    # bridge started.
    auth_ok: bool | None = None
    # The brush answers without encryption, so it needs no pairing; None
    # until the bridge has seen it.
    open_gatt: bool | None = None

    @classmethod
    def from_event(
        cls, data: Mapping[str, Any], previous: BridgePairing | None = None
    ) -> BridgePairing | None:
        """Parse a status event; None if it carries no pairing state."""
        paired = data.get("paired")
        if paired not in ("true", "false"):
            return None
        try:
            fail_count = int(data.get("auth_fail_count") or 0)
        except ValueError:
            fail_count = 0
        flags = {"true": True, "false": False}
        open_gatt = flags.get(data.get("open_gatt", ""))
        if open_gatt is None and previous is not None:
            # A property of the brush; the bridge forgets it on a restart.
            open_gatt = previous.open_gatt
        return cls(
            paired=paired == "true",
            fail_count=fail_count,
            fail_reason=data.get("auth_fail_reason") or None,
            auth_ok=flags.get(data.get("auth_ok", "")),
            open_gatt=open_gatt,
        )


class EspBridgeTransport(SonicareTransport):
    """BLE transport via ESP32 ESPHome bridge."""

    # Class default so instances built without __init__ (tests) have it too.
    _bond_keys_fix: bool = False
    # Pairing state from the last heartbeat that carried one (bridge firmware
    # >= 1.17.0); None until then, and for good on older firmware.
    _pairing: BridgePairing | None = None
    _pairing_cb: Callable[[BridgePairing], None] | None = None
    _pairing_unsub: Callable[[], None] | None = None

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        esphome_device_name: str,
        esp_bridge_id: str = "",
        pipelined_reads_enabled: Callable[[], bool] | None = None,
    ) -> None:
        self._hass = hass
        self._address = address
        # User opt-out from the options flow. A callable, not a bool —
        # Sonicare options apply live without an entry reload, so the
        # toggle is evaluated per poll batch.
        self._pipelined_reads_enabled = pipelined_reads_enabled or (lambda: True)
        self._device_name = esphome_device_name
        # HA's ServiceRegistry lowercases service names, so the bridge_id suffix
        # is always lowercase on the wire — canonicalize here so service-name
        # building and bridge_id event filtering stay consistent.
        self._esp_bridge_id = (esp_bridge_id or "").lower()
        # char uuid → service uuid from the last list_gatt_table() call
        self._listed_char_services: dict[str, str] = {}
        # Set by capture_gatt: address reads through the listed table first,
        # so a model whose layout differs from CHAR_SERVICE_MAP (or a Kids
        # handle before its overrides are set) is read where it really is.
        self.prefer_listed_services = False
        self.last_list_error: str | None = None
        # Characteristics whose last read succeeded with an empty value
        # (read_char returns None for those, as for a failed read).
        self._empty_reads: set[str] = set()
        self._setup_done = False
        self._device_connected = False
        self._esp_alive = False
        self._last_heartbeat: float = 0.0
        self._disconnect_cb: Callable[[], None] | None = None
        self._event_unsub: Callable | None = None
        self._status_unsub: Callable | None = None
        self._heartbeat_check_unsub: Callable | None = None
        # Waiters per characteristic. A list, not a single slot: with the
        # pipelined poll cycle a concurrent entity/service read of the
        # same uuid must not clobber the poll's future (both waiters get
        # resolved by the one bridge reply).
        self._pending_reads: dict[str, list[asyncio.Future[bytes | None]]] = {}
        # True once the bridge reported a firmware that serialises
        # overlapping GATT reads (>= BRIDGE_PIPELINED_READS_VERSION).
        # Computed once per version report, not per poll.
        self._pipelined_reads = False
        self._last_read_errors: dict[str, str] = {}
        self._notify_callbacks: dict[str, Callable[[str, bytes], None]] = {}
        self._detected_mac: str | None = address if ":" in address else None
        # For an entry keyed by the brush's identity: the address the bridge
        # files its bond under, kept up to date from events matched through
        # peer_identity (see _is_other_brush).
        self._bond_address: str | None = None
        self._identity_cb: Callable[[str, str], None] | None = None
        self._bridge_version: str | None = None
        # Build environment reported by the bridge (info events, firmware
        # >= 1.10.0): which ESPHome/ESP-IDF the running firmware was built
        # with. Purely diagnostic — surfaced by the ESP Build sensor.
        self._esphome_version: str | None = None
        self._idf_version: str | None = None
        # True once the bridge reports that its firmware carries ESPHome's
        # workaround for the ESP-IDF 5.5.6 bond loss (esphome#22559). Bridges
        # without the workaround, and older bridge firmware, never send it.
        self._bond_keys_fix = False
        # Chip and where rotating peer addresses get resolved (firmware
        # >= 1.14.2): "host", "ctrl" or "ctrl_priv". See
        # esphome/KNOWN_ISSUES.md for why "ctrl" loses rotating brushes.
        self._chip: str | None = None
        self._addr_res: str | None = None
        # Called when any of the build fields above changes. The info event
        # often arrives after the coordinator's setup has already read them
        # (e.g. right after a reflash), so checks that depend on them must
        # re-run then instead of waiting for the next brush connection.
        self._build_info_cb: Callable[[], None] | None = None
        self._pending_info: asyncio.Future[dict[str, str]] | None = None
        self._ble_paired: str | None = None
        self._needs_resubscribe = False
        self._ready_event = asyncio.Event()
        # Counts "disconnected" status events. The coordinator compares
        # this against the count it saw when live setup ran to detect
        # reconnects it never observed: a brush can drop the link and be
        # back within well under the monitor loop's poll interval, so
        # is_connected never reads False from the loop's perspective and
        # the fresh read batch never runs. "disconnected" fires exactly
        # once per real disconnect — unlike "ready", which the bridge
        # heartbeat re-fires while no subscriptions exist and which would
        # oscillate with a teardown/re-setup cycle.
        self._disconnect_count = 0
        self._last_uptime: int | None = None
        self._boot_time: datetime | None = None

    @property
    def connection_path(self) -> str | None:
        return self._device_name if self._esp_alive else None

    def _svc_name(self, action: str) -> str:
        base = f"{self._device_name}_{action}"
        if self._esp_bridge_id:
            return f"{base}_{self._esp_bridge_id}"
        return base

    def _get_service_uuid(self, char_uuid: str) -> str:
        """Which service to address a characteristic through.

        The bridge names the service on every read and write, so this has to
        be right per handle rather than per characteristic: a Kids handle
        keeps the session characteristics in a service of its own, and
        addressing the storage service it does not have would simply fail.
        """
        if getattr(self, "prefer_listed_services", False):
            listed = self._listed_char_services.get(char_uuid.lower())
            if listed:
                return listed
        svc = (
            self.char_service_overrides.get(char_uuid)
            or CHAR_SERVICE_MAP.get(char_uuid)
            # Characteristics the integration does not know (GATT capture)
            # are found through the table of the last list_gatt_table().
            or self._listed_char_services.get(char_uuid.lower())
        )
        if not svc:
            raise TransportError(f"No service UUID mapping for characteristic {char_uuid}")
        return svc

    def _cancel_pending_reads(self) -> None:
        if not self._pending_reads:
            return
        for futures in self._pending_reads.values():
            for future in futures:
                if not future.done():
                    future.set_result(None)
        self._pending_reads.clear()

    def _resolve_pending_reads(self, uuid: str, result: bytes | None) -> bool:
        """Resolve every waiter registered for ``uuid``.

        Returns True if at least one waiter was resolved.
        """
        futures = self._pending_reads.pop(uuid, None)
        if not futures:
            return False
        for future in futures:
            if not future.done():
                future.set_result(result)
        return True

    def _discard_pending_read(
        self, uuid: str, future: asyncio.Future[bytes | None]
    ) -> None:
        """Remove one waiter without touching others for the same uuid."""
        futures = self._pending_reads.get(uuid)
        if not futures:
            return
        try:
            futures.remove(future)
        except ValueError:
            pass
        if not futures:
            self._pending_reads.pop(uuid, None)

    @property
    def detected_mac(self) -> str | None:
        return self._detected_mac

    @property
    def bond_address(self) -> str | None:
        """The address the bridge files this brush's bond under."""
        return self._bond_address or self._detected_mac

    def set_bond_address(self, address: str | None) -> None:
        self._bond_address = address.upper() if address else None

    def set_identity_callback(self, cb: Callable[[str, str], None]) -> None:
        """Register a callback for (peer_identity, mac) of our brush's status events."""
        self._identity_cb = cb

    @property
    def pairing(self) -> BridgePairing | None:
        """Pairing state as last reported, None if the bridge never did."""
        return self._pairing

    def set_pairing_callback(self, cb: Callable[[BridgePairing], None]) -> None:
        """Register a callback for every reported pairing state.

        Called on every heartbeat, not only on changes: whether a state
        persists is for the callback to judge.
        """
        self._pairing_cb = cb

    def _note_pairing(self, data: Mapping[str, Any]) -> None:
        """Take over the pairing fields of a status event, if it has any."""
        pairing = BridgePairing.from_event(data, self._pairing)
        if pairing is None:
            return
        self._pairing = pairing
        if self._pairing_cb is not None:
            self._pairing_cb(pairing)

    def _watch_pairing(self) -> None:
        """Follow the pairing state until stop_pairing_watch().

        On its own listener, because the live loop disconnects the transport
        while it waits between two attempts. A lost pairing keeps it in just
        that loop, so the reports about it would mostly go unheard.
        """
        if self._pairing_cb is None or self._pairing_unsub is not None:
            return

        @callback
        def _handle_pairing_event(event: Event) -> None:
            status = event.data.get("status")
            # The slot is empty by the time "unpaired" arrives, so the event
            # names our brush only as the one that was removed.
            if status == "unpaired":
                if self._is_our_address(event.data.get("previous_mac")):
                    self._note_pairing({"paired": "false"})
            elif status == "heartbeat" and not self._is_other_brush(event.data):
                self._note_pairing(event.data)

        self._pairing_unsub = self._hass.bus.async_listen(
            ESP_STATUS_EVENT_NAME, _handle_pairing_event
        )

    def stop_pairing_watch(self) -> None:
        """Stop following the pairing state, when the entry is unloaded."""
        if self._pairing_unsub is not None:
            self._pairing_unsub()
            self._pairing_unsub = None

    def _is_our_address(self, address: str | None) -> bool:
        if not address or not self._detected_mac:
            return False
        return address.upper() in (self._detected_mac.upper(), self._bond_address)

    def _is_other_brush(self, data: Mapping[str, Any]) -> bool:
        """True when a bridge event names a brush other than ours.

        An event matches by ``mac`` — our address or our bond address — or by
        ``peer_identity``. Bridges from firmware 1.15.0 add the latter when
        the brush's identity differs from the address its bond is filed
        under, which for a brush with a rotating address changes with every
        new pairing. Events without a mac, or before we know ours, pass as
        before.
        """
        mac = data.get("mac", "")
        if not mac or not self._detected_mac:
            return False
        ours = self._detected_mac.upper()
        mac = mac.upper()
        if mac == ours or (self._bond_address and mac == self._bond_address):
            return False
        return data.get("peer_identity", "").upper() != ours

    def _note_identity(self, data: Mapping[str, Any]) -> None:
        """Follow our brush's bond address and report its identity.

        Called for status events that passed _is_other_brush. A new bond
        address shows up when the brush was paired again; the identity lets
        an entry still keyed by its bond address switch over.
        """
        identity = (data.get("peer_identity") or "").upper()
        mac = (data.get("mac") or "").upper()
        if not identity or not mac or mac == "00:00:00:00:00:00":
            return
        if (
            self._detected_mac
            and identity == self._detected_mac.upper()
            and mac != identity
        ):
            self._bond_address = mac
        if self._identity_cb is not None:
            self._identity_cb(identity, mac)

    @property
    def bridge_version(self) -> str | None:
        return self._bridge_version

    @property
    def esphome_version(self) -> str | None:
        return self._esphome_version

    @property
    def idf_version(self) -> str | None:
        return self._idf_version

    @property
    def bond_keys_fix(self) -> bool:
        return self._bond_keys_fix

    def _update_bond_keys_fix(self, data: Mapping[str, Any]) -> bool:
        """Take the bond-keys flag from an info event; True if it changed.

        Every info event of bridge >= 1.10.0 carries ``idf_version``, so a
        missing flag next to it means the workaround is not in this build.
        Events without ``idf_version`` (heartbeats) leave the flag alone.
        """
        if "idf_version" not in data:
            return False
        fix = str(data.get("bond_keys_fix", "")).strip().strip("\"'") == "true"
        if fix == self._bond_keys_fix:
            return False
        self._bond_keys_fix = fix
        return True

    @property
    def chip(self) -> str | None:
        return self._chip

    @property
    def addr_res(self) -> str | None:
        return self._addr_res

    def set_build_info_callback(self, cb: Callable[[], None]) -> None:
        """Register a callback for changes of the reported build fields."""
        self._build_info_cb = cb

    @property
    def auto_tx_ack(self) -> bool:
        # Bridge v1.6.0+ echoes the seq from e50b0003 → e50b0004 on its own BLE
        # thread (~10 ms vs. 30-300 ms via Wi-Fi+HA), which keeps us inside the
        # brush's ~250 ms TX_ACK window during sustained brushing sessions.
        # Older bridges don't, so HA must keep sending the ack itself.
        if not self._bridge_version:
            return False
        try:
            return Version(self._bridge_version) >= Version("1.6.0")
        except Exception:
            return False

    @property
    def bridge_boot_time(self) -> datetime | None:
        """Return the ESP bridge boot timestamp.

        Computed from uptime on first sighting and refreshed only on
        detected restart (uptime regression) — stable during runtime.
        """
        return self._boot_time

    @property
    def ble_paired(self) -> str | None:
        return self._ble_paired

    @property
    def is_bridge_alive(self) -> bool:
        if not self._setup_done:
            return False
        if not self._hass.services.has_service("esphome", self._svc_name("ble_read_char")):
            return False
        return self._esp_alive

    @property
    def is_device_connected(self) -> bool:
        return self._device_connected

    @property
    def is_connected(self) -> bool:
        return self.is_bridge_alive and self._device_connected

    @property
    def disconnect_count(self) -> int:
        """Number of BLE "disconnected" status events seen so far."""
        return self._disconnect_count

    @property
    def needs_resubscribe(self) -> bool:
        return self._needs_resubscribe

    def acknowledge_resubscribe(self) -> None:
        self._needs_resubscribe = False

    async def connect(self) -> None:
        svc = self._svc_name("ble_read_char")
        if not self._hass.services.has_service("esphome", svc):
            raise TransportError(f"ESPHome service esphome.{svc} not available yet")

        if self._event_unsub:
            self._setup_done = True
            # Wait for bridge to report alive if not yet seen
            if not self._esp_alive:
                await self._wait_for_bridge()
            return

        @callback
        def _handle_event(event: Event) -> None:
            data = event.data
            mac = data.get("mac", "")
            if self._is_other_brush(data):
                return

            uuid = data.get("uuid", "")
            payload_hex = data.get("payload", "")
            error = data.get("error", "")

            if error and uuid and uuid in self._pending_reads:
                self._last_read_errors[uuid] = error
                self._resolve_pending_reads(uuid, None)
                return

            if not uuid:
                return

            if not payload_hex:
                # A successful read of an empty value — some models report
                # blank Hardware/Software Revision strings (0-byte reads,
                # no error). Resolve the waiters instead of dropping the
                # event, which would leave them running into the batch
                # timeout (observed: 3 empty chars stalled a 3 s poll
                # batch to the full 48 s ceiling).
                # Only a read that succeeded is empty: a late error event
                # (bridge read_timeout after HA gave up) carries no payload
                # either.
                if uuid in self._pending_reads and not error:
                    self._empty_reads.add(uuid)
                self._resolve_pending_reads(uuid, None)
                return

            if mac and not self._detected_mac:
                self._detected_mac = mac

            try:
                payload = bytes.fromhex(payload_hex)
            except ValueError:
                return

            self._resolve_pending_reads(uuid, payload)

            if uuid in self._notify_callbacks:
                if _RAW_LOGGER.isEnabledFor(logging.DEBUG):
                    _RAW_LOGGER.debug(
                        "%s: notify %s %s",
                        self._address,
                        uuid,
                        payload.hex() if payload else "",
                    )
                self._notify_callbacks[uuid](uuid, payload)

        self._event_unsub = self._hass.bus.async_listen(ESP_EVENT_NAME, _handle_event)

        @callback
        def _handle_status_event(event: Event) -> None:
            mac = event.data.get("mac", "")
            if self._is_other_brush(event.data):
                return
            self._note_identity(event.data)

            status = event.data.get("status", "")
            version = event.data.get("version")
            if version:
                # Defensive: normalise stray surrounding quotes/whitespace so a
                # firmware that reports e.g. '"1.6.1"' still parses as 1.6.1.
                if isinstance(version, str):
                    version = version.strip().strip("\"'").strip()
                if version != self._bridge_version:
                    self._bridge_version = version
                    try:
                        self._pipelined_reads = Version(version) >= Version(
                            BRIDGE_PIPELINED_READS_VERSION
                        )
                    except Exception:  # noqa: BLE001 — unparseable (dev build)
                        self._pipelined_reads = False

            # Build-environment fields ride on info events only (not on
            # heartbeats), so keep the last seen value.
            build_changed = False
            for key, attr in (
                ("esphome_version", "_esphome_version"),
                ("idf_version", "_idf_version"),
                ("chip", "_chip"),
                ("addr_res", "_addr_res"),
            ):
                value = event.data.get(key)
                if value:
                    value = str(value).strip().strip("\"'").strip()
                    if value != getattr(self, attr):
                        setattr(self, attr, value)
                        build_changed = True
            if self._update_bond_keys_fix(event.data):
                build_changed = True
            if build_changed and self._build_info_cb is not None:
                self._build_info_cb()

            self._last_heartbeat = time.monotonic()
            was_alive = self._esp_alive
            was_connected = self._device_connected

            if not self._esp_alive:
                self._esp_alive = True

            # Detect ESP restart via uptime regression.  After reboot the
            # bridge loses all BLE subscriptions, but HA's notify_callbacks
            # still hold stale entries.  Clear them so the "ready" handler
            # below flags a resubscribe.  Fires on info/heartbeat/ready
            # events (all include uptime_s since ESP v1.2.3).
            uptime_str = event.data.get("uptime_s")
            if uptime_str is not None:
                try:
                    new_uptime = int(uptime_str)
                    is_restart = (
                        self._last_uptime is not None
                        and new_uptime < self._last_uptime
                    )
                    if is_restart:
                        _LOGGER.info(
                            "ESP bridge restarted (uptime %ds → %ds) — "
                            "clearing stale subscriptions",
                            self._last_uptime, new_uptime,
                        )
                        self._notify_callbacks.clear()
                        self._needs_resubscribe = True
                    # Set boot_time on first sighting and on every restart —
                    # keeps the timestamp stable during normal runtime.
                    if is_restart or self._boot_time is None:
                        self._boot_time = datetime.now(timezone.utc) - timedelta(
                            seconds=new_uptime
                        )
                    self._last_uptime = new_uptime
                except ValueError:
                    pass

            if status == "info":
                # Filter by bridge_id if present (multi-device ESP).
                # Lowercase to match the canonicalized self._esp_bridge_id.
                event_bridge_id = event.data.get("bridge_id", "").lower()
                if event_bridge_id and self._esp_bridge_id and event_bridge_id != self._esp_bridge_id:
                    return
                # Only set _detected_mac from info events (bridge_id filtered)
                # to avoid cross-contamination from other instances' heartbeats
                if mac and not self._detected_mac:
                    self._detected_mac = mac
                paired = event.data.get("paired")
                if paired is not None:
                    self._ble_paired = paired
                ble_connected = event.data.get("ble_connected")
                if ble_connected is not None:
                    self._device_connected = ble_connected == "true"
                if self._pending_info and not self._pending_info.done():
                    self._pending_info.set_result(dict(event.data))
            elif status == "heartbeat":
                ble_connected = event.data.get("ble_connected") == "true"
                self._device_connected = ble_connected
                if not ble_connected:
                    self._cancel_pending_reads()
            elif status == "ready":
                # Only mark device connected after GATT discovery is
                # complete ("ready"), not on "connected" (GATT_OPEN_EVT)
                # which fires before the characteristic table is populated.
                self._device_connected = True
                self._ready_event.set()
                # Only flag resubscribe if HA has no active subscriptions.
                # The bridge re-fires "ready" on every heartbeat when it
                # has no subscriptions — ignore if HA already subscribed.
                if not self._notify_callbacks:
                    self._needs_resubscribe = True
            elif status == "connected":
                pass  # GATT discovery still in progress

            elif status == "disconnected":
                self._device_connected = False
                self._disconnect_count += 1
                self._cancel_pending_reads()

            # Fire callback when any component of state changed
            if self._disconnect_cb and (
                was_alive != self._esp_alive
                or was_connected != self._device_connected
            ):
                self._disconnect_cb()

        self._status_unsub = self._hass.bus.async_listen(ESP_STATUS_EVENT_NAME, _handle_status_event)
        self._watch_pairing()

        @callback
        def _check_heartbeat(now=None) -> None:
            if not self._setup_done or self._last_heartbeat == 0:
                return
            elapsed = time.monotonic() - self._last_heartbeat
            if elapsed > ESP_HEARTBEAT_TIMEOUT and self._esp_alive:
                self._esp_alive = False
                # Without heartbeats nothing reports the BLE link either; the
                # next heartbeat sets it again from its ble_connected field.
                self._device_connected = False
                self._cancel_pending_reads()
                if self._disconnect_cb:
                    self._disconnect_cb()

        self._heartbeat_check_unsub = async_track_time_interval(
            self._hass, _check_heartbeat, timedelta(seconds=15)
        )

        self._setup_done = True

        # Wait for bridge to report alive and device connected
        await self._wait_for_bridge()

    async def _wait_for_bridge(self) -> None:
        """Wait until the ESP bridge reports alive and BLE device connected."""
        if self.is_connected:
            return
        self._ready_event.clear()
        _LOGGER.debug("%s: Waiting for ESP bridge ready event...", self._address)
        # Trigger immediate info event instead of waiting for next heartbeat
        try:
            await self._hass.services.async_call(
                "esphome", self._svc_name("ble_get_info"), {}, blocking=True,
            )
        except Exception:
            pass
        # Wait up to 10s for ESP to report alive
        for _ in range(10):
            await asyncio.sleep(1)
            if self._esp_alive:
                break
        if not self._esp_alive:
            raise TransportError("ESP bridge did not respond within 10s")
        if self.is_connected:
            _LOGGER.info(
                "ESP bridge ready (mac=%s, version=%s)",
                self._detected_mac,
                self._bridge_version,
            )
            return
        # ESP alive but device not connected — wait for "ready" event
        _LOGGER.debug(
            "%s: ESP bridge alive, waiting for BLE device to connect...",
            self._address,
        )
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=10.0)
        except asyncio.TimeoutError:
            if self.is_connected:
                _LOGGER.info("ESP bridge ready after timeout (mac=%s)", self._detected_mac)
                return
            _LOGGER.debug("ESP bridge alive but BLE device not connected (yet)")
            return
        _LOGGER.info(
            "ESP bridge ready (mac=%s, version=%s)",
            self._detected_mac,
            self._bridge_version,
        )

    async def disconnect(self) -> None:
        if self._event_unsub:
            self._event_unsub()
            self._event_unsub = None
        if self._status_unsub:
            self._status_unsub()
            self._status_unsub = None
        if self._heartbeat_check_unsub:
            self._heartbeat_check_unsub()
            self._heartbeat_check_unsub = None
        self._setup_done = False
        self._device_connected = False
        self._esp_alive = False
        self._ready_event.clear()
        self._pending_reads.clear()
        self._notify_callbacks.clear()

    def pop_read_error(self, char_uuid: str) -> str | None:
        return self._last_read_errors.pop(char_uuid, None)

    async def read_char(
        self, char_uuid: str, timeout: float = ESP_READ_TIMEOUT
    ) -> bytes | None:
        self._empty_reads.discard(char_uuid)
        if not self._setup_done:
            return None
        service_uuid = self._get_service_uuid(char_uuid)
        self._last_read_errors.pop(char_uuid, None)
        future: asyncio.Future[bytes | None] = self._hass.loop.create_future()
        self._pending_reads.setdefault(char_uuid, []).append(future)

        try:
            await self._hass.services.async_call(
                "esphome",
                self._svc_name("ble_read_char"),
                {"service_uuid": service_uuid, "char_uuid": char_uuid},
                blocking=True,
            )
        except HomeAssistantError as err:
            self._discard_pending_read(char_uuid, future)
            _LOGGER.debug("Service call failed for %s: %s", char_uuid, err)
            return None

        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            self._discard_pending_read(char_uuid, future)
            _LOGGER.debug("Read timeout for %s (other reads continue)", char_uuid)
            return None

    def read_was_empty(self, char_uuid: str) -> bool:
        """True when the last read of the characteristic returned 0 bytes."""
        return char_uuid in self._empty_reads

    @property
    def queues_operations(self) -> bool:
        """Whether the bridge runs overlapping operations one after another."""
        return self._pipelined_reads

    async def read_chars(self, char_uuids: list[str]) -> dict[str, bytes | None]:
        if not self._setup_done:
            await self.connect()
        if not char_uuids:
            return {}
        if not self.is_connected:
            return {u: None for u in char_uuids}

        if self._pipelined_reads and self._pipelined_reads_enabled():
            # Fire all reads at once — the bridge serialises GATT ops via its
            # pending-calls queue (drained one at a time on each completion),
            # so we get back-to-back BLE reads without HA-loop overhead
            # between them. read_char never raises (returns None on failure)
            # so a bare gather is safe.
            #
            # The timeout must cover the whole queue, not one read: with N
            # reads queued behind each other, the last one legitimately waits
            # N × read-time. Budget for one bridge-side ATT watchdog stall
            # (10 s) plus a slow connection interval — bridge error events
            # (read_timeout, queue_full, not_found) still resolve futures
            # early, so a failure-free ceiling costs nothing in wall-clock.
            batch_timeout = BATCH_READ_TIMEOUT_BASE + 1.0 * len(char_uuids)
            started = time.monotonic()
            offsets: dict[str, float] = {}

            async def _timed_read(u: str) -> bytes | None:
                value = await self.read_char(u, timeout=batch_timeout)
                offsets[u] = time.monotonic() - started
                return value

            results = await asyncio.gather(
                *(_timed_read(u) for u in char_uuids)
            )
            batch = dict(zip(char_uuids, results))
            self._log_batch_timing("pipelined", batch, started)
            # Completion timeline: uniform ~x-ms gaps mean the link paces the
            # queue (connection interval); a burst at the end means delivery
            # stalls elsewhere.
            if _LOGGER.isEnabledFor(logging.DEBUG):
                timeline = " ".join(
                    f"{u[:8].lstrip('0') or '0'}={t:.2f}"
                    for u, t in sorted(offsets.items(), key=lambda kv: kv[1])
                )
                _LOGGER.debug(
                    "Read batch timeline for %s [%s]: %s",
                    self._address,
                    self._esp_bridge_id or self._device_name,
                    timeline,
                )
            return batch

        # Serial fallback for bridges without the single-ATT-op scheduler
        # (or with the pipelined-reads option switched off).
        started = time.monotonic()
        sequential: dict[str, bytes | None] = {}
        for uuid in char_uuids:
            sequential[uuid] = await self.read_char(uuid)
        self._log_batch_timing("sequential", sequential, started)
        return sequential

    def _log_batch_timing(
        self, mode: str, results: dict[str, bytes | None], started: float
    ) -> None:
        """One line per poll batch so pipelined vs. sequential is comparable."""
        elapsed = time.monotonic() - started
        ok = sum(1 for v in results.values() if v is not None)
        slot = self._esp_bridge_id or self._device_name
        _LOGGER.info(
            "Read batch (%s) for %s [%s]: %d/%d chars in %.2f s (bridge %s)",
            mode,
            self._address,
            slot,
            ok,
            len(results),
            elapsed,
            self._bridge_version or "unknown",
        )
        failed = [u for u, v in results.items() if v is None]
        if failed:
            _LOGGER.debug(
                "Read batch for %s [%s]: no data for %s",
                self._address,
                slot,
                ", ".join(failed),
            )

    async def write_char(self, char_uuid: str, data: bytes) -> None:
        if not self._setup_done:
            raise TransportError("Not connected")
        service_uuid = self._get_service_uuid(char_uuid)
        try:
            await self._hass.services.async_call(
                "esphome",
                self._svc_name("ble_write_char"),
                {"service_uuid": service_uuid, "char_uuid": char_uuid, "data": data.hex()},
                blocking=True,
            )
        except HomeAssistantError as err:
            raise TransportError(f"ESP write_char failed: {err}") from err

    async def subscribe(self, char_uuid: str, cb: Callable[[str, bytes], None]) -> None:
        if not self._setup_done:
            raise TransportError("Not connected")
        service_uuid = self._get_service_uuid(char_uuid)
        self._notify_callbacks[char_uuid] = cb
        try:
            await self._hass.services.async_call(
                "esphome",
                self._svc_name("ble_subscribe"),
                {"service_uuid": service_uuid, "char_uuid": char_uuid},
                blocking=True,
            )
        except HomeAssistantError as err:
            self._notify_callbacks.pop(char_uuid, None)
            raise TransportError(f"ESP subscribe failed: {err}") from err

    async def unsubscribe(self, char_uuid: str) -> None:
        self._notify_callbacks.pop(char_uuid, None)
        if not self._setup_done or not self._device_connected:
            return
        service_uuid = self._get_service_uuid(char_uuid)
        try:
            await self._hass.services.async_call(
                "esphome",
                self._svc_name("ble_unsubscribe"),
                {"service_uuid": service_uuid, "char_uuid": char_uuid},
                blocking=True,
            )
        except Exception:
            pass

    async def unsubscribe_all(self) -> None:
        if not self._device_connected:
            # Device already gone — just clear local callbacks
            self._notify_callbacks.clear()
            return
        for char_uuid in list(self._notify_callbacks.keys()):
            await self.unsubscribe(char_uuid)

    async def get_bridge_info(self) -> dict[str, str] | None:
        """Request diagnostic info from ESP bridge via ble_get_info service."""
        if not self._setup_done:
            return None

        self._pending_info = self._hass.loop.create_future()

        try:
            await self._hass.services.async_call(
                "esphome",
                self._svc_name("ble_get_info"),
                {},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.debug("ESP get_bridge_info failed: %s", err)
            self._pending_info = None
            return None

        try:
            return await asyncio.wait_for(self._pending_info, timeout=5.0)
        except asyncio.TimeoutError:
            _LOGGER.warning("ESP get_bridge_info timeout")
            self._pending_info = None
            return None

    @staticmethod
    def _canonical_uuid(uuid: str) -> str:
        """Return a UUID in canonical 128-bit lowercase form.

        The bridge emits short-form UUIDs for assigned-number services
        (``"0x180F"`` for Battery, ``"0x180A"`` for Device Information)
        and full 128-bit strings for custom services. Our constants are
        always 128-bit lowercase, so string equality against the
        ``SVC_*`` values needs the short forms expanded to the standard
        Bluetooth Base UUID before comparing.
        """
        u = uuid.strip().lower()
        if u.startswith("0x"):
            u = u[2:]
        if len(u) == 4:
            return f"0000{u}-0000-1000-8000-00805f9b34fb"
        if len(u) == 8:
            return f"{u}-0000-1000-8000-00805f9b34fb"
        return u

    async def list_services(self, timeout: float = 5.0) -> list[str]:
        """Enumerate the connected device's GATT services via the bridge.

        Returns the discovered service UUIDs in discovery order, each
        normalised to the canonical 128-bit lowercase form so callers can
        compare directly against ``SVC_*`` constants. Returns an empty
        list on timeout or service-call failure — callers should treat
        that as "couldn't determine" rather than "no services present",
        since older bridges and disconnected sessions both look the same
        from here.
        """
        table = await self.list_gatt_table(timeout)
        return [svc["uuid"] for svc in table or []]

    async def list_gatt_table(
        self, timeout: float = 5.0
    ) -> list[dict[str, Any]] | None:
        """Return the connected device's GATT table as seen by the bridge.

        Calls ``ble_list_services`` and collects the resulting per-service
        events (one ``esphome.philips_sonicare_ble_services`` event per
        service, keyed by ``service_index`` / ``service_count``). Each
        service is ``{"uuid", "characteristics": [{"uuid", "properties",
        "value_handle"}]}`` with canonical UUIDs and bleak-style property
        names; ``value_handle`` is None for bridges before 1.16.0, which do
        not send it. A service whose characteristics the bridge could not
        list carries ``chars_error``. Returns None on timeout, service-call
        failure or a bridge error; ``last_list_error`` then says which.
        """
        self.last_list_error = None
        if not self.is_connected:
            self.last_list_error = "not_connected"
            return None

        loop = self._hass.loop
        result_future: asyncio.Future[list[dict[str, Any]] | None] = (
            loop.create_future()
        )
        collected: dict[int, dict[str, Any]] = {}
        expected_count: int | None = None

        @callback
        def _handler(event: Event) -> None:
            nonlocal expected_count
            data = event.data
            # Another slot or ESP answering its own ble_list_services: its
            # mac may not tell us apart yet (setup flow before the info event).
            bridge_id = str(data.get("bridge_id", "")).lower()
            if bridge_id and self._esp_bridge_id and bridge_id != self._esp_bridge_id:
                return
            if self._is_other_brush(data):
                return
            if data.get("error"):
                # Bridges from 1.16.0 on answer failures right away instead
                # of leaving us to run into the timeout.
                _LOGGER.debug("ESP list_services failed: %s", data["error"])
                self.last_list_error = str(data["error"])
                if not result_future.done():
                    result_future.set_result(None)
                return
            try:
                count = int(data.get("service_count", "0"))
                index = int(data.get("service_index", "0"))
            except (TypeError, ValueError):
                return
            uuid = data.get("service_uuid") or ""
            if uuid:
                collected[index] = {
                    "uuid": self._canonical_uuid(uuid),
                    "characteristics": parse_service_chars(
                        str(data.get("service_chars") or "")
                    ),
                }
                if data.get("chars_error"):
                    collected[index]["chars_error"] = str(data["chars_error"])
            if expected_count is None:
                expected_count = count
            if (
                expected_count
                and len(collected) >= expected_count
                and not result_future.done()
            ):
                result_future.set_result([collected[i] for i in sorted(collected)])
            elif expected_count == 0 and not result_future.done():
                result_future.set_result([])

        unsub = self._hass.bus.async_listen(ESP_SERVICES_EVENT_NAME, _handler)
        try:
            await self._hass.services.async_call(
                "esphome",
                self._svc_name("ble_list_services"),
                {},
                blocking=True,
            )
            table = await asyncio.wait_for(result_future, timeout=timeout)
        except (HomeAssistantError, asyncio.TimeoutError) as err:
            _LOGGER.debug("ESP list_services failed: %s", err)
            self.last_list_error = "no_answer"
            return None
        finally:
            unsub()
        if table:
            self._listed_char_services = {
                char["uuid"]: svc["uuid"]
                for svc in table
                for char in svc["characteristics"]
            }
        return table

    async def set_notify_throttle(self, ms: int) -> bool:
        if not self.is_connected:
            return False
        try:
            await self._hass.services.async_call(
                "esphome",
                self._svc_name("ble_set_throttle"),
                {"throttle_ms": str(ms)},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.debug("Could not set the notification throttle: %s", err)
            return False
        return True

    async def set_pair_mode(self, enabled: bool, timeout_s: int = 60) -> None:
        """Arm (enabled=True) or cancel (enabled=False) pair-mode on the bridge.

        Mode B only — Mode A bridges accept the call but have nothing to do.
        On enable, the bridge will scan via service-UUID and pair the first
        Sonicare it finds, then emit a `pair_complete` status event with the
        identity_address. On timeout: `pair_timeout`. Events are filtered by
        bridge_id on the HA side.
        """
        if not self._setup_done:
            raise TransportError("Not connected")
        await self._hass.services.async_call(
            "esphome",
            self._svc_name("ble_pair_mode"),
            {"enabled": enabled, "timeout_s": str(timeout_s)},
            blocking=True,
        )

    async def request_unpair(self) -> None:
        """Remove the BLE bond and clear the persisted identity on the bridge.

        Bridge ends up with `pair_capable=true` again so the user can re-pair
        another Sonicare.
        """
        if not self._setup_done:
            raise TransportError("Not connected")
        await self._hass.services.async_call(
            "esphome",
            self._svc_name("ble_unpair"),
            {},
            blocking=True,
        )

    def set_disconnect_callback(self, cb: Callable[[], None]) -> None:
        self._disconnect_cb = cb


_PROP_LETTERS = {
    "R": "read",
    "W": "write",
    "w": "write-without-response",
    "N": "notify",
    "I": "indicate",
}


def parse_service_chars(raw: str) -> list[dict[str, Any]]:
    """Parse a bridge ``service_chars`` field: "uuid/props[/handle],...".

    Bridges before 1.16.0 send ``uuid/props`` (props left out when empty),
    later ones append the value handle in hex — the handle of the value
    attribute, one above the declaration handle BlueZ/bleak report.
    """
    chars: list[dict[str, Any]] = []
    for item in filter(None, raw.split(",")):
        parts = item.split("/")
        entry: dict[str, Any] = {
            "uuid": EspBridgeTransport._canonical_uuid(parts[0]),
            "properties": [
                _PROP_LETTERS[c]
                for c in (parts[1] if len(parts) > 1 else "")
                if c in _PROP_LETTERS
            ],
            "value_handle": None,
        }
        if len(parts) > 2 and parts[2]:
            try:
                entry["value_handle"] = int(parts[2], 16)
            except ValueError:
                pass
        chars.append(entry)
    return chars
