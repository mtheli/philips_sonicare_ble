# custom_components/philips_sonicare/coordinator.py
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import logging
import time
import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.config_entries import ConfigEntry
from homeassistant.components import bluetooth as ha_bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothScanningMode,
    async_register_callback,
)

try:
    from dbus_fast.aio import MessageBus
    from dbus_fast import BusType, Message, MessageType
    HAS_DBUS_FAST = True
except ImportError:
    HAS_DBUS_FAST = False

from .transport import (
    BleakTransport,
    BridgePairing,
    EspBridgeTransport,
    SonicareTransport,
    is_auth_refusal,
    is_encryption_refusal,
    register_advertisements,
)
from .exceptions import ProxyEncryptionError, TransportError
from .classic_protocol import StoredHead
from .condor_adapter import HEAD_UNREAD, resolve_brushing_mode
from .helpers import async_get_own_device
from .brushheads import BrushHeadOwners
from .session_history import (
    NO_SESSION_ID,
    UNANSWERED_LIMIT,
    SessionHistory,
    async_remove_history,
    compact,
)
from .const import (
    BLUETOOTH_ADAPTER_AUTO,
    BRUSHHEAD_CHARS,
    CHAR_MODEL_NUMBER,
    CONF_BLUETOOTH_ADAPTER,
    DOMAIN,
    SVC_CONDOR,
    SVC_BRUSHHEAD,
    SVC_SENSOR,
    CHAR_SESSION_TYPE,
    SESSION_RECORD_ROUTINE,
    CHAR_BATTERY_LEVEL,
    CHAR_MODEL_NUMBER,
    CHAR_SERIAL_NUMBER,
    CHAR_FIRMWARE_REVISION,
    CHAR_HARDWARE_REVISION,
    CHAR_SOFTWARE_REVISION,
    CHAR_MANUFACTURER_NAME,
    CHAR_HANDLE_STATE,
    CHAR_AVAILABLE_ROUTINE_IDS,
    CHAR_MOTOR_RUNTIME,
    CHAR_SESSION_ID,
    CHAR_BRUSHING_MODE,
    CHAR_BRUSHING_STATE,
    CHAR_BRUSHING_TIME,
    CHAR_ROUTINE_LENGTH,
    CHAR_INTENSITY,
    CHAR_LATEST_SESSION_ID,
    CHAR_SESSION_COUNT,
    CHAR_BRUSHHEAD_SERIAL,
    CHAR_BRUSHHEAD_DATE,
    CHAR_BRUSHHEAD_LIFETIME_LIMIT,
    CHAR_BRUSHHEAD_LIFETIME_USAGE,
    CHAR_BRUSHHEAD_NFC_VERSION,
    CHAR_BRUSHHEAD_TYPE,
    CHAR_BRUSHHEAD_PAYLOAD,
    CHAR_BRUSHHEAD_RING_ID,
    CHAR_ERROR_PERSISTENT,
    CHAR_ERROR_VOLATILE,
    CHAR_HANDLE_TIME,
    EVENT_STORED_SESSION,
    HANDLE_CLOCK_DATE_MIN,
    supports_stored_sessions,
    condor_keeps_sessions,
    HANDLE_STATE_CHARGING,
    HANDLE_STATE_RUNNING,
    KIDS_CHAR_SERVICE_OVERRIDE,
    is_condor_kids_model,
    is_kids_model,
    uses_direct_session_read,
    KIDS_SESSIONS_KEPT,
    BRUSHHEAD_LIFETIME_S,
    CONF_BRUSHHEAD_CHANGED,
    reckons_head_wear,
    SENSOR_ENABLE_PRESSURE,
    SENSOR_ENABLE_TEMPERATURE,
    SENSOR_ENABLE_GYROSCOPE,
    CONF_SENSOR_PRESSURE,
    CONF_SENSOR_TEMPERATURE,
    CONF_SENSOR_GYROSCOPE,
    DEFAULT_SENSOR_PRESSURE,
    DEFAULT_SENSOR_TEMPERATURE,
    DEFAULT_SENSOR_GYROSCOPE,
    supports_mode_write,
    CHAR_SERVICE_MAP,
    NOTIFICATION_CHARS,
    ROUTINE_CHARS,
    STATE_CHARS,
    POLL_READ_CHARS,
    LIVE_READ_CHARS,
    AFTER_SESSION_CHARS,
    CONF_ADDRESS,
    CONF_TRANSPORT_TYPE,
    CONF_SERVICES,
    CONF_CONDOR_PORTS,
    CONDOR_DEVICE_PRODUCT,
    CONDOR_GATING_PORTS,
    CONDOR_PORT_BRUSHHEAD,
    CONDOR_PORT_SENSORDATA,
    condor_serves_port,
    learned_condor_ports,
    TRANSPORT_ESP_BRIDGE,
    TRANSPORT_MQTT_GATEWAY,
    MIN_BRIDGE_VERSION,
    CONF_NOTIFY_THROTTLE,
    DEFAULT_NOTIFY_THROTTLE,
    CONF_WARN_COUNTERFEIT,
    CONF_SESSION_BRUSHHEADS,
    DEFAULT_SESSION_BRUSHHEADS,
    keeps_brushhead_records,
    CONF_ESP_DEVICE_NAME,
    CONF_BOND_ADDRESS,
    CONF_PENDING_IDENTITY,
    IDF_BOND_LOSS_VERSIONS,
    BRIDGE_PAIRING_ISSUE_URL,
    IDF_BOND_LOSS_ISSUE_URL,
    ROTATING_ADDRESS_ISSUE_URL,
    DEFAULT_WARN_COUNTERFEIT,
    COUNTERFEIT_DETECTION_DELAY,
)

_LOGGER = logging.getLogger(__name__)
_RAW_LOGGER = logging.getLogger(__name__ + ".raw")
_RAW_LOGGER.setLevel(logging.WARNING)  # silent unless explicitly enabled

# Delay before a failed ESP-bridge setup is retried. The bridge re-offers a
# connected device every 15 s, so waiting much longer than that only adds
# dead time.
ESP_RETRY_DELAY = 20
# Condor over a stock Bluetooth proxy (#52): pair() timeout, and after how
# many failed encryptions in a row the repair issue is raised.
PROXY_PAIR_TIMEOUT = 15
PROXY_ENCRYPT_ISSUE_AFTER = 3
# Repair issue when an ESP bridge lost the pairing or cannot use it. A missing
# bond must show in this many heartbeats in a row (15 s apart), so a pairing
# in progress does not count.
BRIDGE_BOND_MISSING_REPORTS = 3
# A failed encryption can be a weak signal, and a brush connects several times
# while it is awake. So it takes this many failed connections, and they must
# spread over this time, which is longer than one brushing session.
BRIDGE_AUTH_FAIL_LINKS = 3
BRIDGE_AUTH_FAIL_SPAN_S = 600
# GATT errors that mean the link is not encrypted (ATT 0x05 Insufficient
# Authentication, 0x0F Insufficient Encryption) as bleak_esphome words them.
_ATT_ENCRYPTION_ERROR = re.compile(r"\berror=(?:5|15)\b")

STORAGE_VERSION = 1
# Debounced: brushing sessions update data every second, so the actual disk
# write lands once, shortly after the burst ends. Store flushes any pending
# save on HA shutdown by itself.
STORAGE_SAVE_DELAY = 10

# Live session state is not persisted — the brush is asleep again by the time
# HA comes back up, so restoring "brushing" would be wrong and would unlock
# the session-gated sensors (pressure/temperature) with stale values.
UNPERSISTED_KEYS = {
    "handle_state",
    "handle_state_value",
    "brushing_state",
    "brushing_state_value",
    "pressure",
    "pressure_alarm",
    "pressure_state",
    "temperature",
    # Never restore a stale counterfeit verdict across a restart — re-derive it
    # from a live serial read instead.
    "brushhead_counterfeit",
}


def _has_reported_value(value: str | None) -> bool:
    """True when a Device Information string carries actual content.

    Handles answer characteristics they don't populate in several ways:
    an empty string, a run of ASCII zeros, or a block of NUL bytes that
    arrives as "\\x00\\x00…" once decoded. All of them mean "not
    reported" rather than a value worth putting on the device page —
    written through, they leave a row with a blank value that reads as
    broken data.
    """
    if not value:
        return False
    # Drop anything unprintable (NUL padding, stray control bytes) before
    # deciding; a field made only of those carries nothing.
    cleaned = "".join(c for c in value if c.isprintable()).strip()
    return bool(cleaned) and any(c not in "0:" for c in cleaned)


def _storage_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}"


async def async_remove_stored_data(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the persisted device data of a removed config entry."""
    await Store(hass, STORAGE_VERSION, _storage_key(entry_id)).async_remove()
    await async_remove_history(hass, entry_id)


def _condor_gate_signature(
    ports: dict[str, list[str]] | None,
) -> frozenset[str] | None:
    """The part of a port set that decides which entities exist.

    Two sets with the same signature produce the same entities, so a change
    between them never needs a reload.
    """
    if ports is None:
        return None
    device = set(ports.get(CONDOR_DEVICE_PRODUCT, ()))
    return frozenset(p for p in CONDOR_GATING_PORTS if p in device)


def _condor_ports_shrink(
    stored: dict[str, list[str]], observed: dict[str, list[str]]
) -> bool:
    """True when ``observed`` drops a product or a port ``stored`` had."""
    for prod, ports in stored.items():
        if prod not in observed:
            return True
        if set(ports) - set(observed[prod]):
            return True
    return False


class PhilipsSonicareCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Data update coordinator for Philips Sonicare."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        transport: SonicareTransport,
    ) -> None:
        """Initialize the coordinator."""
        self.entry = entry
        self.address = entry.data.get("address", "unknown")
        self.transport = transport
        self._bridge_pairing_shown: tuple[str | None, BridgePairing] | None = None
        # None until checked: a reload keeps the issue of the previous run.
        self._bridge_pairing_issue: bool | None = None
        self._bridge_bond_missing = 0
        # Failed connections in a row as last reported, and when the first and
        # the latest of them showed up.
        self._bridge_auth_fails = 0
        self._bridge_auth_fail_first = 0.0
        self._bridge_auth_fail_last = 0.0
        transport_type = entry.data.get(CONF_TRANSPORT_TYPE)
        self._is_esp_bridge = transport_type == TRANSPORT_ESP_BRIDGE
        self._is_mqtt_gateway = transport_type == TRANSPORT_MQTT_GATEWAY
        # Something between HA and the brush holds the BLE link (ESP bridge
        # or MQTT gateway): no advertisements to wait for, the brush shows
        # up as a "connected" event on the transport instead.
        self._is_gateway = self._is_esp_bridge or self._is_mqtt_gateway
        if isinstance(transport, EspBridgeTransport):
            transport.set_build_info_callback(self._on_bridge_build_changed)
            transport.set_bond_address(entry.data.get(CONF_BOND_ADDRESS))
            transport.set_identity_callback(self._on_bridge_identity)
            transport.set_pairing_callback(self._on_bridge_pairing)

        # Protocol selection — Condor (framed, push-based, HX742X+) when
        # its transport service is in the discovered set, Classic (direct
        # GATT-per-property) otherwise. The two protocols produce the
        # same ``coordinator.data`` shape through their respective
        # adapters, so entity code stays protocol-agnostic.
        discovered = {s.lower() for s in entry.data.get(CONF_SERVICES, [])}
        # An MQTT gateway only carries Condor port data.
        self._use_condor = (
            SVC_CONDOR.lower() in discovered or self._is_mqtt_gateway
        )
        # Counterfeit detection only applies to devices that actually expose a
        # brush-head NFC service (Classic ``SVC_BRUSHHEAD`` or Condor). Models
        # without it — e.g. the HX63xx Kids — never report a serial, so the
        # check would otherwise flag every brushing session as a fake.
        # On Condor the brush-head data comes from a port, not a service, and
        # not every handle enumerates it — the HX6600 has no BrushHead port at
        # all. Until a port list has been learned the service gate applies, so
        # an entry that has never connected behaves as it did before.
        self._has_brushhead = SVC_BRUSHHEAD.lower() in discovered or (
            self._use_condor
            and condor_serves_port(
                learned_condor_ports(entry.data),
                CONDOR_PORT_BRUSHHEAD,
                default=True,
            )
        )
        # A shrunken port set observed once, awaiting a second identical
        # observation before it is written. In-memory on purpose — see
        # _learn_condor_ports.
        self._pending_condor_ports: dict[str, list[str]] | None = None

        if self._use_condor:
            from .condor_protocol import CondorProtocol
            self._protocol = CondorProtocol(
                transport, link=getattr(transport, "link", None)
            )
            # The pressure summary is kept beside each session only by a
            # handle with a pressure sensor.
            self._protocol.pressure_records = condor_serves_port(
                learned_condor_ports(entry.data), CONDOR_PORT_SENSORDATA,
                default=True,
            )
        else:
            from .classic_protocol import ClassicProtocol
            self._protocol = ClassicProtocol(transport)

        # Read options
        options = entry.options
        self._poll_chars = list(POLL_READ_CHARS)
        self._live_chars = list(LIVE_READ_CHARS)
        self._notify_chars = list(NOTIFICATION_CHARS)

        # Filter by service availability (from setup discovery)
        services = {s.lower() for s in entry.data.get(CONF_SERVICES, [])}
        for char, svc in CHAR_SERVICE_MAP.items():
            if svc.lower() not in services:
                if char in self._poll_chars:
                    self._poll_chars.remove(char)
                if char in self._live_chars:
                    self._live_chars.remove(char)
                if char in self._notify_chars:
                    self._notify_chars.remove(char)

        # Remove 0x4022 for models without mode write — they use 0x4080 for mode
        model = entry.data.get("model") or ""
        # The protocol needs the model family to pick the right brushing-mode
        # decode table (0x4022 mode-id on HX9996/HX999X vs 0x4080 sequential
        # index elsewhere); the firmware model-number is stable for a paired
        # device.
        self._apply_model(model)
        if not supports_mode_write(model):
            for charlist in (self._poll_chars, self._live_chars, self._notify_chars):
                if CHAR_AVAILABLE_ROUTINE_IDS in charlist:
                    charlist.remove(CHAR_AVAILABLE_ROUTINE_IDS)

        # Kids devices (HX63xx) have fewer chars within available services
        if model.upper().startswith("HX63"):
            for char in (CHAR_AVAILABLE_ROUTINE_IDS, CHAR_BRUSHING_STATE):
                if char in self._poll_chars:
                    self._poll_chars.remove(char)
                if char in self._live_chars:
                    self._live_chars.remove(char)
                if char in self._notify_chars:
                    self._notify_chars.remove(char)
            # Session ID exists but doesn't support notify on Kids firmware
            if CHAR_SESSION_ID in self._notify_chars:
                self._notify_chars.remove(CHAR_SESSION_ID)

        self._connection_lock = asyncio.Lock()
        self._live_task: asyncio.Task | None = None
        self._live_setup_done = False
        # transport.disconnect_count as of the last live setup — a later
        # mismatch means a disconnect/reconnect happened that the monitor
        # loop never observed (see the connected wait loop).
        self._setup_disconnect_count = 0
        # The values that hardly ever change: read once after a start, over as
        # many connects as it takes.
        self._full_read_done = False
        self._device_details_read: set[str] = set()
        self._device_details_tries: dict[str, int] = {}
        self._device_details_task: asyncio.Task | None = None
        self._last_adapter_type: str | None = None
        # Consecutive failures to encrypt a Condor link through a stock
        # Bluetooth proxy (#52) — raises the repair issue.
        self._proxy_encrypt_failures = 0
        self._unsub_adv_debug = None
        self._dbus_bus: MessageBus | None = None
        self._counterfeit_timer_task: asyncio.Task | None = None
        self._session_task: asyncio.Task | None = None
        self._backfill_task: asyncio.Task | None = None
        # While stored sessions are fetched: how many of how many, and since
        # when. None otherwise.
        self.sync_progress: dict[str, Any] | None = None
        self.history = SessionHistory(hass, entry.entry_id)
        # Sessions whose time could not be established, and how often
        # that has been tried. Deliberately not persisted: a restart is
        # as good a moment as any to try the handle again.
        self._place_attempts: dict[int | None, int] = {}
        # Sessions filed without their pressure reading, and how often it
        # has been asked for since. Not persisted, for the same reason.
        self._pressure_attempts: dict[int | None, int] = {}
        # Sessions whose recording was asked for on this link and did not
        # come. Asked again on the next connect, not straight away: right
        # after a session the answer would be the same.
        self._pressure_tried_on_link: set[int | None] = set()
        # Sessions already counted as unanswered on this link: the fetch at
        # connect and the backfill may both ask for the same one.
        self._unanswered_on_link: set[int] = set()
        # While a stored record is being fetched, the handle's storage
        # counters describe the kind of record selected rather than the
        # sessions, and are not taken as readings.
        self._storage_fetch_active = False
        self._storage_fetch_until = 0.0
        # Highest brushing time seen in the running session. The handle
        # wipes the reading as it stops, so this is where the duration
        # of a session survives long enough to be written down.
        self._session_peak: int = 0
        self._stale_elapsed: int | None = None
        # The handle state still says running, but from a link since lost.
        self._run_from_last_link = False
        # Operations that share the link and would otherwise overlap: the
        # sensor stream going up or down, and a stored record being fetched.
        self._link_lock = asyncio.Lock()
        # The clock was due to be set while the motor ran: set once the
        # session is over.
        self._clock_deferred = False
        self._counterfeit_detected: bool = False
        self._counterfeit_cleanup_done: bool = False
        # HA >= 2026.5 exposes async_clear_advertisement_history — preferred over
        # the BlueZ D-Bus RSSI listener for waking on static-ADV devices.
        self._use_adv_clear = hasattr(
            ha_bluetooth, "async_clear_advertisement_history"
        )
        self._wake_event = asyncio.Event()
        # Wake REASON for _wake_event: True only when a real ADV/RSSI signal
        # arrived (_handle_wake). The disconnect callback sets the event too
        # (to nudge the poll loop), so the reconnect loop must not treat a
        # bare set event as "device is awake".
        self._adv_wake = False
        self._sensor_subscribed = False
        self._brushhead_read_pending = False
        # Set while the serial read on connect and its follow-up reads run;
        # see _probe_brushhead_after_connect.
        self._brushhead_probe_active = False
        self._brushhead_probe_task: asyncio.Task | None = None
        self._live_cb: Callable | None = None
        # Persists the last known device data across HA restarts — the brush
        # sleeps between sessions, so without this every entity would stay
        # empty until the next time it is used (mirrors what core's
        # bluetooth.passive_update_processor store does for passive devices).
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, _storage_key(entry.entry_id)
        )

        _LOGGER.debug(
            "Initializing coordinator for %s (transport: %s)",
            self.address,
            "ESP" if self._is_esp_bridge
            else "MQTT gateway" if self._is_mqtt_gateway
            else "Direct BLE",
        )
        # Event-driven: no polling. Connect on ADV/D-Bus (Direct BLE)
        # or ESP "ready" event (ESP bridge).
        super().__init__(
            hass,
            _LOGGER,
            name=f"Philips Sonicare {self.address}",
            update_interval=None,
        )

        # Initial empty dataset
        self.data = {
            "battery": None,
            "firmware": None,
            "hardware_revision": None,
            "software_revision": None,
            "model_number": None,
            "serial_number": None,
            "manufacturer_name": None,
            "available_mode_ids": None,
            "handle_state": "off",
            "handle_state_value": None,
            "brushing_mode": None,
            "brushing_mode_value": None,
            "brushing_state": None,
            "brushing_state_value": None,
            "intensity": None,
            "intensity_value": None,
            "brushing_time": None,
            "routine_length": None,
            "session_id": None,
            "latest_session_id": None,
            "session_count": None,
            "motor_runtime": None,
            "brushhead_lifetime_limit": None,
            "brushhead_lifetime_usage": None,
            "brushhead_wear_pct": None,
            "brushhead_sessions_left": None,
            "brushhead_serial": None,
            "brushhead_date": None,
            "brushhead_nfc_version": None,
            "brushhead_type": None,
            "brushhead_payload": None,
            "brushhead_ring_id": None,
            "error_persistent": None,
            "error_volatile": None,
            "pressure": None,
            "pressure_alarm": None,
            "pressure_state": None,
            "temperature": None,
            "handle_time": None,
            "last_seen": None,
            "brushhead_counterfeit": False,
        }

    # ------------------------------------------------------------------
    # Persisted device data
    # ------------------------------------------------------------------

    def _apply_model(self, model: str) -> None:
        """Settle everything that depends on which handle this is.

        Called again when the model arrives from a live read rather than
        from the config entry - a fresh pair has no model stored yet, and a
        handle left on the defaults would take the wrong path for the rest
        of its life.
        """
        self._protocol.model = model
        # How a stored record is fetched differs with the handle: selected
        # and notified, or selected and read.
        self._protocol.direct_session_read = uses_direct_session_read(model)
        if is_kids_model(model):
            # The bridge names a service on every read and write, so it has
            # to be told where this handle keeps its session characteristics.
            self.transport.char_service_overrides = dict(KIDS_CHAR_SERVICE_OVERRIDE)
            # The service filter dropped the characteristic that names the
            # newest session, because on every other handle it belongs to a
            # service this one does not have. It is readable here, so it
            # goes back into the read lists but not the notify list.
            for charlist in (self._poll_chars, self._live_chars):
                if CHAR_LATEST_SESSION_ID not in charlist:
                    charlist.append(CHAR_LATEST_SESSION_ID)

    async def async_load_stored_data(self) -> None:
        """Merge the persisted device data into the initial dataset.

        Called once during setup, before live monitoring starts, so the
        entities come up with the last known values instead of empty ones.
        Live reads overwrite these as soon as the brush is next seen.
        """
        await self.history.async_load()
        told = self.entry.data.get(CONF_BRUSHHEAD_CHANGED)
        if told and self.reckons_head_wear and self.history.head_changed_at is None:
            self.history.set_head_changed(
                dt_util.start_of_local_day(date.fromisoformat(told)))
        stored = await self._store.async_load()
        if not stored:
            return
        restored = {k: v for k, v in stored.items() if k not in UNPERSISTED_KEYS}
        last_seen = restored.get("last_seen")
        if isinstance(last_seen, str):
            try:
                restored["last_seen"] = datetime.fromisoformat(last_seen)
            except ValueError:
                restored.pop("last_seen")
        # A session record is only worth restoring if it can still be placed
        # in time. One written before the record carried a start cannot be,
        # and keeping it would be worse than dropping it: the reconnect below
        # leaves a record alone once its time is settled, so a shape that no
        # longer reads would sit there unreadable until somebody brushed
        # again. Dropped, the handle is simply asked afresh.
        # Same for one written when a session that could not be dated was
        # filed anyway: its start is the moment somebody happened to look,
        # which is a bound and not a time. Dropped rather than shown, and
        # the handle is asked for it again on the next connect.
        held = restored.get("last_session") or {}
        if not held.get("started_at") or held.get("time_source") == "collection":
            restored.pop("last_session", None)
        self.data = {**(self.data or {}), **restored}
        _LOGGER.debug(
            "Restored %d stored values for %s", len(restored), self.address
        )

    @callback
    def async_set_updated_data(self, data: dict[str, Any]) -> None:
        """Publish new data and schedule a debounced save to disk."""
        super().async_set_updated_data(data)
        self._store.async_delay_save(self._data_to_save, STORAGE_SAVE_DELAY)
        self._check_charge_keepalive()

    @callback
    def async_update_listeners(self) -> None:
        """Every change to the sessions ends here, so the reckoned wear does too."""
        self._reckon_head_wear()
        super().async_update_listeners()

    @property
    def reckons_head_wear(self) -> bool:
        """Whether the wear of the brush head comes from the sessions held."""
        return (getattr(self, "history", None) is not None
                and reckons_head_wear(self.entry.data))

    @callback
    def _reckon_head_wear(self) -> None:
        if not self.data or not self.reckons_head_wear:
            return
        usage = self.history.head_usage()
        if usage is None:
            return
        routine = self.data.get("routine_length") or 120
        self.data.update(
            brushhead_lifetime_limit=BRUSHHEAD_LIFETIME_S,
            brushhead_lifetime_usage=usage,
            brushhead_wear_pct=min(
                round(usage / BRUSHHEAD_LIFETIME_S * 100, 1), 100.0),
            brushhead_sessions_left=max(
                0, (BRUSHHEAD_LIFETIME_S - usage) // routine),
        )

    @callback
    def async_head_changed(self, at: datetime) -> None:
        """Count the wear of the brush head from ``at`` on."""
        self.history.set_head_changed(at)
        self.async_set_updated_data(self.data or {})

    @callback
    def _data_to_save(self) -> dict[str, Any]:
        """Serialize the persistable subset of ``self.data`` for storage."""
        data = self.data or {}
        out = {
            k: v
            for k, v in data.items()
            if not k.startswith("_") and k not in UNPERSISTED_KEYS
        }
        if isinstance(out.get("last_seen"), datetime):
            out["last_seen"] = out["last_seen"].isoformat()
        return out

    @property
    def supports_writes(self) -> bool:
        """True when the active protocol exposes mode / intensity / settings writes.

        Condor's ``PutProps`` lands in a later phase — until then the
        write-capable select and switch entities stay hidden so a user
        can't trigger a ``NotImplementedError`` from the UI.
        """
        return not self._use_condor

    async def async_start(self) -> None:
        """Start live monitoring. Call after setup is complete."""
        if not self._is_gateway:
            self._start_advertisement_callback()
            if not self._use_adv_clear:
                # Fallback for HA < 2026.5 without async_clear_advertisement_history.
                await self._start_dbus_rssi_listener()
        self._live_task = self.entry.async_create_background_task(
            self.hass, self._start_live_monitoring(), "philips_sonicare_monitoring"
        )

    def _handle_wake(self) -> None:
        """Handle device wake — set activity to initializing and trigger connect."""
        if not self.transport.is_connected and self.data:
            self.data["_connecting"] = True
            self.async_set_updated_data(self.data)
        self._adv_wake = True
        self._wake_event.set()

    def _consume_wake(self) -> None:
        """Consume a pending wake: event and wake-reason flag together.

        The two form one unit of state — clearing only one of them would
        desync the reconnect gate.
        """
        self._wake_event.clear()
        self._adv_wake = False

    @callback
    def _clear_adv_history(self) -> None:
        """Re-arm advertisement-based wake detection for static-ADV devices.

        habluetooth deduplicates identical advertisements (core#141662), so the
        registered advertisement callback stops firing after the first packet.
        Clearing the dedup history makes the next (identical) ADV reach the
        callback again. Called right before each ADV wait so every reconnect
        cycle re-opens the guard; no periodic timer needed.

        Replaces the BlueZ D-Bus RSSI listener on HA >= 2026.5. No-op on older
        HA, which uses _start_dbus_rssi_listener instead.
        """
        if self._use_adv_clear:
            ha_bluetooth.async_clear_advertisement_history(self.hass, self.address)

    def _start_advertisement_callback(self) -> None:
        """Register HA bluetooth callback for advertisement detection.

        Note: habluetooth filters identical advertisements, so this only fires
        when advertisement DATA changes (manufacturer_data, service_data,
        service_uuids, or name). For devices like the Sonicare that send
        static data, _clear_adv_history re-arms it before each ADV wait (or the
        D-Bus RSSI listener provides the fallback on HA < 2026.5).

        Only the fallback for a core without the per-packet callback: the
        wake normally comes from the packets themselves, see
        _start_packet_callback.
        """
        if self._start_packet_callback():
            return

        @callback
        def _advertisement_callback(service_info, change):
            # Ignore stale/cached history data (fires on registration, and on
            # BlueZ RSSI-invalidation events for cached devices). Such an
            # event still re-populated habluetooth's dedup history, spending
            # the one-shot _clear_adv_history arm — re-open the guard, or the
            # next real (identical-payload) ADV would be deduplicated away
            # and this callback would never fire again.
            if service_info.rssi is not None and service_info.rssi <= -127:
                _LOGGER.debug("%s: ADV ignored (stale RSSI %s) — re-arming dedup guard", service_info.address, service_info.rssi)
                self._clear_adv_history()
                return
            if not self.transport.is_connected:
                _LOGGER.info(
                    "Wake via ADV: %s | RSSI: %s dBm",
                    service_info.address,
                    service_info.rssi,
                )
            else:
                _LOGGER.debug(
                    "ADV while connected: %s | RSSI: %s dBm",
                    service_info.address,
                    service_info.rssi,
                )
            self._handle_wake()

        self._unsub_adv_debug = async_register_callback(
            self.hass,
            _advertisement_callback,
            BluetoothCallbackMatcher(address=self.address),
            BluetoothScanningMode.ACTIVE,
        )

    def _start_packet_callback(self) -> bool:
        """Wake on the packets of a scanner the brush can connect through.

        HA's callback delivers one advertisement per change, from whichever
        scanner the manager prefers. With hci1 fixed, a packet heard by a
        stronger hci0 would start a connect through an adapter that does
        not hear the brush. And when the preferred scanner is one that
        cannot connect (a listen-only proxy), the copy a connectable
        adapter receives is stored without a callback, and every later
        packet of the static payload is deduplicated: the brush is awake
        and in range, and the wake never comes.

        habluetooth's per-packet callback reports every scanner, so the
        wake can be limited to the fixed one, or without a fixed adapter
        to those that can connect. It is not deduplicated either, so no
        history clearing is needed. Returns False (fall back to HA's
        callback) on a core without the per-packet callback.
        """
        fixed = self.entry.options.get(CONF_BLUETOOTH_ADAPTER)
        if fixed == BLUETOOTH_ADAPTER_AUTO:
            fixed = None
        listen_only: set[str] = set()  # scanners already named in the log

        @callback
        def _on_packet(service_info) -> None:
            if service_info.rssi is not None and service_info.rssi <= -127:
                return
            if not fixed and not service_info.connectable:
                # A scanner that only listens is no path to the brush:
                # waking on it would start a connect no adapter can carry.
                if service_info.source not in listen_only:
                    listen_only.add(service_info.source)
                    _LOGGER.debug(
                        "%s: ADV via %s ignored (that scanner cannot connect)",
                        service_info.address, service_info.source,
                    )
                return
            if self._wake_event.is_set() and self._adv_wake:
                return  # wake already pending; packets come several a second
            if not self.transport.is_connected:
                _LOGGER.info(
                    "Wake via ADV on %s: %s | RSSI: %s dBm",
                    fixed or service_info.source,
                    service_info.address, service_info.rssi,
                )
            # This runs before the manager stores the packet. The connect
            # starts only when the monitor loop resumes, and by then the
            # packet is in the connectable history the device is taken from.
            self._handle_wake()

        try:
            self._unsub_adv_debug = register_advertisements(
                self.address, fixed, _on_packet
            )
        except LookupError as err:
            _LOGGER.debug(
                "%s: no per-packet advertisement callback (%s) — waking on "
                "%s", self.address, err,
                "any adapter" if fixed else "HA's advertisement callback",
            )
            return False
        return True

    async def _start_dbus_rssi_listener(self) -> None:
        """Listen for BlueZ D-Bus RSSI changes to detect device advertisements.

        habluetooth deduplicates advertisements with identical data
        (home-assistant/core#141662). Devices like the Sonicare that send
        unchanged ADV content never trigger HA callbacks after first discovery.

        RSSI changes with every advertisement packet due to signal fluctuation,
        so BlueZ emits PropertiesChanged even when the ADV payload is identical.
        This listener catches those RSSI updates as a wake signal.
        """
        if not HAS_DBUS_FAST:
            _LOGGER.debug("dbus-fast not available — D-Bus RSSI listener disabled")
            return

        try:
            self._dbus_bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        except Exception as err:
            _LOGGER.warning("D-Bus not available for RSSI wake detection: %s", err)
            return

        # One device object per adapter: listen on all of them, or only on
        # the fixed adapter's — an RSSI wake from an adapter the entry
        # never connects through would only start a doomed connect.
        from .dbus_pairing import _device_paths_on_adapters, _find_device_paths
        fixed = self.entry.options.get(CONF_BLUETOOTH_ADAPTER)
        if fixed == BLUETOOTH_ADAPTER_AUTO:
            fixed = None
        try:
            # Constructed paths cover adapters that have not heard the brush
            # yet; the ones found by Address cover an object whose path still
            # carries an older (rotating) address.
            device_paths = set(await _device_paths_on_adapters(
                self._dbus_bus, self.address, fixed
            )) | set(await _find_device_paths(
                self._dbus_bus, self.address, fixed
            ))
        except Exception as err:  # noqa: BLE001 — wake signal is optional
            _LOGGER.debug("D-Bus RSSI listener: adapter lookup failed: %s", err)
            device_paths = set()
        if not device_paths and fixed is None:
            # No adapter registered yet (e.g. during adapter recovery):
            # listen where the default adapter will put the device.
            mac_path = self.address.upper().replace(":", "_")
            device_paths = {f"/org/bluez/hci0/dev_{mac_path}"}
            _LOGGER.debug(
                "No BlueZ adapter found, using default path: %s", device_paths
            )
        if not device_paths:
            _LOGGER.debug(
                "No local adapter to listen on — D-Bus RSSI listener disabled"
            )
            return

        def _on_message(msg: Message) -> None:
            if msg.message_type != MessageType.SIGNAL:
                return
            if msg.member != "PropertiesChanged":
                return
            if msg.path not in device_paths:
                return
            body = msg.body
            if len(body) >= 2 and "RSSI" in body[1]:
                rssi = body[1]["RSSI"].value
                if not self.transport.is_connected:
                    _LOGGER.info("Wake via D-Bus RSSI: %s from %s", rssi, self.address)
                else:
                    _LOGGER.debug("D-Bus RSSI while connected: %s from %s", rssi, self.address)
                self._handle_wake()

        self._dbus_bus.add_message_handler(_on_message)

        for device_path in sorted(device_paths):
            await self._dbus_bus.call(Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="AddMatch",
                signature="s",
                body=[
                    f"type='signal',"
                    f"interface='org.freedesktop.DBus.Properties',"
                    f"member='PropertiesChanged',"
                    f"path='{device_path}'"
                ],
            ))

        _LOGGER.info(
            "D-Bus RSSI listener active for %s (%s)",
            self.address, ", ".join(sorted(device_paths)),
        )

    # ------------------------------------------------------------------
    # Called automatically by the coordinator (polling — ESP bridge only)
    # ------------------------------------------------------------------
    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data via polling (ESP bridge) or return cached data (Direct BLE)."""

        # No polling — all data comes from live monitoring
        return self.data or {}

    # ------------------------------------------------------------------
    # Shared processing for poll + live
    # ------------------------------------------------------------------
    def _process_results(self, results: dict[str, bytes | None]) -> dict[str, Any]:
        """Classic path: decode GATT bytes then apply shared post-processing.

        Wire-format decoding lives in :meth:`ClassicProtocol.parse_results`;
        the Condor path produces the same parsed shape through its own
        adapter, so both call into :meth:`_apply_parsed` for the shared
        bookkeeping.
        """
        if not any(v is not None for v in results.values()):
            return self.data
        if raw := results.get(CHAR_BRUSHHEAD_SERIAL):
            self._note_head_on_link(self._serial_text(raw) if any(raw) else None)
        parsed = self._protocol.parse_results(results)
        return self._apply_parsed(parsed)

    def _apply_parsed(
        self, parsed: dict[str, Any], counters_checked: bool = False
    ) -> dict[str, Any]:
        """Merge a parsed partial dict into ``self.data`` with side-effects.

        Layers on top of the raw merge: sensor-stream gating for Classic
        (keyed off ``brushing_state``), brush-head wear derivation,
        last-seen bookkeeping, and device-registry sync on model/firmware
        changes. Callers pass the output back through
        :meth:`async_set_updated_data` once they've confirmed a state
        transition is worth publishing.
        """
        if not counters_checked and self._storage_counters_unreliable() and (
            "session_count" in parsed or "latest_session_id" in parsed
        ):
            # Mid-fetch, these count the selected kind of record rather than
            # the sessions. Taken as readings they would drop the session
            # counter and send the newest session id somewhere it never was.
            parsed = {k: v for k, v in parsed.items()
                      if k not in ("session_count", "latest_session_id")}
        if self._use_condor and (serial := parsed.get("brushhead_serial")):
            self._note_head_on_link(serial)
            # Reported together with the serial, so of the same head.
            self._note_usage_on_link(parsed.get("brushhead_lifetime_usage"))
        elif HEAD_UNREAD in parsed:
            self._note_head_on_link(None)
        parsed = {k: v for k, v in parsed.items() if k != HEAD_UNREAD}
        old = self.data or {}
        new_data = old.copy()
        new_data.update(parsed)
        self._track_session(old, new_data)
        self._take_last_second(new_data, parsed)

        # Condor RoutineStatus.Mode is a position into the device's static
        # RoutineIDs list, not a routine id — resolve it against the list we
        # learned from the Sonicare port (persisted in new_data). Translate
        # only a freshly-arrived position from ``parsed`` so we never re-index
        # an already-resolved routine id on a later delta.
        if self._use_condor and "brushing_mode_value" in parsed:
            resolved = resolve_brushing_mode(
                new_data.get("routine_ids"),
                parsed["brushing_mode_value"],
                self.entry.data.get("model") or new_data.get("model_number"),
            )
            if resolved is not None:
                new_data["brushing_mode_value"], new_data["brushing_mode"] = resolved

        # Sensor stream gates on brushing_state for both protocols. Classic
        # toggles the CCCD subscribe on the sensor char; Condor toggles the
        # enable register plus a Subscribe on the ``SensorData.b`` port — both
        # behind the same session gate via ``start_sensor_stream``.
        if "brushing_state" in parsed:
            old_state = old.get("brushing_state")
            new_state = parsed["brushing_state"]
            if new_state != old_state:
                if new_state == "on":
                    # The readings held are the last session's. Shown until
                    # the first sensor frame, they would raise its pressure
                    # alert again.
                    for key in ("pressure", "pressure_alarm", "pressure_state"):
                        if key not in parsed:
                            new_data[key] = None
                self._sensor_wanted = new_state == "on"
                if new_state == "on" and not self._sensor_subscribed:
                    self.hass.async_create_task(self._subscribe_sensor_data())
                elif old_state == "on":
                    # The sensor teardown belongs to the session ending and
                    # to nothing else - it must happen whatever the handle
                    # is, and whether or not a record is being fetched.
                    if self._sensor_subscribed:
                        self.hass.async_create_task(self._unsubscribe_sensor_data())
                    self._file_observed_session(new_data)
                    self._start_session_end_task(ended_at=datetime.now(timezone.utc))

        # Counterfeit brush head detection
        self._update_counterfeit(old, new_data)

        # The handle's own record of the session that just finished, and of
        # any it ran while nobody was connected.
        self._update_stored_session(old, new_data, parsed)

        if ("latest_session_id" in parsed and "session_count" not in parsed
                and parsed["latest_session_id"] != old.get("latest_session_id")):
            self._request_session_count()

        # Derived: brush head wear percentage
        limit = new_data.get("brushhead_lifetime_limit")
        usage = new_data.get("brushhead_lifetime_usage")
        if limit and usage is not None and limit > 0:
            new_data["brushhead_wear_pct"] = min(round(usage / limit * 100, 1), 100.0)
            # Estimated sessions left on the head: remaining lifetime seconds
            # divided by the handle's routine length (120 s when unknown).
            routine = new_data.get("routine_length") or 120
            new_data["brushhead_sessions_left"] = max(0, (limit - usage) // routine)
        elif limit == 0:
            # A head always carries a lifetime limit; 0 is a bare handle (or a
            # read that came before the handle scanned the tag). Nothing to
            # derive from it, whatever serial is still held.
            new_data["brushhead_wear_pct"] = None
            new_data["brushhead_sessions_left"] = None
        elif usage == 0 and self._is_valid_serial(
            new_data.get("brushhead_serial")
        ):
            # usage 0 only means "brand-new head" while a head is actually
            # attached (valid serial); a bare handle reports usage 0 too.
            new_data["brushhead_wear_pct"] = 0.0

        # A bare handle answers the type characteristic with 0x00, which is
        # also the Clean family code. A genuine Clean-family head always
        # carries a readable chip, so type 0 without a valid serial is an
        # empty reading, not a head. Other type codes stay untouched.
        if new_data.get("brushhead_type") == "adaptive_clean" and (
            limit == 0 or not self._is_valid_serial(new_data.get("brushhead_serial"))
        ):
            new_data["brushhead_type"] = None

        # Change detection: only update last_seen when data actually changed
        # or every 30s as heartbeat for availability tracking
        changed = any(
            new_data.get(k) != old.get(k)
            for k in new_data
            if k != "last_seen"
        )

        now = datetime.now(timezone.utc)
        last = old.get("last_seen")
        if changed or last is None or (now - last).total_seconds() >= 30:
            new_data["last_seen"] = now
        else:
            new_data["last_seen"] = last

        # Device registry: only update when identity data actually changed
        model = new_data.get("model_number")
        firmware = new_data.get("firmware")
        serial = new_data.get("serial_number")
        hardware = new_data.get("hardware_revision")
        # Keep the protocol's mode-decode table in sync if we learn the model
        # from a live read (covers fresh pairs whose entry had no model yet).
        if model and not self._use_condor and self._protocol.model != model:
            self._apply_model(model)
        # A pairing that could not read the model stores an empty one, and the
        # model-gated platforms (mode/intensity selects) then never set up.
        # Store the live-read model once and reload so they appear.
        if model and not self.entry.data.get("model"):
            _LOGGER.info(
                "%s: storing model %s read from the device; reloading the entry",
                self.address, model,
            )
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, "model": model}
            )
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)
        if changed and (model or firmware or serial or hardware):
            dev_reg = dr.async_get(self.hass)
            device = async_get_own_device(
                dev_reg, self.address, self.entry.entry_id
            )
            if device:
                # A partial read has none: then the one the entry was set up
                # with, which a card tells a Sonicare for Kids by.
                resolved_model = (model or self.entry.data.get("model")
                                  or "Philips Sonicare")
                updates: dict[str, str] = {}
                if device.model != resolved_model:
                    updates["model"] = resolved_model
                # Only ever fill a field we actually read — a partial read
                # must not wipe what an earlier one established.
                if firmware and device.sw_version != firmware:
                    updates["sw_version"] = firmware
                if _has_reported_value(serial):
                    if device.serial_number != serial:
                        updates["serial_number"] = serial
                elif device.serial_number and not _has_reported_value(
                    device.serial_number
                ):
                    # An earlier version wrote a padding-only answer through;
                    # clear it so the page stops showing a blank value.
                    updates["serial_number"] = None
                if _has_reported_value(hardware) and device.hw_version != hardware:
                    updates["hw_version"] = hardware
                if updates:
                    dev_reg.async_update_device(device.id, **updates)

        return new_data

    # ------------------------------------------------------------------
    # Counterfeit brush head detection
    # ------------------------------------------------------------------

    def _is_valid_serial(self, serial: str | None) -> bool:
        """True when the serial represents a successfully-read NFC chip.

        An all-zero serial means no chip was read — either no head is
        attached or the head carries no readable chip. Its byte length
        varies per model (7 or 8 bytes), so match the pattern, not a
        fixed string.
        """
        return serial is not None and any(c not in "0:" for c in serial)

    def _looks_counterfeit(self, data: dict) -> bool:
        """True when the serial indicates no valid NFC chip was read.

        Type is intentionally not checked — non-genuine heads sometimes
        report a plausible-looking type byte even without a valid serial.
        """
        return not self._is_valid_serial(data.get("brushhead_serial"))

    def _update_counterfeit(self, old: dict, new_data: dict) -> None:
        """Manage the counterfeit detection timer and issue state."""
        # Honour the user's "warn about counterfeit brush head" preference as a
        # real off switch: when disabled, turn the whole feature off (sensor
        # stays False, timer cancelled, any issue cleared) — not just the repair.
        if not self.entry.options.get(CONF_WARN_COUNTERFEIT, DEFAULT_WARN_COUNTERFEIT):
            self._cancel_counterfeit_timer()
            if self._counterfeit_detected or not self._counterfeit_cleanup_done:
                self._clear_counterfeit_issue()
            self._counterfeit_detected = False
            self._counterfeit_cleanup_done = True
            new_data["brushhead_counterfeit"] = False
            return

        # Devices without a brush-head NFC service (e.g. HX63xx Kids) never
        # report a serial — skip detection entirely so we don't flag every
        # session. Drop any issue an earlier build may have raised, once.
        if not self._has_brushhead:
            if not self._counterfeit_cleanup_done:
                self._counterfeit_cleanup_done = True
                self._clear_counterfeit_issue()
            new_data["brushhead_counterfeit"] = False
            return

        serial = new_data.get("brushhead_serial")

        # Valid serial arrived — cancel timer and clear the alert. The issue
        # persists in the registry across restarts while _counterfeit_detected
        # resets to False, so clear once at startup too (cleanup flag) to drop
        # a stale warning, without spamming async_delete_issue every notify.
        if self._is_valid_serial(serial):
            self._cancel_counterfeit_timer()
            if self._counterfeit_detected or not self._counterfeit_cleanup_done:
                self._clear_counterfeit_issue()
            self._counterfeit_detected = False
            self._counterfeit_cleanup_done = True
            new_data["brushhead_counterfeit"] = False
            return

        # Propagate currently-detected state into the new snapshot
        new_data["brushhead_counterfeit"] = self._counterfeit_detected

        # Only run detection while the serial looks suspect (no valid NFC read)
        if not self._looks_counterfeit(new_data):
            self._cancel_counterfeit_timer()
            return

        brushing_now = (
            new_data.get("brushing_state") == "on"
            or new_data.get("handle_state_value") == 2
        )
        old_brushing = (
            old.get("brushing_state") == "on"
            or old.get("handle_state_value") == 2
        )

        if not self._head_serial_asked:
            # Not known on this link yet. The connect setup comes back here
            # once the serial was read.
            return

        if (
            not self._use_condor
            and self.transport.has_characteristic(CHAR_BRUSHHEAD_SERIAL) is False
        ):
            # Nothing to read the serial from says nothing about the head.
            self._cancel_counterfeit_timer()
            return

        if brushing_now and not old_brushing:
            # Brushing just started — begin 30 s countdown
            self._start_counterfeit_timer()
        elif not brushing_now and old_brushing:
            # Brushing stopped before the timer fired — cancel without alerting
            self._cancel_counterfeit_timer()
        elif brushing_now and self._counterfeit_timer_task is None and not self._counterfeit_detected:
            # Already brushing when we (re)connected — start timer if not running
            self._start_counterfeit_timer()

    # ── Stored sessions ─────────────────────────────────────────────────────
    # The handle keeps a record of every session it has run. Reading the one
    # that just finished turns the session summary into what the handle
    # concluded rather than what happened to be overheard: the timer is wiped
    # the instant a session ends, so a live reading that arrives a moment too
    # late reads zero, and one that never arrives leaves nothing at all.

    def _track_session(self, old: dict[str, Any], new_data: dict[str, Any]) -> None:
        """Keep the running session's highest brushing time.

        The reading is wiped as the handle stops - on the same handle, in the
        same instant the state says the session is over - so by the time a
        session end is noticed the timer often reads zero. The peak is the
        only place the duration survives, and it has to be kept while the
        session runs rather than read at the end.

        Reset on both starts, because both are real: a handle reporting
        ``brushing_state`` announces the session, and a Sonicare for Kids
        only changes handle state. Two sessions can follow each other within
        a second, and a peak carried across would report the first one's
        duration for the second.
        """
        started = (
            (new_data.get("brushing_state") == "on" != old.get("brushing_state"))
            or (new_data.get("handle_state_value") == HANDLE_STATE_RUNNING
                != old.get("handle_state_value"))
        )
        elapsed = new_data.get("brushing_time")
        self._follow_run(old, new_data)
        if started:
            self._session_peak = 0
            # A handle that keeps the timer standing after a session resets
            # it only a moment after the next one starts: a touch-up begun
            # seconds later still reads the previous session's 160 on its
            # first update, and that would be filed as its duration. A reading
            # unchanged across the start is the old session's, until it moves.
            before = old.get("brushing_time")
            self._stale_elapsed = (
                elapsed if isinstance(elapsed, int) and elapsed > 0
                and elapsed == before else None
            )
        stale = getattr(self, "_stale_elapsed", None)
        if stale is not None:
            if elapsed == stale:
                return
            self._stale_elapsed = None
        if isinstance(elapsed, int) and elapsed > self._session_peak:
            self._session_peak = elapsed

    # ── The head a session was watched with ─────────────────────────────────
    # A handle keeps a session stopped early open for half a minute, and files
    # it without a head when that is taken off meanwhile. The serial read live
    # can stand in, but only one read on this link: the one shown may be held
    # from before, and of a head since swapped.
    _head_on_link: str | None = None
    # How long that head had been used, where read after its serial.
    _usage_on_link: int | None = None
    # The run under way, or the last one: its number, whether it goes on (a
    # pause belongs to it), its head, and whether that stayed the same.
    _run_number = 0
    _run_open = False
    _run_head: str | None = None
    _run_head_kept = True
    # Of a run that may go on from the last one: the time that one stopped at.
    _run_resumed_at: int | None = None
    # Not across links: what happened in between was not seen.
    _run_may_resume = False
    # The runs watched to their end whose record is still to come.
    _watched_runs: tuple[dict[str, Any], ...] = ()

    WATCHED_RUNS_KEPT = 20
    # How far the watched account of a session may be from its record.
    WATCHED_START_SLACK_S = 120
    WATCHED_DURATION_SLACK_S = 3

    def _note_head_on_link(self, serial: str | None) -> None:
        """Take in the head serial as the handle gave it; None for zeros."""
        before, self._head_on_link = self._head_on_link, serial
        if serial != before:
            self._usage_on_link = None
        if not self._run_open:
            return
        if serial is None:
            # Zeros with no serial before them: not scanned yet.
            if before is not None:
                self._run_head_kept = False
        elif self._run_head is None:
            self._run_head = serial
        elif serial != self._run_head:
            self._run_head_kept = False

    def _note_usage_on_link(self, usage: int | None) -> None:
        """Take in how long the head on the link had been used.

        A handle counts a session in as it stops, so a reading from after the
        stop is the better one for the run that just ended.
        """
        if not usage or self._head_on_link is None:
            return
        self._usage_on_link = usage
        if not self._run_open:
            self._watched_runs = tuple(
                {**w, "usage": usage}
                if w["run"] == self._run_number and w["serial"] == self._head_on_link
                else w for w in self._watched_runs)

    def _forget_link_head(self) -> None:
        """A new link: neither the head nor the run of the last one."""
        self._head_on_link = None
        self._usage_on_link = None
        self._run_open = False
        self._run_may_resume = False
        self._run_resumed_at = None

    def _follow_run(self, old: dict[str, Any], data: dict[str, Any]) -> None:
        """Note where a run begins and ends.

        A Condor handle reports a pause as standby, as it does the end. Where
        the time still stands, the next run may be the same session going on;
        that shows when the time counts on instead of starting over.
        """
        state = data.get("brushing_state")
        running = (state in ("on", "pause") if state is not None
                   else data.get("handle_state_value") == HANDLE_STATE_RUNNING)
        elapsed = data.get("brushing_time") or 0
        if running and not self._run_open:
            stood = old.get("brushing_time") or 0
            if self._run_may_resume and 0 < stood <= elapsed:
                # Start and time may come in one update, the time further on.
                self._run_resumed_at = stood if elapsed == stood else None
                if self._head_on_link != self._run_head:
                    self._run_head_kept = False
            else:
                self._begin_run()
        elif running and self._run_resumed_at is not None:
            if elapsed < self._run_resumed_at:
                self._begin_run()
            elif elapsed > self._run_resumed_at:
                self._run_resumed_at = None
        self._run_open = running

    def _begin_run(self) -> None:
        self._run_number += 1
        self._run_head = self._head_on_link
        self._run_head_kept = True
        self._run_resumed_at = None
        self._run_may_resume = True

    def _note_watched_run(self, duration: int, started: datetime,
                          previous_id: int | None) -> None:
        """Keep the head of a run that just stopped until its record is had.

        One without a sure head is kept too, so that its record is not taken
        for that of the run next to it. Resumed after a pause, a run stops
        again: the last account of it counts.
        """
        others = [w for w in self._watched_runs if w["run"] != self._run_number]
        self._watched_runs = (*others, {
            "run": self._run_number,
            "serial": self._run_head if self._run_head_kept else None,
            "usage": self._usage_on_link if self._run_head_kept else None,
            "duration": duration,
            "started": started,
            "previous_id": previous_id,
        })[-self.WATCHED_RUNS_KEPT:]

    def _watched_head(self, sid: int) -> StoredHead | None:
        """The head a stored session was watched with, where that is certain."""
        session = self.history.sessions.get(sid) or {}
        if not session.get("started_at") or not session.get("duration"):
            return None
        started = datetime.fromisoformat(session["started_at"])
        fitting = [
            w for w in self._watched_runs
            if abs((w["started"] - started).total_seconds()) <= self.WATCHED_START_SLACK_S
            and abs(w["duration"] - session["duration"]) <= self.WATCHED_DURATION_SLACK_S
            and (w["previous_id"] is None or sid > w["previous_id"])
        ]
        # Accounted for by this record, whatever it says.
        if len(fitting) == 1:
            self._watched_runs = tuple(
                w for w in self._watched_runs if w is not fitting[0])
        serials = {w["serial"] for w in fitting}
        if len(serials) != 1 or (serial := serials.pop()) is None:
            return None
        # The most counts as the wear of a head, so one too high would stay.
        return StoredHead(
            serial, min((w["usage"] for w in fitting if w["usage"]), default=None), None)

    def _file_observed_session(self, new_data: dict[str, Any]) -> None:
        """Write down the session that just ended, from what was watched.

        The handle keeps its own record and that one is better - it is what
        the device concluded - but it is not there yet, and on some handles
        it will not be for a while: one files it only as it switches off,
        and a Sonicare for Kids not until something connects to it again.
        Until then this is the only account of the session there is, and the
        alternative is a reading that still describes the session before it.

        Deliberately no session number. The handle reports one a moment
        *after* the session ends, so whatever is on hand here belongs to an
        earlier session - and a number invented by counting up would collide
        with the one the handle later assigns. Absent, and ``source`` says
        which kind of record this is instead.

        Written into the dict being built rather than published: this runs
        inside the update cycle, and the merge that follows would overwrite
        anything set behind its back.
        """
        if self._use_condor and not self.keeps_history:
            # A Condor handle has a last session only where its history is
            # kept; a Condor handle files its record as it switches off.
            return
        duration = self._session_peak
        if not duration:
            # Nothing was watched - a session already running at connect, or
            # one whose readings never arrived. There is nothing to write
            # down, and the handle is being asked anyway.
            return
        now = datetime.now(timezone.utc)
        held = new_data.get("last_session") or {}
        new_data["last_session"] = {
            "session_id": None,
            # The last number the handle filed, carried forward: with no
            # number of its own, that is what says whether an answer the
            # handle gives later is this session or the one before it.
            # Persisted with the record, so a restart does not lose it.
            "previous_id": (held.get("session_id")
                            if held.get("session_id") is not None
                            else held.get("previous_id")),
            "duration": duration,
            "routine_length": new_data.get("routine_length"),
            "brushing_mode": new_data.get("brushing_mode"),
            "intensity": new_data.get("intensity"),
            "started_at": (now - timedelta(seconds=duration)).isoformat(),
            # Watched from the inside, so the time needs no reconstruction.
            "time_source": "session_end",
            # No counterpart to borrow: the other integration's values for a
            # session it added up itself name the way the readings reached
            # it, and there is only one way here. What matters to a reader
            # is the distinction from `retained_session`.
            "source": "observed",
            "superseded": False,
        }
        self._note_watched_run(
            duration, now - timedelta(seconds=duration),
            new_data["last_session"]["previous_id"])
        self._session_peak = 0
        self._just_filed = (time.monotonic(), now, duration)
        _LOGGER.debug(
            "%s: observed session filed (%ds), awaiting the handle's own record",
            self.address, duration,
        )

    # The observed session filed last: when (monotonic and wall clock) and how
    # long it was. None once a new one has started.
    _just_filed: tuple[float, datetime, int] | None = None
    # How long after the end a reading of the timer still belongs to it.
    LAST_SECOND_GRACE_S = 2.0

    def _take_last_second(
        self, new_data: dict[str, Any], parsed: dict[str, Any]
    ) -> None:
        """Correct the session just filed when its last second comes late.

        A handle that runs its routine to the end reports the end first and
        the last second some 30 ms after it, so a full two minutes was written
        down as 1:59 until the handle's own record arrived.
        """
        if self._just_filed is None:
            return
        filed_at, ended, duration = self._just_filed
        state = new_data.get("brushing_state")
        # The handle state lags behind: it may still say running here.
        running = (state == "on" if state is not None
                   else new_data.get("handle_state_value") == HANDLE_STATE_RUNNING)
        if running or time.monotonic() - filed_at > self.LAST_SECOND_GRACE_S:
            self._just_filed = None
            return
        elapsed = parsed.get("brushing_time")
        held = new_data.get("last_session") or {}
        if (not isinstance(elapsed, int) or elapsed <= duration
                or held.get("source") != "observed"):
            return
        started = ended - timedelta(seconds=elapsed)
        new_data["last_session"] = {
            **held, "duration": elapsed, "started_at": started.isoformat()}
        self._note_watched_run(elapsed, started, held.get("previous_id"))
        self._just_filed = (filed_at, ended, elapsed)
        self._session_peak = 0
        _LOGGER.debug("%s: observed session corrected to %ds, its last second "
                      "came after the end", self.address, elapsed)

    def _update_stored_session(
        self, old: dict[str, Any], new_data: dict[str, Any], parsed: dict[str, Any]
    ) -> None:
        """Fetch the stored record when the handle has one we do not.

        Runs off ``latest_session_id``, which the handle reports on connect
        and updates when a session ends. Comparing it against the record we
        already hold covers both cases in one condition: the session that has
        just finished, and the ones it ran while nobody was connected.
        """
        if self._use_condor:
            return

        # Whether the handle state held so far was carried over from a link
        # since lost; a state reported on this one settles it.
        carried_over = False
        if "handle_state_value" in parsed:
            carried_over = getattr(self, "_run_from_last_link", False)
            self._run_from_last_link = False

        # Handles that report no brushing state of their own still change
        # handle state when the motor stops, and that is the only signal a
        # Sonicare for Kids gives.
        #
        # Tested on the value, not on the key: the data dict is seeded with
        # every field a handle might report, so `brushing_state` is present
        # from the first update whether or not anything ever fills it. Asked
        # the other way round this never fired, and the Kids handle only ever
        # got its record on the next connect - which read as something the
        # handle did rather than something never asked of it.
        if new_data.get("brushing_state") is None and "handle_state_value" in parsed:
            if (old.get("handle_state_value") == HANDLE_STATE_RUNNING
                    and new_data.get("handle_state_value") != HANDLE_STATE_RUNNING):
                if carried_over:
                    # The session ended while nobody was connected, at a time
                    # nobody saw. Written down from here it would end now;
                    # the handle's own record is fetched below instead.
                    self._session_peak = 0
                else:
                    self._file_observed_session(new_data)
                    self._start_session_end_task(ended_at=datetime.now(timezone.utc))
            elif carried_over and new_data.get("handle_state_value") == HANDLE_STATE_RUNNING:
                # Running again or still: the session may be another one than
                # before the drop, so only the time read on this link counts.
                self._session_peak = parsed.get("brushing_time") or 0
                self._stale_elapsed = (
                    None if "brushing_time" in parsed else old.get("brushing_time")
                )

        latest = new_data.get("latest_session_id")
        if latest is None or "latest_session_id" not in parsed:
            return
        # A handle that has filed nothing yet - right after a reset - reports
        # 0xFFFF as its newest id and keeps no sessions. Asking for that id
        # only runs into the timeout, on every connect.
        if latest >= NO_SESSION_ID:
            return
        history = getattr(self, "history", None)
        if history is not None and latest in history.given_up:
            # Gone unanswered on too many connects: asking again on each
            # would only run into the timeout once more.
            return
        if latest in getattr(self, "_unanswered_on_link", ()):
            # Already waited out on this link; the next connect asks again.
            return

        # Not in the middle of a session. Connecting to a handle that is
        # already running reports both the session and the id in one go, and
        # a record fetched then would describe the session before this one
        # anyway - it is worth waiting the two minutes for the right answer.
        if (new_data.get("brushing_state") == "on"
                or new_data.get("handle_state_value") == HANDLE_STATE_RUNNING):
            return
        held = new_data.get("last_session") or {}
        if held.get("session_id") == latest and not self._pressure_outstanding(held):
            # Held and filed, which now means dated too: a record that could
            # not be placed in time was never filed in the first place.
            return
        if self._place_attempts.get(latest, 0) >= self.MAX_TIME_PLACE_ATTEMPTS:
            # Tried and failed to date this one often enough. More than a
            # couple of goes is not a retry any more, it is a loop.
            return
        # Either a session we do not have, or one whose time we never managed
        # to place: a record that only knows when it was collected is worth
        # fetching again, because a reading of the handle's counter turns it
        # into a real time. Once placed, it is left alone.
        #
        # Found rather than witnessed either way - this runs on connect, so
        # how long ago the session was is for the counter to say, not us.
        self._start_session_end_task(session_id=latest, witnessed=False)

    # How often to ask for a pressure reading that did not come through, one
    # link at a time. More than a couple of goes is not a retry, it is a loop.
    MAX_PRESSURE_ATTEMPTS = 2

    STORAGE_COUNTER_GRACE_S = 1.0

    def _storage_counters_unreliable(self) -> bool:
        """Whether the storage counters describe the wrong kind of record."""
        return not self._session_records_selected or self._storage_fetch_active or (
            time.monotonic() < getattr(self, "_storage_fetch_until", 0.0)
        )

    @property
    def _keeps_pressure_records(self) -> bool:
        """Whether this handle records pressure alongside its sessions.

        Only handles with a pressure sensor do, and only those that keep
        their sessions behind the selectable storage exchange.
        """
        protocol = getattr(self, "_protocol", None)
        entry = getattr(self, "entry", None)
        if (protocol is None or entry is None or self._use_condor
                or protocol.direct_session_read):
            return False
        services = {s.lower() for s in entry.data.get(CONF_SERVICES, [])}
        return SVC_SENSOR.lower() in services

    def _pressure_outstanding(self, held: dict[str, Any]) -> bool:
        """Whether the held record still lacks a pressure reading worth asking for."""
        if not self._keeps_pressure_records or held.get("pressure"):
            return False
        sid = held.get("session_id")
        if sid in self._pressure_tried_on_link:
            return False
        return self._pressure_attempts.get(sid, 0) < self.MAX_PRESSURE_ATTEMPTS

    async def _fetch_stored_session(self, session_id: int | None) -> dict[str, Any] | None:
        """Fetch a stored record, with its pressure summary where there is one."""
        async with self._storage_transfer() as with_pressure:
            return await self._protocol.fetch_stored_session(
                session_id, with_pressure=with_pressure,
                abort=self._brushing_again,
            )

    @asynccontextmanager
    async def _storage_transfer(
        self, batch: bool = False, other_kind: bool | None = None,
    ) -> AsyncIterator[bool]:
        """Set the link up for fetching stored records; yields ``with_pressure``.

        A bridge passes notifications on at a limited rate per
        characteristic, which is right for live readings and wrong here: the
        second record follows the first within a fraction of a second, on the
        same characteristics. The limit is lifted for the transfer and put
        back afterwards - once for however many records are fetched inside.
        A batch needs it with or without the summary: its records follow
        each other on the same characteristics.

        ``other_kind`` says outright whether another kind of record than the
        session's own is asked for; left out, that is the pressure summary,
        where the handle keeps one.
        """
        with_pressure = (self._keeps_pressure_records if other_kind is None
                         else other_kind)
        relaxed = (with_pressure or batch) and self._is_esp_bridge
        try:
            if relaxed and not await self.transport.set_notify_throttle(0):
                # Still limited, the summary or its status could be held back
                # behind the routine record's - better not to ask than to
                # be told something wrong.
                _LOGGER.debug("%s: throttle not lifted, skipping the pressure "
                              "summary", self.address)
                with_pressure = False
            # Only a fetch that selects another kind of record makes the
            # counters describe that kind; any other leaves them alone, and
            # what they report meanwhile is real.
            # A Condor handle reports the same counters whatever the kind.
            self._storage_fetch_active = (
                with_pressure and not getattr(self, "_use_condor", False))
            yield with_pressure
        finally:
            if self._storage_fetch_active:
                # Kept closed a moment longer: a counter the handle reported
                # for the other kind may still be on its way through a relay.
                self._storage_fetch_active = False
                self._storage_fetch_until = (
                    time.monotonic() + self.STORAGE_COUNTER_GRACE_S
                )
                await self._reread_storage_counters()
            if relaxed:
                await self.transport.set_notify_throttle(
                    self.entry.options.get(CONF_NOTIFY_THROTTLE, DEFAULT_NOTIFY_THROTTLE)
                )

    # ── Sessions run while nobody was listening ─────────────────────────────
    # One connect fetches every stored session not held yet, as the
    # manufacturer's app does on its first sync: about a second a session,
    # with the handle awake throughout. Split over several connects, the
    # handle woke for each part. What a lost link or brushing leaves is
    # fetched on the next connect.
    # Published to the sensors every so many sessions, not every one.
    BACKFILL_PUBLISH_EVERY = 10

    @property
    def keeps_history(self) -> bool:
        """Whether this handle's stored sessions are collected."""
        protocol = getattr(self, "_protocol", None)
        if protocol is None or getattr(self, "history", None) is None:
            return False
        if getattr(self, "_use_condor", False):
            return condor_keeps_sessions(self.entry.data)
        return (supports_stored_sessions(
                    self.entry.data.get("model") or "",
                    {s.lower() for s in self.entry.data.get(CONF_SERVICES, [])},
                ))

    def _start_backfill(self) -> None:
        if not self.keeps_history:
            return
        if self._backfill_task and not self._backfill_task.done():
            return
        self._backfill_task = self.entry.async_create_background_task(
            self.hass, self._run_backfill_and_heads(),
            "philips_sonicare_backfill",
        )

    async def _run_backfill_and_heads(self) -> None:
        await self._run_backfill()
        await self._run_head_fetch()

    # ── The brush head of each session ──────────────────────────────────────
    # Asked for on its own, after the sessions: for those just fetched and
    # for those held from before the option was switched on alike.

    # Whose head is whose, for all entries; set up with the entry.
    head_owners: BrushHeadOwners | None = None

    # Of a run fetching heads, while it lasts: how many it set out for and how
    # many it is through with.
    head_progress: dict[str, int] | None = None

    @property
    def fetches_heads(self) -> bool:
        """Whether the brush head of each stored session is wanted."""
        return (
            self.entry.options.get(
                CONF_SESSION_BRUSHHEADS, DEFAULT_SESSION_BRUSHHEADS)
            and self.keeps_history
            and keeps_brushhead_records(self.entry.data)
        )

    def _start_after_session(self) -> None:
        """Fetch what is left once a session is in, unless a run under way will."""
        if not self.fetches_heads and not self._backfill_cut_short:
            return
        if self._backfill_task and not self._backfill_task.done():
            return
        self._backfill_task = self.entry.async_create_background_task(
            self.hass, self._run_after_session(), "philips_sonicare_after_session",
        )

    async def _run_after_session(self) -> None:
        """The heads first, then the older sessions brushing kept waiting."""
        await self._run_head_fetch()
        if self._backfill_cut_short:
            await self._run_backfill_and_heads()

    @asynccontextmanager
    async def _head_records(self) -> AsyncIterator[Callable]:
        """``brushhead_records``, set up and taken down under the link lock.

        The sensor stream is set up on the same link when brushing starts,
        which is also what ends a run.
        """
        records = self._protocol.brushhead_records()
        async with self._link_lock:
            fetch = await records.__aenter__()
        try:
            yield fetch
        finally:
            async with self._link_lock:
                await records.__aexit__(None, None, None)

    async def _run_head_fetch(self) -> None:
        await self._fetch_heads()
        # Ahead of the heads' wear, which takes in how worn this one is now.
        await self._refresh_after_session()
        await self._note_heads()
        # A session that ended while the wear was noted left it to this run.
        await self._refresh_after_session()

    async def _note_heads(self) -> None:
        """Share how worn the heads are with the other brushes.

        And how long the one on the handle lasts, which its records do not
        say. That only once the newest session was brushed with the head
        read live: right after one is swapped, the serial and the rest can
        be of two different heads.
        """
        if not self.fetches_heads or self.head_owners is None:
            return
        usages: dict[str, int] = {}
        for session in self.history.sessions.values():
            if serial := session.get("brushhead_serial"):
                usages[serial] = max(usages.get(serial, 0),
                                     session.get("brushhead_usage") or 0)
        data = self.data or {}
        serial = data.get("brushhead_serial")
        newest = self.history.sessions.get(data.get("latest_session_id")) or {}
        limits: dict[str, int] = {}
        if serial and newest.get("brushhead_serial") == serial:
            limits[serial] = data.get("brushhead_lifetime_limit") or 0
            usages[serial] = max(usages.get(serial, 0),
                                 data.get("brushhead_lifetime_usage") or 0)
        if await self.head_owners.async_note(usages, limits):
            self.async_update_listeners()

    async def _fetch_heads(self) -> None:
        """Ask the handle for the head of every session held without one.

        Newest first. Stops for brushing and when the handle stops
        answering; what is left is asked for on the next connect.
        """
        if not self.fetches_heads:
            return
        task = self._session_task
        if task and not task.done() and task is not asyncio.current_task():
            try:
                await asyncio.shield(task)
            except Exception:  # noqa: BLE001 - its own business
                pass
        # Three subscriptions of its own: with the live ones, all that a stock
        # Bluetooth proxy allows.
        await self._live_notifications_set_up()
        data = self.data or {}
        ids = self.history.heads_outstanding(
            data.get("latest_session_id"), data.get("session_count"))
        if not ids or not self.transport.is_connected or self._brushing_again():
            return
        _LOGGER.debug("%s: asking for the brush head of %d stored session(s)",
                      self.address, len(ids))
        done = 0
        self.head_progress = {"done": 0, "total": len(ids)}
        self.async_update_listeners()
        try:
            async with self._storage_transfer(batch=True, other_kind=True) as lifted:
                if not lifted:
                    return
                async with self._head_records() as fetch:
                    for tried, sid in enumerate(ids):
                        self.head_progress["done"] = tried
                        # Taken per session, as in the backfill, and looked
                        # at once it is had: brushing may have started while
                        # waiting for it.
                        async with self._link_lock:
                            if (not self.transport.is_connected
                                    or self._brushing_again()):
                                break
                            drops = self._link_drops()
                            try:
                                outcome, head = await fetch(sid)
                            except Exception as err:  # noqa: BLE001
                                _LOGGER.debug("%s: stored session %d: %s",
                                              self.address, sid, err)
                                outcome, head = "error", None
                        if outcome == "ok":
                            watched = self._watched_head(sid)
                            self.history.set_brushhead(sid, head, watched)
                            if head is None and watched:
                                _LOGGER.debug(
                                    "%s: stored session %d has no brush head, "
                                    "taking the one read while brushing",
                                    self.address, sid)
                            done += 1
                            if done % self.BACKFILL_PUBLISH_EVERY == 0:
                                self.async_update_listeners()
                            continue
                        _LOGGER.debug("%s: no brush head for stored session %d "
                                      "(%s)", self.address, sid, outcome)
                        if (not self.transport.is_connected
                                or self._link_drops() != drops
                                or self._brushing_again()):
                            # The link or the brushing, not the session.
                            break
                        self.history.note_head_failed(sid)
                        if outcome not in ("not_kept", "undecodable"):
                            break
        except Exception as err:  # noqa: BLE001 - next connect
            _LOGGER.debug("%s: brush heads of stored sessions: %s",
                          self.address, err)
        finally:
            if done:
                _LOGGER.info("%s: brush head noted for %d stored session(s)",
                             self.address, done)
            self.head_progress = None
            self.async_update_listeners()

    # Whether brushing kept the last run from fetching all it set out for. Only
    # then is there another one on the same link: the history takes a low
    # newest id for a reset once a second run sees it, meant to be the next
    # connect.
    _backfill_cut_short = False

    async def _run_backfill(self) -> None:
        """Fetch the stored sessions not held yet, newest first.

        After the session that just ended, if any: that one is asked for on
        its own, and the link is its first. Stops for brushing - the link is
        needed for the live readings - and when the handle stops answering.
        """
        if self._session_task and not self._session_task.done():
            try:
                await asyncio.shield(self._session_task)
            except Exception:  # noqa: BLE001 - its own business
                pass
        self._backfill_cut_short = False
        data = self.data or {}
        count = data.get("session_count")
        if count is None and self._protocol.direct_session_read:
            # A Kids handle has no counter: asked for as many as it was
            # seen to hand out.
            count = KIDS_SESSIONS_KEPT
        ids = self.history.outstanding(data.get("latest_session_id"), count)
        if not ids:
            if getattr(self, "_use_condor", False):
                self._take_newest_as_last_session()
            return
        _LOGGER.debug("%s: fetching %d stored session(s), %d to %d",
                      self.address, len(ids), ids[0], ids[-1])
        progress = {
            "done": 0, "total": len(ids),
            "started": dt_util.utcnow().isoformat(timespec="seconds"),
        }
        # Only sessions filed on this link, the one that just ended: fetched
        # as a Classic handle's record is after a session, without showing a
        # sync - it is not catching up on anything.
        shown = not all(self._filed_while_connected(sid) for sid in ids)
        if shown:
            self.sync_progress = progress
        else:
            self.fetching_quietly = True
        self.async_update_listeners()
        try:
            await self._fetch_stored(ids, progress)
            self._backfill_cut_short = (
                progress["done"] < progress["total"] and self._brushing_again())
        finally:
            found = progress.get("found", 0)
            self.sync_progress = None
            if not shown:
                self.fetching_quietly = False
            self.async_update_listeners()
        _LOGGER.info("%s: %d stored session(s) added to the history",
                     self.address, found)
        if getattr(self, "_use_condor", False):
            self._take_newest_as_last_session()

    def _filed_while_connected(self, sid: int) -> bool:
        """Whether a Condor session was filed on this link, not before it.

        Such a session ended while connected - what a Classic handle
        announces from the session end. A Condor handle's come through the
        history, and would otherwise all read as caught up on.
        """
        first = getattr(self, "_connected_latest_id", None)
        return (getattr(self, "_use_condor", False) and isinstance(first, int)
                and sid > first)

    def _take_newest_as_last_session(self) -> None:
        """Make the newest dated session held the last session.

        A Condor handle's sessions all come through the history: there is no
        fetch of its own when one ends, so the newest of them is the last.
        """
        data = self.data or {}
        held = data.get("last_session") or {}
        newest = max(
            (s for s in self.history.sessions.values() if s.get("started_at")),
            key=lambda s: s["session_id"], default=None,
        )
        if newest is None or (isinstance(held.get("session_id"), int)
                              and held["session_id"] >= newest["session_id"]):
            return
        if (held.get("source") == "observed" and isinstance(held.get("previous_id"), int)
                and newest["session_id"] <= held["previous_id"]):
            # Written from watching a session the handle has not filed yet:
            # newer than anything held.
            return
        record = {k: v for k, v in newest.items() if k != "pressure_seconds"}
        if newest.get("pressure_seconds") is not None:
            record["pressure"] = {"too_high_seconds": newest["pressure_seconds"]}
        record["source"] = "retained_session"
        record["superseded"] = False
        self.async_set_updated_data({**data, "last_session": record})

    async def _fetch_stored(self, ids: list[int],
                            progress: dict[str, Any] | None = None) -> None:
        if progress is None:
            progress = self.sync_progress
        progress["found"] = 0
        async with self._storage_transfer(batch=True) as with_pressure:
            for sid in ids:
                if not self.transport.is_connected or self._brushing_again():
                    break
                if sid in self._unanswered_on_link:
                    # Already timed out on this link, at connect: another
                    # 30 s for the same silence, and the link held all along.
                    _LOGGER.debug("%s: stored session %d already unanswered "
                                  "on this link, stopping here",
                                  self.address, sid)
                    break
                drops = self._link_drops()
                try:
                    # Taken per session, not for the batch: brushing that
                    # starts meanwhile needs the link for its readings, and
                    # gets it after the one session in flight.
                    async with self._link_lock:
                        record = await self._protocol.fetch_stored_session(
                            sid, with_pressure=with_pressure,
                            abort=self._brushing_again,
                        )
                except Exception as err:  # noqa: BLE001 - next connect
                    _LOGGER.debug("%s: stored session %d: %s",
                                  self.address, sid, err)
                    break
                if not record:
                    outcome = getattr(self._protocol, "last_fetch_outcome", None)
                    if outcome == "not_kept":
                        # Said so in as many words: nothing under this id.
                        self.history.mark_missing(sid)
                        progress["done"] += 1
                        continue
                    # No answer, or not the one asked for: most likely the
                    # handle went to sleep before the link noticed. Whatever
                    # is left is asked for on the next connect - unless this
                    # one has now gone unanswered on too many of them.
                    if (outcome == "timeout"
                            and self._note_unanswered(sid, drops)):
                        progress["done"] += 1
                        # Whatever the handle still sends for it is to be
                        # over before the next one is asked for.
                        await asyncio.sleep(self.GIVE_UP_SETTLE_S)
                        continue
                    _LOGGER.debug("%s: stored session %d not answered (%s), "
                                  "stopping here", self.address, sid, outcome)
                    break
                record.pop("pressure_asked", None)
                self._place_in_history(record)
                progress["done"] += 1
                if self.history.add(record):
                    progress["found"] += 1
                    # Only the ones missed: a first run through a few
                    # hundred kept sessions is not a few hundred events.
                    if self.history.is_news(sid):
                        self._announce_session(
                            record, backfill=not self._filed_while_connected(sid))
                if progress["done"] % self.BACKFILL_PUBLISH_EVERY == 0:
                    self.async_update_listeners()

    # After giving up on a session: room for its late answer to pass before
    # the next one is asked for (as the protocol's own retry settle).
    GIVE_UP_SETTLE_S = 0.3

    def _link_drops(self) -> int | None:
        """How often the link has dropped so far, where the transport counts."""
        return getattr(self.transport, "disconnect_count", None)

    def _note_unanswered(self, sid: int, drops: int | None = None) -> bool:
        """Count a stored session that went unanswered, once per link.

        ``drops`` is ``_link_drops()`` from before the request. Returns True
        when the session is given up on from now on.
        """
        history = getattr(self, "history", None)
        if history is None or sid in self._unanswered_on_link:
            return False
        if not self.transport.is_connected or self._link_drops() != drops:
            # The handle went to sleep, or the link dropped and came back
            # while waiting: that says nothing about the session.
            return False
        if self._brushing_again() or (self.data or {}).get(
                "handle_state_value") == HANDLE_STATE_RUNNING:
            # Brushing started meanwhile; the handle is busy with that.
            return False
        self._unanswered_on_link.add(sid)
        if history.note_unanswered(sid):
            _LOGGER.info(
                "%s: stored session %d went unanswered on %d connects in a "
                "row, not asking for it again", self.address, sid,
                UNANSWERED_LIMIT,
            )
            return True
        _LOGGER.debug("%s: stored session %d unanswered (%d of %d)",
                      self.address, sid, history.unanswered.get(sid, 0),
                      UNANSWERED_LIMIT)
        return False

    def _place_in_history(self, record: dict[str, Any]) -> None:
        """Date a stored session found by going back through the store.

        As any found session, except that a stamp on a count from zero must
        also lie below the one filed after it: above it, the count restarted
        in between, and the clock no longer describes it.
        """
        stamp = record.get("timestamp")
        sid = record["session_id"]
        if (isinstance(stamp, int) and stamp < HANDLE_CLOCK_DATE_MIN
                and not self._count_ends_between(sid, self.history.nearest_above(sid))):
            placeable, ceiling = self.history.chain_reference(sid)
            if not placeable or (ceiling is not None and stamp > ceiling):
                record["started_at"] = record["time_source"] = None
                return
        record["started_at"], record["time_source"] = self._session_started_at(
            record, witnessed=False
        )
        if record["time_source"] == "handle_clock" and not self.history.fits_between(
            record["session_id"], record["started_at"], record.get("duration") or 0
        ):
            _LOGGER.debug("%s: session %d placed outside the sessions dated "
                          "around it — kept without a start", self.address,
                          record["session_id"])
            record["started_at"] = record["time_source"] = None

    def _count_ends_between(self, sid: int, above_id: int | None) -> bool:
        """Whether a known count ended between a session and the one above.

        A clock basis says which sessions ran on its count. Where one ends
        between the two, they ran on different counts, and the one above
        says nothing about this one's stamp - the basis does.
        """
        if above_id is None:
            return False
        return any(
            isinstance(b.get("latest_id"), int) and sid <= b["latest_id"] < above_id
            for b in (self.data or {}).get("clock_bases") or []
        )

    def _announce_session(self, record: dict[str, Any], backfill: bool) -> None:
        """Tell automations about a session newly held, with its reading."""
        self.hass.bus.async_fire(
            EVENT_STORED_SESSION,
            {
                "entry_id": self.entry.entry_id,
                "address": self.address,
                "backfill": backfill,
                **{k: v for k, v in compact(record).items() if k != "timestamp"},
            },
        )

    def _brushing_again(self) -> bool:
        """Whether a new session has started - the link is needed for it."""
        return (self.data or {}).get("brushing_state") == "on"

    async def _reread_storage_counters(self) -> None:
        """Read the session counters afresh once sessions are selected again.

        While another kind was selected, whatever the handle reported for its
        counters was set aside - including a real change, such as the session
        that just ended being filed meanwhile. Reading them now, with the
        routine kind back, gets that change rather than waiting for the next
        connect to.
        """
        if not self.transport.is_connected:
            return
        try:
            results = await self._protocol.read_chars(
                [CHAR_LATEST_SESSION_ID, CHAR_SESSION_COUNT]
            )
        except Exception as err:  # noqa: BLE001 - the next connect reads them
            _LOGGER.debug("%s: could not re-read the session counters: %s",
                          self.address, err)
            return
        if not any(v is not None for v in results.values()):
            return
        parsed = self._protocol.parse_results(results)
        self.async_set_updated_data(self._apply_parsed(parsed, counters_checked=True))

    _count_read_pending = False

    def _request_session_count(self) -> None:
        """Read the session count, which changes along with the newest id."""
        if (self._use_condor or self._count_read_pending
                or CHAR_SESSION_COUNT not in self._live_chars):
            return
        self._count_read_pending = True
        self.entry.async_create_background_task(
            self.hass, self._read_session_count(),
            "philips_sonicare_session_count",
        )

    async def _read_session_count(self) -> None:
        try:
            await self._live_notifications_set_up()
            async with self._link_lock:
                # From here on, a further change needs a read of its own.
                self._count_read_pending = False
                if (not self.transport.is_connected
                        or self._storage_counters_unreliable()):
                    # A fetch that selects other records reads both counters
                    # again when it is done.
                    return
                results = await self._protocol.read_chars([CHAR_SESSION_COUNT])
            if results.get(CHAR_SESSION_COUNT) is not None:
                parsed = self._protocol.parse_results(results)
                self.async_set_updated_data(
                    self._apply_parsed(parsed, counters_checked=True))
        except Exception as err:  # noqa: BLE001 - the next connect reads it
            _LOGGER.debug("%s: could not read the session count: %s",
                          self.address, err)
        finally:
            self._count_read_pending = False

    # Set once the connect read and the live subscriptions of a link are
    # through, whatever came of them. A new one for every link.
    _live_setup_event: asyncio.Event | None = None

    async def _live_notifications_set_up(self) -> None:
        """Wait until the live subscriptions had their turn.

        A stock Bluetooth proxy allows 12 subscriptions. A stored session
        fetched while the live ones are still being set up would take some
        of theirs. To be called without the link lock: the setup needs it.
        """
        while (event := self._live_setup_event) is not None and not event.is_set():
            await event.wait()

    def _start_session_end_task(
        self, session_id: int | None = None, witnessed: bool = True,
        ended_at: datetime | None = None,
    ) -> None:
        """Queue a stored-record fetch, unless one is already running.

        Only the fetch: the sensor teardown that also belongs to a session
        ending is scheduled by the caller, so it still happens on handles
        that keep no records and while a fetch is in flight.
        """
        if self._use_condor:
            return
        if self._session_task and not self._session_task.done():
            return
        self._session_task = self.entry.async_create_background_task(
            self.hass,
            self._run_session_end_and_catch_up(session_id, witnessed, ended_at),
            "philips_sonicare_stored_session",
        )

    # A session is stamped with the handle's own clock. Set to the date, that
    # stamp is the date the session began, and nothing needs working out. A
    # clock that was never set - or lost its setting with a flat battery -
    # counts from zero, and then placing a session takes a second reading of
    # that same counter at a moment we do know: the difference is how long
    # ago it began. Measured against a handle whose session had ended
    # 1 h 44 min earlier, this landed within a minute.
    MAX_SESSION_AGE_DAYS = 400
    # How far the clock may be off before it is set again.
    HANDLE_CLOCK_TOLERANCE_S = 2
    # How far in the future a stored session of an HX6600 may seem to end. It
    # stamps a session as it files it and is asked within a second of that,
    # while its clock may run ahead by the tolerance above without being set.
    KIDS_SESSION_END_SLACK_S = 5

    # Long enough for the session time to count on by a second.
    MOTOR_COUNT_WAIT_S = 1.2

    async def _motor_running(self) -> bool:
        """Whether the motor runs, asked of the handle itself.

        Read rather than taken from the data: on connect nothing has been
        read yet. The handle state says run; the session time counting on
        covers a handle state that lags behind. Counting, not standing above
        zero: the handle keeps the last session's time until the next one
        starts, so a time above zero alone would put the clock off for good.
        """
        if getattr(self, "_use_condor", False):
            # Pushed by the handle as it changes, and read on connect before
            # this is asked.
            return (self.data or {}).get("brushing_state") == "on"
        try:
            raw = await self.transport.read_char(CHAR_HANDLE_STATE)
            if raw and bytes(raw)[0] == HANDLE_STATE_RUNNING:
                return True
            first = await self._brushing_seconds()
            if not first:
                return False
            await asyncio.sleep(self.MOTOR_COUNT_WAIT_S)
            return await self._brushing_seconds() != first
        except Exception as err:  # noqa: BLE001 - not known: do not set it now
            _LOGGER.debug("%s: could not tell whether the motor runs: %s",
                          self.address, err)
            return True

    async def _brushing_seconds(self) -> int:
        raw = await self.transport.read_char(CHAR_BRUSHING_TIME)
        return int.from_bytes(bytes(raw)[:2], "little") if raw else 0

    async def _set_handle_clock(self, *, once_filed: bool = False) -> None:
        """Set the handle's clock to the date, once it is off.

        With ``once_filed``, as after a session, only if that one is filed.

        Every session the handle files from then on carries the date it
        began, which needs no reading of the clock to place - and survives a
        flat battery, after which the clock restarts from zero and is simply
        set again on the next connect.

        Sessions already filed keep the stamps they were given. Before the
        clock is moved, how its old count relates to the date is written
        down, so those can still be placed afterwards.
        """
        # First everything that waits on the handle, then the bookkeeping in
        # one go on the data as it stands by then: notifications keep coming
        # in while the handle is asked, and a copy taken before the questions
        # would put back what they changed meanwhile - the timer the handle
        # resets as its clock is set, read 0 and then the session's 120 again.
        if getattr(self, "_use_condor", False):
            # Both were just read with the rest of the handle's ports.
            clock = (self.data or {}).get("handle_time")
            if getattr(self, "_clock_deferred", False):
                # Put off until after a session: that reading is as old as
                # the connect by now.
                try:
                    clock = (await self._protocol.get_props(
                        "1", "Sonicare")).get("HandleTime")
                except TransportError as err:
                    _LOGGER.debug("%s: could not read the handle clock: %s",
                                  self.address, err)
                    return
            now = int(time.time())
            if not isinstance(clock, int):
                return
            latest_id = (self.data or {}).get("latest_session_id")
        else:
            try:
                raw = await self.transport.read_char(CHAR_HANDLE_TIME)
            except Exception as err:  # noqa: BLE001 - tried again next connect
                _LOGGER.debug("%s: could not read the handle clock: %s",
                              self.address, err)
                return
            # As the clock was read: what follows takes a second or more.
            now = int(time.time())
            if not raw or len(raw) < 4:
                return
            clock = int.from_bytes(bytes(raw)[:4], "little")
            # The newest session filed on the count being read: the clock
            # bases below cover the sessions up to it and no further. Read
            # here rather than taken from the last connect - sessions filed
            # since then ran on this count too.
            latest_id = (self.data or {}).get("latest_session_id")
            try:
                raw_id = await self.transport.read_char(CHAR_LATEST_SESSION_ID)
                if raw_id and len(raw_id) >= 2:
                    latest_id = int.from_bytes(bytes(raw_id)[:2], "little")
            except Exception as err:  # noqa: BLE001 - the last known one will do
                _LOGGER.debug("%s: could not read the newest session id: %s",
                              self.address, err)
        off = abs(clock - now) > self.HANDLE_CLOCK_TOLERANCE_S
        kids_skew = self._kids_app_skew(clock, now)
        drifted = (clock >= HANDLE_CLOCK_DATE_MIN and not kids_skew
                   and abs(now - clock) <= self.WRONG_DATE_MIN_S)
        written = False
        motor_on = off and await self._motor_running()
        waits = off and not motor_on and (
            (once_filed and self._session_to_be_filed(latest_id))
            or (drifted and self._clock_must_wait(clock, now, latest_id)))
        if not off:
            self._clock_deferred = False
        elif motor_on:
            # Not while the motor runs: the handle adds a session's motor
            # time as the clock at its end less the clock at its start, so a
            # clock moved mid-session lands in Motor runtime - from a count
            # to the date, some 1.8 billion seconds. Set after the session.
            self._clock_deferred = True
            self._clock_deferred_id = latest_id
            _LOGGER.debug("%s: motor running, handle clock set after the session",
                          self.address)
        elif waits:
            self._clock_deferred = True
            self._clock_deferred_id = latest_id
            _LOGGER.debug("%s: handle clock off by %ds and no session filed since "
                          "%s — not set yet", self.address, clock - now, latest_id)
        else:
            self._clock_deferred = False
            # Taken anew: telling whether the motor runs takes a while, and
            # the clock would be set slow by as much.
            set_at = int(time.time())
            try:
                await self._write_handle_clock(set_at)
            except Exception as err:  # noqa: BLE001 - tried again next connect
                _LOGGER.debug("%s: could not set the handle clock: %s",
                              self.address, err)
            else:
                written = True
                _LOGGER.info("%s: handle clock set (was %d, off by %ds)",
                             self.address, clock, clock - now)

        # From here on nothing waits: the data is taken as it is now.
        data = dict(self.data or {})
        bases = list(data.get("clock_bases") or [])
        changed = basis_added = False
        if kids_skew:
            # Set to the date elsewhere, but behind by the local UTC offset -
            # the UTC wall time taken for local time. The sessions filed on
            # it since the clock was last seen right carry stamps behind by
            # as much.
            skews = list(data.get("date_skews") or [])
            skews.append({"offset": kids_skew, "from_id": data.get("clock_ok_id"),
                          "to_id": latest_id})
            data["date_skews"] = skews[-self.MAX_CLOCK_BASES:]
            changed = basis_added = True
            _LOGGER.info("%s: handle clock %ds behind by the UTC offset; "
                         "sessions up to %s dated by it", self.address, kids_skew, latest_id)
        elif (clock >= HANDLE_CLOCK_DATE_MIN
                and abs(now - clock) > self.WRONG_DATE_MIN_S):
            # A date, but not today's: a handle can come with one, and it
            # reads like any other. How far it is off is known only until the
            # clock is set, and is what places the sessions stamped on it.
            wrong = {"offset": now - clock, "from_id": self._clock_right_up_to(
                         data, latest_id), "to_id": latest_id, "clock": clock}
            skews = [s for s in data.get("date_skews") or []
                     # Found again before it could be set: the later reading
                     # covers more.
                     if not ("clock" in s and s.get("from_id") == wrong["from_id"]
                             and abs(s["offset"] - wrong["offset"])
                             <= self.WRONG_DATE_SAME_S)]
            skews.append(wrong)
            data["date_skews"] = skews[-self.MAX_CLOCK_BASES:]
            changed = basis_added = True
            _LOGGER.info("%s: handle clock off by %ds; sessions after %s up to "
                         "%s dated by it", self.address, clock - now,
                         wrong["from_id"], latest_id)
        elif motor_on and drifted:
            # Running fast or slow since it was last set, and left so for the
            # session under way: that one is stamped on it. The ones before
            # it are not known to be off by as much.
            running = [s for s in self._close_running_skew(data, clock, now, latest_id)
                       if s.get("after_id") != latest_id]
            running.append({"offset": now - clock, "after_id": latest_id,
                            "clock": clock})
            data["running_skews"] = running[-self.MAX_CLOCK_BASES:]
            # On connect the run is not known yet: it is the next one.
            self._running_skew_run = self._run_number + (not self._run_open)
            changed = True
            _LOGGER.info("%s: handle clock off by %ds while brushing; the "
                         "sessions after %s dated by it until it is set",
                         self.address, clock - now, latest_id)
        elif (waits and drifted and self._open_running_skew(data)
                and self._run_number > self._running_skew_run):
            # Kept waiting, and brushed with again since it was read: the
            # session that may be open now began later than that.
            *before, waiting = data["running_skews"]
            data["running_skews"] = [
                *before, {**waiting, "clock": clock, "offset": now - clock}]
            self._running_skew_run = self._run_number
            changed = True
        if clock < HANDLE_CLOCK_DATE_MIN:
            # Kept on every read of a count, not only when this sets it:
            # something else may set the clock before the next connect, and
            # then the last count seen here is all that places the sessions
            # stamped on it.
            data["clock_reading"] = {"clock": clock, "at": now,
                                     "latest_id": latest_id}
            changed = True
        elif isinstance(reading := data.get("clock_reading"), dict):
            # Set by something else since the last connect. The count it ran
            # on stood where it was last read here, at the time it was read;
            # how far it ran on after that is not known, so the basis is
            # open above - sessions filed after the reading, on stamps that
            # carry on from it, belong to it too.
            bases.append({
                "clock": reading["clock"],
                "offset": reading["at"] - reading["clock"],
                "latest_id": reading.get("latest_id"),
                "open": True,
            })
            data["clock_bases"] = bases[-self.MAX_CLOCK_BASES:]
            data.pop("clock_reading")
            changed = basis_added = True
        if not off:
            changed = self._note_clock_right(data, latest_id) or changed
        if (written or not off) and self._open_running_skew(data):
            data["running_skews"] = self._close_running_skew(
                data, clock, now, latest_id)
            changed = True
        if written:
            data["handle_time"] = set_at
            self._note_clock_right(data, latest_id)
            if clock < HANDLE_CLOCK_DATE_MIN:
                # Counting from zero: whatever is stamped on that count
                # can be placed by where the count stood at this moment.
                bases.append({"clock": clock, "offset": now - clock,
                              "latest_id": latest_id})
                data["clock_bases"] = bases[-self.MAX_CLOCK_BASES:]
                data.pop("clock_reading", None)
            changed = True
        if changed:
            self.async_set_updated_data(data)
            if basis_added:
                self.redate_history()

    async def _write_handle_clock(self, now: int) -> None:
        if getattr(self, "_use_condor", False):
            if not await self._protocol.put_props("1", "Sonicare", {"HandleTime": now}):
                raise TransportError("HandleTime not taken")
            return
        await self.transport.write_char(CHAR_HANDLE_TIME, now.to_bytes(4, "little"))

    def _note_clock_right(self, data: dict[str, Any], latest_id: int | None) -> bool:
        """Remember the newest session filed while the clock was right.

        Sessions above it may have been filed on a clock set wrong
        elsewhere since; the ones up to it were not.
        """
        if not isinstance(latest_id, int) or data.get("clock_ok_id") == latest_id:
            return False
        data["clock_ok_id"] = latest_id
        return True

    # From how far off a clock counts as set to a wrong date rather than as
    # running fast or slow since it was set: for that, the sessions stamped on
    # it are not all off by the same amount.
    WRONG_DATE_MIN_S = 86400
    # Two readings of one wrong clock differ by no more than it drifts.
    WRONG_DATE_SAME_S = 3600

    def _clock_right_up_to(self, data: dict[str, Any], latest_id: int | None) -> int | None:
        """The newest session known not to be on a wrong clock just found.

        Without a note of when the clock was last right, the sessions already
        held: they were dated when the clock had been looked at before.
        """
        known = data.get("clock_ok_id")
        if not isinstance(known, int):
            history = getattr(self, "history", None)
            known = max(history.sessions, default=None) if history else None
        if isinstance(known, int) and isinstance(latest_id, int) and known > latest_id:
            # The handle started its numbers over.
            return None
        return known

    # How close a clock must be to the UTC offset behind to be taken for
    # that mistake.
    KIDS_APP_SKEW_MATCH_S = 300

    def _kids_app_skew(self, clock: int, now: int) -> int:
        """How far behind by the local UTC offset a Kids clock was set, or 0.

        A Kids handle is found set to the date but behind by exactly the
        local UTC offset: the UTC wall time taken for local time when it was
        set elsewhere. Only a Kids handle, only a clock set to a date, and
        only that offset.
        """
        entry = getattr(self, "entry", None)
        model = entry.data.get("model") or "" if entry is not None else ""
        if not (is_kids_model(model) or is_condor_kids_model(model)):
            return 0
        if clock < HANDLE_CLOCK_DATE_MIN:
            return 0
        offset = dt_util.now().utcoffset()
        seconds = int(offset.total_seconds()) if offset else 0
        if seconds and abs((now - clock) - seconds) <= self.KIDS_APP_SKEW_MATCH_S:
            return seconds
        return 0

    def _date_skew(self, session_id: int | None, stamp: int) -> int:
        """Seconds a date stamp of this session is behind."""
        if not isinstance(session_id, int):
            return 0
        for skew in (getattr(self, "data", None) or {}).get("date_skews") or []:
            low, high = skew.get("from_id"), skew.get("to_id")
            if low is not None and session_id <= low:
                continue
            clock = skew.get("clock")
            if high is not None and session_id > high:
                # The one being brushed as the clock was found wrong is filed
                # later, but may still carry its time.
                if (clock is None or session_id != high + 1
                        or not 0 <= clock - stamp <= self.WRONG_DATE_SAME_S):
                    continue
            elif clock is not None and stamp > clock:
                # Later than that clock ever stood: not stamped on it.
                continue
            return int(skew.get("offset") or 0)
        return 0

    # ── A clock running fast or slow ────────────────────────────────────
    # Each time it is found so while brushing is noted in `running_skews`:
    # how far off (`offset`), what it read (`clock`) and the newest session
    # by then (`after_id`). The last one stays open until the clock is set:
    # everything filed after `after_id` is stamped on that clock. Closed with
    # a session filed, it reaches up to that one (`to_id`), stamped no later
    # than the clock stood by then (`set_from`). Closed with none filed
    # (`set_at`), it is for the session still open alone - which began before
    # the clock was read. A run of a few seconds is never filed, and its
    # number goes to the next session, begun on the clock set right.

    # How long before the reading a session may have begun.
    RUNNING_SKEW_BEFORE_S = 3600
    # Leeway between two readings of one clock.
    RUNNING_SKEW_READ_S = 5

    # The run the last note was taken in.
    _running_skew_run = 0
    _clock_deferred = False

    def _stamps_at_end(self) -> bool:
        entry = getattr(self, "entry", None)
        return entry is not None and is_condor_kids_model(
            entry.data.get("model") or "")

    @staticmethod
    def _open_running_skew(data: dict[str, Any] | None) -> dict[str, Any] | None:
        """The last note, where the clock has not been set since."""
        last = ((data or {}).get("running_skews") or [None])[-1]
        return None if last is None or "to_id" in last or "set_at" in last else last

    def _session_to_be_filed(self, latest_id: int | None) -> bool:
        """Whether the session the clock was put off for is still to come.

        Not asked of a Classic Kids handle: it files a session stopped early
        only as it switches off, too late to set the clock after it.
        """
        entry = getattr(self, "entry", None)
        return (isinstance(latest_id, int) and latest_id < NO_SESSION_ID
                and latest_id == self._clock_deferred_id
                and not (entry is not None
                         and is_kids_model(entry.data.get("model") or "")))

    def _clock_must_wait(self, clock: int, now: int, latest_id: int | None) -> bool:
        """Whether setting the clock now would leave a stamp ambiguous.

        A clock that ran ahead shows the same times twice when it is set
        back. A session may still be open, or the next one take its number:
        by the stamp alone the two are told apart only once the time has
        passed what the clock read. An HX6600 stamps a session as it files
        it, so an open one gets its stamp from the clock set right.
        """
        noted = self._open_running_skew(self.data)
        if (noted is None or not isinstance(latest_id, int)
                or noted["after_id"] != latest_id or self._stamps_at_end()
                # Keeps no sessions: there is none to wait for.
                or latest_id >= NO_SESSION_ID):
            return False
        read = clock if self._run_number > self._running_skew_run else noted["clock"]
        return read + 2 * self.RUNNING_SKEW_READ_S >= now

    def _close_running_skew(self, data: dict[str, Any], clock: int, now: int,
                            latest_id: int | None) -> list[dict[str, Any]]:
        """The notes with the open one closed, by what is known at a reading."""
        skews = list(data.get("running_skews") or [])
        if (noted := self._open_running_skew(data)) is None:
            return skews
        if latest_id == noted["after_id"]:
            if self._stamps_at_end():
                return skews[:-1]
        else:
            # Unless something else set it since: then only as far as sure.
            was, offset = noted["offset"], now - clock
            if (abs(offset - was) <= self.RUNNING_SKEW_READ_S
                    or 0 < was <= offset <= self.WRONG_DATE_MIN_S
                    or 0 > was >= offset >= -self.WRONG_DATE_MIN_S):
                return [*skews[:-1], {**noted, "to_id": latest_id, "set_from": clock}]
        return [*skews[:-1], {**noted, "set_at": now}]

    def _running_skew(self, record: dict[str, Any], stamp: int) -> int:
        """Seconds the stamp of a session is behind that was put on it by a
        clock found off while brushing."""
        session_id = record.get("session_id")
        data = getattr(self, "data", None) or {}
        is_open = self._open_running_skew(data)
        for skew in reversed(data.get("running_skews") or []):
            after, clock = skew.get("after_id"), skew["clock"]
            if (not isinstance(session_id, int) or not isinstance(after, int)
                    or session_id <= after or stamp < clock - self.RUNNING_SKEW_BEFORE_S):
                continue
            if skew is not is_open:
                up_to, last = ((skew["to_id"], skew["set_from"])
                               if isinstance(skew.get("to_id"), int) else (after + 1, clock))
                if session_id > up_to or stamp > last + self.RUNNING_SKEW_READ_S:
                    continue
            return int(skew["offset"])
        return 0

    def add_date_skew(self, offset: int, first: int, last: int) -> dict[str, Any]:
        """Put right the starts of sessions stamped on a clock set wrong.

        For a clock that was set to the date but off - an hour behind, say -
        and set right again before this integration could tell: the
        sessions filed on it from ``first`` to ``last`` began ``offset``
        seconds after their stamps say. Their starts taken from the stamp
        are moved by that much, once; a range already put right is refused.
        So is an offset that would put one of them in the future or too far
        back, before anything is moved.
        """
        if not self.keeps_history:
            return {"status": "no_history"}
        data = dict(self.data or {})
        skews = list(data.get("date_skews") or [])
        if any((s.get("from_id") or 0) < last and first <= (s.get("to_id") or 0)
               for s in skews):
            return {"status": "overlaps"}
        skews.append({"offset": int(offset), "from_id": first - 1, "to_id": last})
        data["date_skews"] = skews[-self.MAX_CLOCK_BASES:]
        before, self.data = self.data, data
        placed: dict[int, dict[str, Any]] = {}
        for sid in range(first, last + 1):
            held = self.history.sessions.get(sid)
            if not held or held.get("time_source") != "handle_date":
                continue
            moved_record = dict(held)
            started, source = self._session_started_at(moved_record, witnessed=False)
            if not started:
                self.data = before
                return {"status": "bad_offset", "session_id": sid}
            placed[sid] = {**moved_record, "started_at": started, "time_source": source}
        self.async_set_updated_data(data)
        self.history.sessions.update(placed)
        moved = len(placed)
        last_session = data.get("last_session")
        if (isinstance(last_session, dict) and first <= (last_session.get("session_id") or 0) <= last
                and last_session.get("time_source") == "handle_date"):
            moved_record = dict(last_session)
            started, source = self._session_started_at(moved_record, witnessed=False)
            if started:
                self.async_set_updated_data({**data, "last_session": {
                    **moved_record, "started_at": started, "time_source": source}})
        if moved:
            self.history.save()
            self.async_update_listeners()
        _LOGGER.info("%s: sessions %d to %d moved by %ds (%d held)",
                     self.address, first, last, offset, moved)
        return {"status": "ok", "address": self.address, "moved": moved}

    def add_clock_basis(self, clock: int, read_at: int, up_to_session: int) -> int:
        """Add where the count stood at a known time, and date by it.

        For a clock set by something else before this integration ever read
        its count: the reading is then known from somewhere else, and with it
        the sessions on that count can still be placed. Returns how many held
        sessions gained a start.
        """
        data = dict(self.data or {})
        bases = list(data.get("clock_bases") or [])
        bases.append({"clock": clock, "offset": read_at - clock,
                      "latest_id": up_to_session})
        data["clock_bases"] = bases[-self.MAX_CLOCK_BASES:]
        self.async_set_updated_data(data)
        return self.redate_history()

    def estimate_run(self, first: int, last: int, started_at: float) -> dict[str, Any]:
        """Date one run of the handle's count from a start worked out elsewhere.

        A count that restarted from zero (a flat battery) and was never read
        has no basis: its sessions keep their spacing, but not where it lies.
        Given when its first session began - estimated, say from the times
        of day someone brushes - every session of the run without a start is
        placed by its distance from that one, marked ``estimated``. Starts
        already known are not changed. Refused where the sessions are not one
        count, or would overlap the dated sessions around them.
        """
        if not self.keeps_history:
            return {"status": "no_history"}
        held = self.history.sessions
        run = [held[sid] for sid in range(first, last + 1)
               if sid in held and isinstance(held[sid].get("timestamp"), int)
               and held[sid]["timestamp"] < HANDLE_CLOCK_DATE_MIN]
        if not run or run[0]["session_id"] != first:
            return {"status": "not_held"}
        stamps = [r["timestamp"] for r in run]
        if any(b < a for a, b in zip(stamps, stamps[1:])):
            return {"status": "not_one_count"}
        base = stamps[0]

        def start_of(sid: int) -> float | None:
            value = held.get(sid, {}).get("started_at")
            return dt_util.parse_datetime(value).timestamp() if value else None

        below = max((sid for sid in held if sid < first and start_of(sid) is not None),
                    default=None)
        above = min((sid for sid in held if sid > last and start_of(sid) is not None),
                    default=None)
        run_end = started_at + stamps[-1] - base + (run[-1].get("duration") or 0)
        if below is not None and start_of(below) + (held[below].get("duration") or 0) > started_at:
            return {"status": "overlaps", "session": below}
        if above is not None and start_of(above) < run_end:
            return {"status": "overlaps", "session": above}
        placed = 0
        for record in run:
            if record.get("started_at"):
                continue
            sid = record["session_id"]
            start = started_at + record["timestamp"] - base
            held[sid] = {**record,
                         "started_at": datetime.fromtimestamp(start, timezone.utc).isoformat(),
                         "time_source": "estimated"}
            placed += 1
        if placed:
            self.history.save()
            self.async_update_listeners()
            _LOGGER.info("%s: %d held session(s) of %d to %d dated by an estimated start",
                         self.address, placed, first, last)
        return {"status": "ok", "address": self.address, "placed": placed}

    def redate_history(self) -> int:
        """Place held sessions that had no start, now that more is known.

        Newest first, as when they were fetched: each is judged against the
        one above it. A start once given is never taken away here - a
        session placed by a clock that has since been set again would read
        as unplaceable now, and was right then.
        """
        if not self.keeps_history:
            return 0
        placed = 0
        for sid in sorted(self.history.sessions, reverse=True):
            held = self.history.sessions[sid]
            if held.get("started_at") or not isinstance(held.get("timestamp"), int):
                continue
            record = dict(held)
            self._place_in_history(record)
            if record.get("started_at"):
                self.history.sessions[sid] = record
                placed += 1
        if placed:
            self.history.save()
            self.async_update_listeners()
            _LOGGER.info("%s: %d held session(s) placed in time afterwards",
                         self.address, placed)
        return placed

    def _count_offset(
        self, session_id: int | None, stamp: int, clock: int | None,
    ) -> int | None:
        """What turns a stamp on a count from zero into the date, if anything.

        Each time the clock was found counting and set, where the count
        stood is kept, together with the newest session filed on it. A
        session up to that one ran on that count, and is placed by it - as
        long as its stamp lies below where the count stood, else it ran on
        an earlier count that restarted in between. A session above every
        one of them ran on the count still running: placed by the clock
        read now while that still counts, or by a basis taken from a reading
        when something else set the clock since.
        """
        # Of two readings of one count for the same sessions, the later one
        # covers more of the stamps on it: it comes first.
        bases = sorted(
            (b for b in (getattr(self, "data", None) or {}).get("clock_bases") or []
             if isinstance(b, dict) and isinstance(b.get("clock"), int)),
            key=lambda b: (b.get("latest_id") is None, b.get("latest_id") or 0,
                           -b["clock"]),
        )
        for basis in bases:
            limit = basis.get("latest_id")
            if isinstance(session_id, int) and isinstance(limit, int) and session_id <= limit:
                return basis["offset"] if stamp <= basis["clock"] else None
        if isinstance(clock, int) and clock < HANDLE_CLOCK_DATE_MIN:
            return int(time.time()) - clock
        newest = bases[-1] if bases else None
        if newest and newest.get("open") and stamp >= newest["clock"]:
            return newest["offset"]
        return None

    # ── Dating ──────────────────────────────────────────────────────────────

    # How many clock bases are kept: one per time the clock was found
    # counting from zero, which is once per flat battery.
    MAX_CLOCK_BASES = 20
    # How often to re-fetch a record whose time could not be established.
    # More than a couple of goes is not a retry any more, it is a loop.
    MAX_TIME_PLACE_ATTEMPTS = 2

    def _session_started_at(
        self, record: dict[str, Any], witnessed: bool,
        ended_at: datetime | None = None,
    ) -> tuple[str | None, str | None]:
        """Work out when the session began, and say how confidently.

        The start rather than the end because that is what the handle itself
        records: the stamp on the record is taken as the session begins, and
        everything else here is arithmetic around it. Reporting the measured
        quantity keeps the conversion in one place - anything wanting the end
        adds the duration, which is on the record beside it.

        The handle's own stamp comes first. Its clock is set on every
        connect, so the stamp is the start to the second - and it belongs to
        this record, which a session end seen on the link need not: two
        sessions back to back, the record fetched after the second ended may
        well be the first. Counting back from that end put the first one
        onto the second.

        Only when the stamp cannot place a session that ended while we
        watched is it counted back from the moment the end was seen. If
        neither works the session cannot be placed at all, and this says
        so - the time of collection is only ever "no later than this", and
        everything downstream would read it as "just now". A record nobody
        can date is not filed.
        """
        started, source = self._stamped_start(record)
        if started is not None or not witnessed:
            return started, source
        # Counted back from the moment the end was seen, not from now: the
        # record is asked for a little later, once the handle has settled,
        # and that wait is not part of the session.
        end = ended_at or datetime.now(timezone.utc)
        duration = record.get("duration") or 0
        return (end - timedelta(seconds=duration)).isoformat(), "session_end"

    def _stamped_start(
        self, record: dict[str, Any]
    ) -> tuple[str | None, str | None]:
        """Place a session by the stamp the handle put on it, if that can."""
        now = datetime.now(timezone.utc)
        duration = record.get("duration") or 0
        clock = record.get("handle_clock")
        stamp = record.get("timestamp")
        entry = getattr(self, "entry", None)
        slack = (self.KIDS_SESSION_END_SLACK_S if entry is not None
                 and is_condor_kids_model(entry.data.get("model") or "") else 0)
        record.pop("clock_off_seconds", None)
        if isinstance(stamp, int) and stamp >= HANDLE_CLOCK_DATE_MIN:
            # Stamped by a clock set to the date: the stamp is the start -
            # put right where that clock is known to have been off. An offset
            # kept or given for the session goes first.
            offset = (self._date_skew(record.get("session_id"), stamp)
                      or self._running_skew(record, stamp))
            start = datetime.fromtimestamp(stamp + offset, timezone.utc)
            age = (now - start).total_seconds()
            placed = (-slack <= age - duration
                      <= self.MAX_SESSION_AGE_DAYS * 86400)
            if offset:
                _LOGGER.debug(
                    "%s: session %s stamped %d on a clock off by %ds — start "
                    "%s%s", self.address, record.get("session_id"), stamp,
                    -offset, start.isoformat(),
                    "" if placed else ", which cannot be right")
            if placed:
                if offset:
                    # As the clock was off: above zero it ran ahead.
                    record["clock_off_seconds"] = -offset
                return start.isoformat(), "handle_date"
            return None, None
        if isinstance(stamp, int):
            offset = self._count_offset(record.get("session_id"), stamp, clock)
            if offset is not None:
                start = datetime.fromtimestamp(stamp + offset, timezone.utc)
                age = (now - start).total_seconds()
                # Judged on the end: a session cannot have finished in the
                # future, and one older than the bound is not worth placing.
                if (-slack <= age - duration
                        <= self.MAX_SESSION_AGE_DAYS * 86400):
                    return start.isoformat(), "handle_clock"
            _LOGGER.debug(
                "%s: session %s stamped %d on a count the clock no longer "
                "describes — it cannot be placed in time",
                self.address, record.get("session_id"), stamp,
            )
        return None, None

    # After a session the handle files its record as it comes to rest, not
    # the moment the motor stops: asked straight away it still answers with
    # the session before. So the fetch waits for the handle to leave the
    # running state and gives it a moment more. A session stopped early
    # keeps the handle running for some sixteen seconds in case brushing
    # resumes; the cap sits above that and only matters for a handle that
    # never reports coming to rest - it does not stay awake for long, and a
    # record missed now is fetched on the next connect.
    SESSION_END_SETTLE_S = 2.0
    SESSION_END_MAX_WAIT_S = 20.0
    SESSION_END_POLL_S = 0.25

    async def _await_handle_at_rest(self) -> bool:
        """Wait for the handle to settle after a session.

        Returns False when brushing started again meanwhile: that session's
        own end will ask for the record, and asking now would interrupt it.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.SESSION_END_MAX_WAIT_S
        settled = False
        while loop.time() < deadline:
            # Looked at only after a pause: this starts from inside the update
            # that reports the session ending, before that update is
            # published, so the data on hand still says brushing.
            await asyncio.sleep(self.SESSION_END_POLL_S)
            data = self.data or {}
            if data.get("brushing_state") == "on":
                return False
            if data.get("handle_state_value") != HANDLE_STATE_RUNNING:
                settled = True
                break
        if settled:
            # Said from here on, not only while the record is on its way: that
            # alone is over before anybody has noticed.
            self._fetch_quietly(True)
            await asyncio.sleep(self.SESSION_END_SETTLE_S)
        return (self.data or {}).get("brushing_state") != "on"

    async def _run_session_end_and_catch_up(
        self, session_id: int | None, witnessed: bool, ended_at: datetime | None
    ) -> None:
        """Fetch a finished session, then the one filed while that ran.

        A session reported while this task runs cannot start its own fetch -
        there is one already - so it is picked up here, once.
        """
        self._values_outdated = True
        try:
            await self._run_session_end(session_id, witnessed, ended_at)
            data = self.data or {}
            latest = data.get("latest_session_id")
            held = data.get("last_session") or {}
            held_id = held.get("session_id")
            if held_id is None:
                held_id = held.get("previous_id")
            # Not the one just asked for: answered or not, asking for it again
            # straight away changes nothing.
            if (isinstance(latest, int) and isinstance(held_id, int)
                    and latest > held_id and latest != session_id
                    and self.transport.is_connected):
                _LOGGER.debug("%s: session %d was filed meanwhile, fetching it",
                              self.address, latest)
                await self._run_session_end(latest, witnessed, ended_at)
            self._start_after_session()
            if not self._backfill_task or self._backfill_task.done():
                await self._refresh_after_session()
            if getattr(self, "_clock_deferred", False) and self.transport.is_connected:
                async with self._link_lock:
                    await self._set_handle_clock(once_filed=True)
        finally:
            self._fetch_quietly(False)

    # Whether a session was fetched since the values it changes were read.
    _values_outdated = False

    async def _refresh_after_session(self) -> None:
        """Read again what a session changes and the handle does not report.

        Read on connect alone, these values are the ones from before the
        session and stand until the next connect. Asked for last, by whatever
        still runs once the session is in: its own task, or the one fetching
        the brush heads. A session stopped early is filed half a minute later,
        and they are read after that as well. A Condor handle reports battery
        and brush head on its own.
        """
        if (not self._values_outdated or self._use_condor
                or not self.transport.is_connected or self._brushing_again()):
            return
        head = self._head_changes, self._head_on_link
        chars = [c for c in AFTER_SESSION_CHARS if c in self._live_chars]
        if self._head_on_link is None:
            chars = [c for c in chars if c not in BRUSHHEAD_CHARS]
        if not chars:
            return
        try:
            async with self._link_lock:
                results = await self._read_current(chars)
        except Exception as err:  # noqa: BLE001 - the next connect reads them
            _LOGGER.debug("%s: values not read after the session: %s",
                          self.address, err)
            return
        self._values_outdated = all(raw is None for raw in results.values())
        _LOGGER.debug("%s: %d of %d values read after the session", self.address,
                      sum(raw is not None for raw in results.values()), len(chars))
        raw = results.get(CHAR_BRUSHHEAD_LIFETIME_USAGE)
        if raw and head == (self._head_changes, self._head_on_link):
            # Not where the head was swapped while it was being read.
            self._note_usage_on_link(int.from_bytes(raw[:2], "little"))

    # While the record of a session that just ended is fetched: no sync to
    # show, but something going on.
    fetching_quietly = False

    def _fetch_quietly(self, fetching: bool) -> None:
        """Say that the record of a session just ended is on its way, or not."""
        if self.fetching_quietly != fetching:
            self.fetching_quietly = fetching
            self.async_update_listeners()

    async def _run_session_end(
        self, session_id: int | None, witnessed: bool = True,
        ended_at: datetime | None = None,
    ) -> None:
        """Ask the handle for its record of a finished session."""
        if witnessed:
            _LOGGER.debug("%s: session ended, waiting for the handle to settle",
                          self.address)
            if not await self._await_handle_at_rest():
                _LOGGER.debug("%s: brushing resumed, record not asked for",
                              self.address)
                return
        await self._live_notifications_set_up()
        if not self.transport.is_connected:
            _LOGGER.debug("%s: link gone before the record was asked for",
                          self.address)
            return
        if self._brushing_again():
            # Started during the wait. That session's own end asks next.
            _LOGGER.debug("%s: brushing, record not asked for", self.address)
            return
        self._fetch_quietly(True)
        _LOGGER.debug("%s: asking for the stored record of session %s",
                      self.address, session_id if session_id is not None else "newest")
        try:
            # The sensor stream is set up and torn down on the same link, in
            # the same seconds. Taking turns keeps the two off each other's
            # toes without either having to know about the other.
            async with self._link_lock:
                drops = self._link_drops()
                record = await self._fetch_stored_session(session_id)
        except Exception as err:  # noqa: BLE001 - never break the session flow
            _LOGGER.debug("%s: stored session unavailable: %s", self.address, err)
            return
        if not record:
            if (session_id is not None
                    and getattr(self._protocol, "last_fetch_outcome", None) == "timeout"):
                self._note_unanswered(session_id, drops)
            return
        self._settle_pressure(record)

        # A session that ended while we were watching, answered with the
        # record we already had, means the handle has not filed it yet -
        # some do that only as they switch off, which can be a minute later
        # and takes the link with it, and one waits for the next connection
        # entirely. Seen in the field: 0.6 s after a session ended, the
        # handle still answered with the one before it.
        held = (self.data or {}).get("last_session") or {}
        # A record written from watching has no number of its own and carries
        # the last one the handle filed instead.
        held_id = held.get("session_id")
        if held_id is None:
            held_id = held.get("previous_id")
        pending = witnessed and record.get("session_id") == held_id
        if (not pending and held.get("session_id") is not None
                and record.get("session_id") == held.get("session_id")
                and held.get("started_at")):
            # The session is filed and placed already; this fetch was for
            # its pressure reading. Only that is taken - placing it again
            # would move a watched session onto the counter's estimate and
            # change the state, which reads as a session of its own.
            if record.get("pressure") == held.get("pressure"):
                return
            updated = {**held, "pressure": record.get("pressure")}
            if self.keeps_history:
                self.history.add(updated)
            data = {**(self.data or {}), "last_session": updated}
            self.async_set_updated_data(data)
            return
        if pending:
            _LOGGER.debug(
                "%s: session %s ended but the handle still reports it as the "
                "newest — a newer record is outstanding",
                self.address, held_id,
            )
            if held.get("source") == "observed":
                # There is already a better account of the session that just
                # ended: the one written from watching it. Filing the older
                # record over it would replace a right answer with a wrong
                # one. The handle is asked again on the next connect, where
                # the number it reports still has no record to account for it.
                _LOGGER.debug(
                    "%s: keeping the observed record until the handle files "
                    "the session it describes", self.address,
                )
                return

        # A superseded record is an older session, so it must not be dated
        # to now just because a session ended a moment ago: that moment
        # belongs to the session the handle has not filed yet.
        record["started_at"], record["time_source"] = self._session_started_at(
            record, witnessed and not pending, ended_at
        )
        record["superseded"] = pending
        if record["started_at"] is None:
            # The sensor's state is the time the session began - there is no
            # such thing as this record without one. Filing it would mean
            # inventing a time, and everything downstream reads a time as a
            # claim about when somebody brushed. So it is dropped, and tried
            # again on a later connect: the reading that places it fails for
            # a moment at a time, usually because the handle switched off
            # mid-exchange. Not forever, though - a handle whose clock never
            # reads would otherwise run the whole exchange on every connect.
            sid = record.get("session_id")
            self._place_attempts[sid] = self._place_attempts.get(sid, 0) + 1
            _LOGGER.debug(
                "%s: session %s could not be placed in time (attempt %d)",
                self.address, sid, self._place_attempts[sid],
            )
            return
        self._place_attempts.pop(record.get("session_id"), None)
        # Named as the other integration that files a record names it, so a
        # reader has one word to know rather than one per handle.
        record["source"] = "retained_session"
        if self.keeps_history and self.history.add(record):
            self._announce_session(record, backfill=False)
        data = {**(self.data or {}), "last_session": record}
        self.async_set_updated_data(data)
        _LOGGER.info(
            "%s: stored session %d recorded (%ds)",
            self.address, record["session_id"], record["duration"],
        )

    def _settle_pressure(self, record: dict[str, Any]) -> None:
        """Keep a known pressure reading, and count the attempts at one.

        A later fetch of the same session that did not get the reading
        through must not replace the one already held with nothing.
        """
        if not self._keeps_pressure_records:
            return
        sid = record.get("session_id")
        asked = record.pop("pressure_asked", False)
        held = (self.data or {}).get("last_session") or {}
        held_pressure = held.get("pressure") if held.get("session_id") == sid else None
        new_pressure = record.get("pressure")
        if new_pressure and new_pressure.get("status") == "not_kept":
            # The handle files this beside every session it keeps, so saying
            # it has none is it not having filed it yet - right after the
            # session, for one. It counts as a try and is asked for again,
            # rather than written down as gone.
            record.pop("pressure", None)
            new_pressure = None
        if held_pressure and "too_high_seconds" in held_pressure and (
            not new_pressure or "too_high_seconds" not in new_pressure
        ):
            # A reading already held beats a later fetch without one.
            record["pressure"] = held_pressure
            return
        if new_pressure:
            self._pressure_attempts.pop(sid, None)
            return
        if held_pressure:
            record["pressure"] = held_pressure
            return
        if not asked:
            # Not asked for at all - called off by brushing, say - so not a
            # try the handle failed.
            return
        self._pressure_attempts[sid] = self._pressure_attempts.get(sid, 0) + 1
        self._pressure_tried_on_link.add(sid)

    def _start_counterfeit_timer(self) -> None:
        """Start (or restart) the counterfeit detection countdown."""
        self._cancel_counterfeit_timer()
        self._counterfeit_timer_task = self.entry.async_create_background_task(
            self.hass,
            self._counterfeit_timer_fired(),
            "philips_sonicare_counterfeit_timer",
        )

    def _cancel_counterfeit_timer(self) -> None:
        """Cancel any pending counterfeit detection timer."""
        if self._counterfeit_timer_task and not self._counterfeit_timer_task.done():
            self._counterfeit_timer_task.cancel()
        self._counterfeit_timer_task = None

    async def _counterfeit_timer_fired(self) -> None:
        """Fired after COUNTERFEIT_DETECTION_DELAY seconds of continuous brushing."""
        await asyncio.sleep(COUNTERFEIT_DETECTION_DELAY)
        if not self.data:
            return
        # Re-check conditions at fire time
        if not self._looks_counterfeit(self.data):
            return
        brushing_now = (
            self.data.get("brushing_state") == "on"
            or self.data.get("handle_state_value") == 2
        )
        if not brushing_now:
            return
        _LOGGER.warning(
            "%s: no valid brush head serial after %ds with the handle running "
            "— possible counterfeit or missing brush head",
            self.address,
            COUNTERFEIT_DETECTION_DELAY,
        )
        self._counterfeit_detected = True
        self.data["brushhead_counterfeit"] = True
        self._create_counterfeit_issue()
        self.async_set_updated_data(self.data)

    def _create_counterfeit_issue(self) -> None:
        """Raise an HA repair issue for the counterfeit brush head."""
        if not self.entry.options.get(CONF_WARN_COUNTERFEIT, DEFAULT_WARN_COUNTERFEIT):
            return
        from homeassistant.helpers import issue_registry as ir
        device_name = self.entry.data.get("device_name") or self.address
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"brushhead_counterfeit_{self.address}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="brushhead_counterfeit",
            translation_placeholders={"device": device_name},
        )

    def _clear_counterfeit_issue(self) -> None:
        """Remove the counterfeit repair issue."""
        from homeassistant.helpers import issue_registry as ir
        ir.async_delete_issue(
            self.hass, DOMAIN, f"brushhead_counterfeit_{self.address}"
        )

    async def _start_live_monitoring(self) -> None:
        """Persistent live connection with notifications.

        Direct BLE: waits for advertisement (ADV callback; dedup history is
        cleared before each wait, or D-Bus RSSI fallback on HA < 2026.5).
        ESP bridge: waits for ESP "ready" event (device auto-connected).

        Both modes are event-driven — no blind retries.
        """
        MAX_QUICK_RETRIES = 2  # quick retries after unexpected disconnect (Direct BLE only)

        while True:
            # ---- Wait for device to be available ----
            # Direct BLE: wait for ADV/D-Bus signal
            # ESP bridge: skips — connect() sets up listeners, then we wait below
            if not self._is_gateway and not self.transport.is_connected:
                    if self._wake_event.is_set() and self._adv_wake:
                        self._consume_wake()
                        _LOGGER.info("Advertisement already pending — connecting to %s", self.address)
                    else:
                        # A set wake event without _adv_wake is the disconnect
                        # nudge, not a wake. Connecting on it blind-hammers a
                        # brush that just went to sleep (20 s timeouts) while
                        # the dedup guard stays closed — so consume the event
                        # and arm the ADV path instead.
                        self._consume_wake()
                        # Re-open the dedup guard so the next ADV wakes us even
                        # though the payload is identical to the last one seen.
                        self._clear_adv_history()
                        _LOGGER.debug("Waiting for advertisement from %s...", self.address)
                        await self._wake_event.wait()
                        self._consume_wake()
                        _LOGGER.info("Advertisement received — connecting to %s", self.address)

            # ---- Connect and set up live monitoring ----
            async with self._connection_lock:
                link_up = False
                try:
                    # Check if ESP bridge needs resubscription (after ESP restart)
                    if (
                        self.transport.is_connected
                        and self._live_setup_done
                        and isinstance(self.transport, EspBridgeTransport)
                        and self.transport.needs_resubscribe
                    ):
                        _LOGGER.info("%s: ESP bridge requires resubscription", self.address)
                        self.transport.acknowledge_resubscribe()
                        self._live_setup_done = False

                    if self.transport.is_connected and self._live_setup_done:
                        await asyncio.sleep(5)
                        continue

                    def _on_state_change():
                        if self.transport.is_connected:
                            _LOGGER.info("%s: connected", self.address)
                            # Show "initializing" while reading data
                            if self.data:
                                self.data["_connecting"] = True
                            # Wake the loop to set up live monitoring
                            self._wake_event.set()
                        else:
                            _LOGGER.info("%s: disconnected", self.address)
                            # Clear brushing state so Activity shows "off"
                            # Keep handle_state_value so Charging sensor
                            # retains last known state (still on charger)
                            if self.data:
                                self._run_from_last_link = (
                                    self.data.get("handle_state_value")
                                    == HANDLE_STATE_RUNNING
                                )
                                self.data["handle_state"] = "off"
                                self.data["brushing_state"] = None
                                self.data["brushing_state_value"] = None
                                self.data.pop("_connecting", None)
                            # ADVs seen before the drop no longer prove the
                            # brush is awake — it keeps advertising right up
                            # to the link drop when falling asleep (live-
                            # verified), so require a fresh ADV to reconnect.
                            self._adv_wake = False
                            # The handshake state cannot outlive the link it
                            # was negotiated on. Dropping it here — before any
                            # retry runs — is what keeps the next setup from
                            # skipping the handshake and writing a framed
                            # request into a channel that was never opened.
                            if self._use_condor:
                                self._protocol.invalidate_session()
                            # Wake the loop so it observes the disconnect
                            # before the brush reconnects — otherwise the
                            # 5 s poll below can miss the transition
                            # entirely and never re-run live setup.
                            self._wake_event.set()
                        self.async_set_updated_data(self.data)

                    self.transport.set_disconnect_callback(_on_state_change)

                    _LOGGER.info("Establishing live connection to %s...", self.address)
                    await self.transport.connect()
                    link_up = not self._is_gateway

                    # The bridge reports its build environment while the
                    # transport waits for it, before the brush is connected —
                    # check here so the warning shows even if it never is.
                    if self._is_esp_bridge:
                        self._check_bridge_version()
                        self._check_bridge_idf()
                        self._check_bridge_address_resolution()

                    # ESP bridge / MQTT gateway: wait for the brush to connect
                    if self._is_gateway and not self.transport.is_connected:
                        _LOGGER.debug(
                            "%s alive, waiting for the brush to connect for %s...",
                            "ESP bridge" if self._is_esp_bridge else "MQTT gateway",
                            self.address,
                        )
                        self._wake_event.clear()
                        await self._wake_event.wait()
                        self._wake_event.clear()
                        _LOGGER.info(
                            "Brush connected via %s for %s",
                            "ESP bridge" if self._is_esp_bridge else "MQTT gateway",
                            self.address,
                        )

                    # Set notification throttle for ESP bridge
                    if self._is_esp_bridge:
                        throttle_ms = self.entry.options.get(
                            CONF_NOTIFY_THROTTLE, DEFAULT_NOTIFY_THROTTLE
                        )
                        await self.transport.set_notify_throttle(throttle_ms)
                    if self._is_gateway:
                        # Stamp the disconnect counter BEFORE the reads: a
                        # disconnect landing anywhere after this point makes
                        # the wait loop below re-run the whole setup, even
                        # when the brush reconnected too fast for
                        # is_connected to ever read False here.
                        self._setup_disconnect_count = (
                            self.transport.disconnect_count
                        )

                    # Initial refresh + live subscriptions. The two protocols
                    # diverge here — Classic polls char-by-char then starts
                    # CCCD notifications; Condor runs its handshake, does a
                    # framed refresh_all, and subscribes named JSON ports.
                    # Per link, for either protocol.
                    self._unanswered_on_link.clear()
                    if self._use_condor:
                        sub_count = await self._setup_condor_session()
                    else:
                        sub_count = await self._setup_classic_session()
                    if sub_count == 0:
                        raise TransportError("No notifications could be subscribed")
                    self._live_setup_done = True
                    if self.data is None:
                        self.data = {}
                    self.data.pop("_connecting", None)
                    path = self.transport.connection_path
                    if path and self.data.get("connection_path") != path:
                        self.data["connection_path"] = path
                        self.async_set_updated_data(self.data)
                    _LOGGER.info("%s: live monitoring active (%d subscriptions)", self.address, sub_count)
                    # Unconditionally: the issue survives a reload or a
                    # remove/re-add, where this counter starts at zero.
                    self._proxy_encrypt_failures = 0
                    self._clear_proxy_encryption_issue()

                    if self._is_esp_bridge:
                        self._update_bridge_device_version()
                        self._check_bridge_version()
                        self._check_bridge_idf()
                        self._check_bridge_address_resolution()
                        if self.transport.needs_resubscribe:
                            self.transport.acknowledge_resubscribe()

                    # The state read during setup came in before the link
                    # counted as live; a handle on its charger sends nothing
                    # more after that.
                    self._check_charge_keepalive()

                except Exception as err:
                    self._cancel_brushhead_probe()
                    err_msg = str(err).lower()
                    is_unreachable = (
                        "no longer reachable" in err_msg
                        or "connection slot" in err_msg
                        or "timeout" in err_msg
                        # A bridge that stays silent is unreachable, not a
                        # fault worth a warning — same class as the rest.
                        or "did not respond" in err_msg
                        # MQTT gateway: the brush or the gateway went away
                        # during setup — the same as an unreachable brush.
                        or "brush disconnected" in err_msg
                        or "brush not connected" in err_msg
                        or "gateway offline" in err_msg
                    )
                    if link_up and self._on_stock_proxy_condor():
                        # The link was up, so "timeout" here is a GATT
                        # request left unanswered, not an absent brush —
                        # worth a warning (#52: such a loop went unseen).
                        is_unreachable = False
                    if is_unreachable:
                        _LOGGER.debug(
                            "%s: device not reachable: %s", self.address, err
                        )
                    else:
                        _LOGGER.warning(
                            "%s: live monitoring error: %s", self.address, err
                        )
                    if self._use_condor:
                        self._protocol.invalidate_session()
                    else:
                        await self._end_link_tasks()
                    try:
                        await self.transport.disconnect()
                    except Exception:
                        pass

                    if self._is_proxy_encryption_error(err):
                        # No pause: the brush is awake for two or three
                        # minutes at most, and after a lost bond the proxy
                        # drops its key, so the next attempt pairs afresh.
                        self._count_proxy_encryption_failure()

                    if not self._is_gateway:
                        # Direct BLE: quick retries, then wait for ADV
                        for attempt in range(MAX_QUICK_RETRIES):
                            await asyncio.sleep(5)
                            if self._wake_event.is_set():
                                break
                            _LOGGER.debug(
                                "Quick retry %d/%d for %s...",
                                attempt + 1, MAX_QUICK_RETRIES, self.address,
                            )
                            try:
                                await self.transport.connect()
                                break  # success — fall through to setup on next loop
                            except Exception:
                                try:
                                    await self.transport.disconnect()
                                except Exception:
                                    pass
                        # If still not connected, loop back to ADV wait
                    else:
                        # ESP bridge: wait before retrying. The transport
                        # teardown above also drops the status listener, so
                        # the bridge's events cannot reach us here and this
                        # always runs into the timeout — keep it short enough
                        # that a bridge that is still connected gets picked up
                        # again quickly.
                        self._wake_event.clear()
                        _LOGGER.debug(
                            "Waiting for %s for %s...",
                            "ESP bridge ready event" if self._is_esp_bridge
                            else "MQTT gateway",
                            self.address,
                        )
                        try:
                            await asyncio.wait_for(
                                self._wake_event.wait(), timeout=ESP_RETRY_DELAY
                            )
                        except asyncio.TimeoutError:
                            pass
                    continue

            # ---- Connected: wait until disconnect (or ESP reboot) ----
            try:
                while self.transport.is_connected:
                    if (
                        isinstance(self.transport, EspBridgeTransport)
                        and self.transport.needs_resubscribe
                    ):
                        self.transport.acknowledge_resubscribe()
                        _LOGGER.info("%s: ESP bridge rebooted — forcing re-setup", self.address)
                        if self._use_condor:
                            self._protocol.invalidate_session()
                        break

                    # A disconnect we never saw as is_connected == False:
                    # the brush dropped and reconnected between two wakes
                    # of this loop. The bridge restored its subscriptions
                    # itself, but HA still needs the fresh read batch (and
                    # the "_connecting" flag cleared) — re-run live setup.
                    if (
                        self._is_gateway
                        and self.transport.disconnect_count
                        != self._setup_disconnect_count
                    ):
                        _LOGGER.info(
                            "%s: reconnect detected — forcing re-setup",
                            self.address,
                        )
                        # The link is up, but not the one the subscriptions
                        # were made on: taking them back would wait for an
                        # answer to each in vain.
                        if self._use_condor:
                            self._protocol.invalidate_session()
                        break

                    self._wake_event.clear()
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        pass

            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.error("%s: unexpected error in live monitoring: %s", self.address, err)
            finally:
                self._live_setup_done = False
                self._sensor_subscribed = False
                self._cancel_stall_watch()
                self._cancel_brushhead_probe()
                self._stop_charge_keepalive()
                self._timer_last_tick = None
                if not self._use_condor:
                    await self._end_link_tasks()
                if self._use_condor:
                    try:
                        await self._protocol.stop_live_updates()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        await self._protocol.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    await self._protocol.unsubscribe_all()
                _LOGGER.info("%s: live connection ended", self.address)

    def _update_bridge_device_version(self) -> None:
        """Update sw_version on the ESP bridge sub-device."""
        version = self.transport.bridge_version
        if not version:
            return
        device_id = self.entry.data.get(CONF_ADDRESS) or self.entry.data.get(
            "esp_device_name", ""
        )
        dev_reg = dr.async_get(self.hass)
        bridge_device = async_get_own_device(
            dev_reg, f"{device_id}_bridge", self.entry.entry_id
        )
        if bridge_device:
            dev_reg.async_update_device(bridge_device.id, sw_version=version)

    @callback
    def _on_bridge_build_changed(self) -> None:
        """Re-run the build-dependent checks and refresh the build sensor.

        The bridge reports its build fields in info events, which after a
        reflash often arrive only after the live setup already ran its
        checks — without this the repair issues and the ESP Build sensor
        would keep the previous firmware's values.
        """
        self._check_bridge_idf()
        self._check_bridge_address_resolution()
        self.async_update_listeners()

    @callback
    def _on_bridge_identity(self, identity: str, mac: str) -> None:
        """Keep the entry's record of the brush's identity and bond current.

        An entry keyed by the identity stores the bond address the bridge
        uses now, so it still recognises the brush should the bridge stop
        naming the identity (older firmware, lost bond). An entry still keyed
        by its bond address remembers the identity and switches to it at its
        next setup — not now, while its entities are registered.
        """
        data = self.entry.data
        address = (data.get(CONF_ADDRESS) or "").upper()
        updates: dict[str, str] = {}
        if identity == address:
            if mac != address and data.get(CONF_BOND_ADDRESS) != mac:
                updates[CONF_BOND_ADDRESS] = mac
        elif mac == address and data.get(CONF_PENDING_IDENTITY) != identity:
            updates[CONF_PENDING_IDENTITY] = identity
            _LOGGER.info(
                "%s: the bridge reports the toothbrush identity %s; the entry "
                "switches to it at its next start",
                address, identity,
            )
        if updates:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**data, **updates}
            )

    @property
    def bridge_pairing_state(self) -> str | None:
        """State of the pairing between the ESP bridge and the brush.

        None while unknown: the bridge firmware reports nothing, or a brush
        without a bond has not shown yet whether it needs one.
        """
        pairing = getattr(self.transport, "pairing", None)
        if pairing is None:
            return None
        if pairing.paired:
            return "auth_failed" if pairing.fail_count else "paired"
        if self._use_condor or pairing.open_gatt is False:
            return "not_paired"
        return "not_required" if pairing.open_gatt else None

    @callback
    def _on_bridge_pairing(self, pairing: BridgePairing) -> None:
        """Follow the pairing state the bridge reports with each heartbeat."""
        self._check_bridge_pairing(pairing)
        shown = (self.bridge_pairing_state, pairing)
        if shown != self._bridge_pairing_shown:
            self._bridge_pairing_shown = shown
            self.async_update_listeners()

    def _check_bridge_pairing(self, pairing: BridgePairing) -> None:
        """Create or clear the repair issue for a brush to be paired again."""
        # A Classic brush without a bond pairs anew by itself on the next
        # connection. A Condor brush only pairs on request, and with a
        # rotating address the bridge does not even recognise it.
        if self._use_condor and not pairing.paired:
            self._bridge_bond_missing += 1
        else:
            self._bridge_bond_missing = 0
        # Heartbeats repeat the count while the brush sleeps; only a new
        # failure moves the time on.
        if pairing.fail_count != self._bridge_auth_fails:
            now = time.monotonic()
            if not self._bridge_auth_fails or (
                pairing.fail_count < self._bridge_auth_fails
            ):
                self._bridge_auth_fail_first = now
            self._bridge_auth_fail_last = now
            self._bridge_auth_fails = pairing.fail_count

        if self._bridge_bond_missing >= BRIDGE_BOND_MISSING_REPORTS or (
            pairing.fail_count >= BRIDGE_AUTH_FAIL_LINKS
            and self._bridge_auth_fail_last - self._bridge_auth_fail_first
            >= BRIDGE_AUTH_FAIL_SPAN_S
        ):
            if not self._bridge_pairing_issue:
                self._create_bridge_pairing_issue()
        elif (
            # After a restart the bridge has no failures to report, which
            # does not mean the pairing works again.
            pairing.paired
            and pairing.auth_ok
            and self._bridge_pairing_issue is not False
        ):
            self._clear_bridge_pairing_issue()

    def _create_bridge_pairing_issue(self) -> None:
        from homeassistant.helpers import issue_registry as ir

        self._bridge_pairing_issue = True
        esp_name = self.entry.data.get(CONF_ESP_DEVICE_NAME) or ""
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"esp_bridge_pairing_{self.address.lower()}",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            learn_more_url=BRIDGE_PAIRING_ISSUE_URL,
            translation_key="esp_bridge_pairing",
            translation_placeholders={
                "device": self.entry.data.get("device_name") or self.address,
                "esp_device": esp_name,
            },
        )
        _LOGGER.warning(
            "%s: the pairing with ESP bridge %s no longer works — pair the "
            "toothbrush again (Reconfigure in the entry's menu)",
            self.address, esp_name,
        )

    def _clear_bridge_pairing_issue(self) -> None:
        from homeassistant.helpers import issue_registry as ir

        self._bridge_pairing_issue = False
        ir.async_delete_issue(
            self.hass, DOMAIN, f"esp_bridge_pairing_{self.address.lower()}"
        )

    def _check_bridge_address_resolution(self) -> None:
        """Create or clear a repair issue if the bridge cannot follow this brush.

        A brush bonded under a resolvable private address (top bits 01) only
        reconnects if something resolves its next address. Bridges that
        report ``addr_res=ctrl`` leave that to a controller list which
        ESPHome does not set up (esphome/KNOWN_ISSUES.md).
        """
        assert isinstance(self.transport, EspBridgeTransport)
        addr_res = self.transport.addr_res
        if not addr_res:
            return
        issue_id = f"esp_bridge_rotating_address_{self.address.lower()}"
        from homeassistant.helpers import issue_registry as ir
        # The bond address, not the entry's: an entry keyed by the brush's
        # identity never looks rotating.
        bond = self.transport.bond_address or self.address
        try:
            rotating = int(bond.split(":")[0], 16) & 0xC0 == 0x40
        except ValueError:
            rotating = False
        if addr_res == "ctrl" and rotating:
            esp_name = self.entry.data.get(CONF_ESP_DEVICE_NAME) or ""
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                learn_more_url=ROTATING_ADDRESS_ISSUE_URL,
                translation_key="esp_bridge_rotating_address",
                translation_placeholders={
                    "device": self.entry.data.get("device_name") or self.address,
                    "esp_device": esp_name,
                },
            )
            _LOGGER.warning(
                "%s: bonded under a rotating address, but ESP bridge %s "
                "resolves addresses in the controller — it will not reconnect "
                "until the bridge is built with -DCONFIG_BT_BLE_RPA_SUPPORTED=0",
                self.address,
                esp_name,
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _check_bridge_idf(self) -> None:
        """Create or clear a repair issue if the bridge runs an ESP-IDF that loses bonds."""
        assert isinstance(self.transport, EspBridgeTransport)
        idf = self.transport.idf_version
        if not idf:
            return
        esp_name = self.entry.data.get(CONF_ESP_DEVICE_NAME) or self.address
        # One issue per ESP device: every slot on it is affected the same way.
        issue_id = f"esp_bridge_idf_bond_loss_{esp_name.lower()}"
        from homeassistant.helpers import issue_registry as ir
        # esp_get_idf_version() reports e.g. "v5.5.6" or "v5.5.6-dirty".
        release = idf.lstrip("v").split("-")[0]
        # ESPHome 2026.11+ can link a workaround (esphome#22559); the bridge
        # reports whether this build has it.
        if release in IDF_BOND_LOSS_VERSIONS and not self.transport.bond_keys_fix:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                learn_more_url=IDF_BOND_LOSS_ISSUE_URL,
                translation_key="esp_bridge_idf_bond_loss",
                translation_placeholders={
                    "esp_device": esp_name,
                    "idf_version": idf,
                },
            )
            _LOGGER.warning(
                "%s: ESP bridge %s is built with ESP-IDF %s, which loses "
                "bonds after the first reconnect (esp-idf#19286) — update the "
                "bridge component and rebuild, or pin "
                "`esp32: framework: version: 5.5.7` (5.5.5 with PlatformIO)",
                self.address,
                esp_name,
                idf,
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _check_bridge_version(self) -> None:
        """Create or clear a HA repair issue if the ESP bridge firmware is outdated."""
        assert isinstance(self.transport, EspBridgeTransport)
        version = self.transport.bridge_version
        if not version:
            return
        from packaging.version import Version
        try:
            outdated = Version(version) < Version(MIN_BRIDGE_VERSION)
        except Exception:
            _LOGGER.debug("Cannot parse bridge version '%s'", version)
            return
        from homeassistant.helpers import issue_registry as ir
        if outdated:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                "esp_bridge_outdated",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="esp_bridge_outdated",
                translation_placeholders={
                    "version": version,
                    "min_version": MIN_BRIDGE_VERSION,
                },
            )
            _LOGGER.warning(
                "%s: ESP bridge v%s is outdated (minimum: v%s) — "
                "rebuild and flash your ESPHome device",
                self.address,
                version,
                MIN_BRIDGE_VERSION,
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, "esp_bridge_outdated")


    def _make_live_callback(self):
        """Create a single notification callback for all subscribed characteristics."""

        @callback
        def _callback(char_uuid: str, data: bytes):
            if not data:
                return
            self._note_current(char_uuid)

            # Brush head serial notification: detect attach/detach
            removed = False
            if char_uuid == CHAR_BRUSHHEAD_SERIAL and any(data) and (
                self._serial_text(data) != (self.data or {}).get("brushhead_serial")
            ):
                self._head_changes += 1
            if char_uuid == CHAR_BRUSHHEAD_SERIAL and self._brushhead_probe_active:
                # The serial is being read after a connect, and over the
                # bridge every read answer comes here too. Zeros then mean
                # the handle has not scanned the head yet, not that it was
                # taken off; the probe decides. A serial does count: a new
                # one, or the held one while the limit read before the scan
                # was 0 - the head went on, or was scanned, just now.
                held = self.data or {}
                if any(data) and (
                    self._serial_text(data) != held.get("brushhead_serial")
                    or not held.get("brushhead_lifetime_limit")
                ) and not self._brushhead_read_pending:
                    self._cancel_brushhead_probe()
                    self._brushhead_read_pending = True
                    self.hass.async_create_task(self._read_brushhead_chars())
            elif char_uuid == CHAR_BRUSHHEAD_SERIAL:
                if any(b != 0 for b in data):
                    # Non-zero = brush head attached → re-read NFC data
                    if not self._brushhead_read_pending:
                        self._brushhead_read_pending = True
                        self.hass.async_create_task(self._read_brushhead_chars())
                else:
                    # All zeros = brush head removed → clear data
                    self._clear_brushhead_data()
                    removed = True

            old_data = self.data or {}
            new_data = self._process_results({char_uuid: data})
            new_data.pop("_connecting", None)

            # The removal cleared self.data in place, so the comparison below
            # sees no change - publish it anyway, or the entities keep the
            # head that was taken off.
            if new_data == self.data and not removed:
                return  # nothing changed

            if _RAW_LOGGER.isEnabledFor(logging.DEBUG):
                old = self.data or {}
                delta = {
                    k: (old.get(k), v)
                    for k, v in new_data.items()
                    if old.get(k) != v
                }
                if delta:
                    _RAW_LOGGER.debug(
                        "%s: notify %s delta %s",
                        self.address,
                        char_uuid,
                        ", ".join(f"{k}: {ov!r}→{nv!r}" for k, (ov, nv) in delta.items()),
                    )

            self.async_set_updated_data(new_data)
            self._watch_timer(char_uuid, old_data, new_data)

        return _callback

    def _clear_brushhead_data(self) -> None:
        """Clear all brush head data when the head is removed.

        The values describe the head that was on the handle, and a handle
        without one has nothing to describe - keeping them would report a
        head that is lying on the shelf.
        """
        self._head_changes += 1
        self._note_head_on_link(None)
        if not self.data:
            return
        self.data["brushhead_serial"] = None
        self.data["brushhead_nfc_version"] = None
        self.data["brushhead_type"] = None
        self.data["brushhead_date"] = None
        self.data["brushhead_lifetime_limit"] = None
        self.data["brushhead_lifetime_usage"] = None
        self.data["brushhead_wear_pct"] = None
        self.data["brushhead_sessions_left"] = None
        self.data["brushhead_ring_id"] = None
        self.data["brushhead_payload"] = None
        _LOGGER.info("%s: brush head removed — data cleared", self.address)

    @staticmethod
    def _serial_text(raw: bytes) -> str:
        """The brush head serial as the protocol publishes it."""
        return ":".join(f"{b:02X}" for b in raw)

    # Waits before the follow-up reads of the serial when the read on
    # connect came back as zeros: 5 s after the subscribe, then 10 s more.
    # The handle scans the head's tag when it wakes, and the connect
    # regularly comes before that is done; a head put on while the brush
    # slept sends no notification to make up for it.
    _BRUSHHEAD_PROBE_DELAYS = (5.0, 10.0)

    def _start_brushhead_probe(self) -> None:
        self._cancel_brushhead_probe()
        self._brushhead_probe_task = self.entry.async_create_background_task(
            self.hass,
            self._probe_brushhead_after_connect(),
            "philips_sonicare_brushhead_probe",
        )

    def _cancel_brushhead_probe(self) -> None:
        self._brushhead_probe_active = False
        task = self._brushhead_probe_task
        self._brushhead_probe_task = None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _probe_brushhead_after_connect(self) -> None:
        """Read the head serial again until the handle has scanned the tag."""
        try:
            waited = 0.0
            for delay in self._BRUSHHEAD_PROBE_DELAYS:
                await asyncio.sleep(delay)
                waited += delay
                if not self.transport.is_connected:
                    return
                if self._brushhead_read_pending:
                    # A notification or a read answer brought a new serial
                    # and its re-read is on the way.
                    return
                try:
                    raw = (
                        await self._protocol.read_chars([CHAR_BRUSHHEAD_SERIAL])
                    ).get(CHAR_BRUSHHEAD_SERIAL)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug(
                        "%s: brush head serial read after connect failed: %s",
                        self.address, err,
                    )
                    raw = None
                if raw is None:
                    # The read failed, for instance behind a session fetch
                    # on the bridge; the next one may still get through.
                    continue
                if any(raw):
                    _LOGGER.info(
                        "%s: brush head serial read %.0f s after connect",
                        self.address,
                        waited,
                    )
                if not self.transport.is_connected or self._brushhead_read_pending:
                    # Over the bridge the answer also reached the live
                    # callback, which started the re-read.
                    return
                if raw and any(raw):
                    new_data = self._process_results({CHAR_BRUSHHEAD_SERIAL: raw})
                    new_data.pop("_connecting", None)
                    self.async_set_updated_data(new_data)
                    # Limit, usage and the rest may have been read before the
                    # scan as well.
                    self._brushhead_read_pending = True
                    self.hass.async_create_task(self._read_brushhead_chars())
                    return
            # Still zeros: no head on the handle, or one the handle did not
            # scan on this wake. The head held from before stays, as it did
            # before the serial was read on every connect; taking a head off
            # while connected still clears it.
            _LOGGER.debug(
                "%s: no brush head serial %.0f s after connect", self.address, waited
            )
        finally:
            # Only the probe that is current: a cancelled one finishing late
            # must not end the flag of the setup that replaced it.
            if self._brushhead_probe_task is asyncio.current_task():
                self._brushhead_probe_active = False

    # Chars to re-read after brush head attach notification.
    # Four of them (version, limit, usage, ring_id) are enough for a reader
    # that arrives once the handle has finished scanning the head's tag.
    # Over the ESP bridge the first read regularly lands before the scan is
    # done, and the characteristics answer with what they held beforehand -
    # so payload, brush head type and date are re-read as well.
    # Serial is excluded (already in the notification, re-reading loops).
    _BRUSHHEAD_REREAD_CHARS = [
        CHAR_BRUSHHEAD_NFC_VERSION,     # 0x4210
        CHAR_BRUSHHEAD_TYPE,    # 0x4220
        CHAR_BRUSHHEAD_DATE,            # 0x4240
        CHAR_BRUSHHEAD_LIFETIME_LIMIT,  # 0x4280
        CHAR_BRUSHHEAD_LIFETIME_USAGE,  # 0x4290
        CHAR_BRUSHHEAD_PAYLOAD,         # 0x42B0
        CHAR_BRUSHHEAD_RING_ID,         # 0x42C0
    ]

    # Seconds before a re-read that found no lifetime limit is repeated.
    _BRUSHHEAD_RECHECK_DELAY = 2

    @staticmethod
    def _reads_bare_handle(results: dict[str, bytes | None]) -> bool:
        """True when a re-read answered the lifetime limit with 0."""
        raw = results.get(CHAR_BRUSHHEAD_LIFETIME_LIMIT)
        return raw is not None and len(raw) > 0 and not any(raw)

    async def _read_brushhead_chars(self) -> None:
        """Re-read brush head characteristics once the head's tag is scanned."""
        try:
            if not self.transport.is_connected:
                return
            _LOGGER.info("%s: brush head detected — reading NFC data", self.address)
            # Short delay to let the handle finish processing the NFC chip
            await asyncio.sleep(1)
            head = self._head_changes, self._head_on_link
            results = await self._protocol.read_chars(self._BRUSHHEAD_REREAD_CHARS)
            if self._reads_bare_handle(results):
                # Limit 0: either the handle has not finished scanning the
                # tag yet, or there is no head at all - a handle can repeat
                # the old serial right after reporting the head removed.
                # Ask once more before deciding.
                await asyncio.sleep(self._BRUSHHEAD_RECHECK_DELAY)
                if not self.transport.is_connected:
                    return
                head = self._head_changes, self._head_on_link
                results = await self._protocol.read_chars(self._BRUSHHEAD_REREAD_CHARS)
                if self._reads_bare_handle(results):
                    _LOGGER.info(
                        "%s: brush head notification but no head on the handle — data cleared",
                        self.address,
                    )
                    self._clear_brushhead_data()
                    self.async_set_updated_data(dict(self.data or {}))
                    return
            if any(v is not None for v in results.values()):
                new_data = self._process_results(results)
                self.async_set_updated_data(new_data)
                raw = results.get(CHAR_BRUSHHEAD_LIFETIME_USAGE)
                if raw and head == (self._head_changes, self._head_on_link):
                    # Not where the head was swapped while it was being read.
                    self._note_usage_on_link(int.from_bytes(raw[:2], "little"))
                _LOGGER.info("%s: brush head data updated", self.address)
        finally:
            self._brushhead_read_pending = False

    @property
    def adapter_type(self) -> str:
        """Classify the active BLE transport.

        Returned values:

        - ``esp_bridge`` — our custom ESPHome component (proactive
          ``esp_ble_set_encryption()`` on bonded devices)
        - ``direct_ble`` — host BlueZ adapter via bleak (BlueZ encrypts
          proactively when a bond exists)
        - ``stock_proxy`` — stock ESPHome ``bluetooth_proxy`` reached
          via the habluetooth wrapper (Bluedroid lazy encryption)
        - ``unknown`` — not connected, or backend type not recognised

        The distinction matters for setup-time SMP behaviour (Issue #6,
        doff-1): only ``stock_proxy`` needs the eager probe-read before
        the subscribe burst.
        """
        if self._is_esp_bridge:
            return "esp_bridge"
        if self._is_mqtt_gateway:
            return "mqtt_gateway"
        if self._last_adapter_type is not None and not self.transport.is_connected:
            return self._last_adapter_type
        client = getattr(self.transport, "_client", None)
        backend = getattr(client, "_backend", None) if client else None
        if backend is None:
            return self._last_adapter_type or "unknown"
        mod = type(backend).__module__ or ""
        if "bluezdbus" in mod:
            self._last_adapter_type = "direct_ble"
        elif "esphome" in mod:
            self._last_adapter_type = "stock_proxy"
        else:
            return self._last_adapter_type or "unknown"
        return self._last_adapter_type

    def _on_stock_proxy_condor(self) -> bool:
        """True for a Condor brush on a stock Bluetooth proxy (#52)."""
        return (
            self._use_condor
            and not self._is_esp_bridge
            and self.adapter_type == "stock_proxy"
        )

    def _is_proxy_encryption_error(self, err: Exception) -> bool:
        """True for a session over a stock proxy that failed on encryption."""
        # The proxy rejected the pairing itself. Timeouts, link drops and
        # proxies without pairing support raise a plain TransportError and
        # say nothing about the bond, so they do not count here.
        if isinstance(err, ProxyEncryptionError):
            return True
        if not self._on_stock_proxy_condor():
            return False
        # pair() went through but a GATT request still needs encryption.
        msg = str(err).lower()
        return (
            "insufficient encryption" in msg
            or "insufficient authentication" in msg
            or _ATT_ENCRYPTION_ERROR.search(msg) is not None
        )

    def _count_proxy_encryption_failure(self) -> None:
        """Count one more failed encryption, raise the repair issue if due."""
        self._proxy_encrypt_failures += 1
        _LOGGER.warning(
            "%s: could not encrypt the link through the Bluetooth proxy "
            "(%d in a row)",
            self.address,
            self._proxy_encrypt_failures,
        )
        if self._proxy_encrypt_failures >= PROXY_ENCRYPT_ISSUE_AFTER:
            self._create_proxy_encryption_issue()

    def _create_proxy_encryption_issue(self) -> None:
        """Repair issue: the proxy cannot encrypt the link (bond lost or missing)."""
        from homeassistant.helpers import issue_registry as ir
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"stock_proxy_encryption_{self.address.lower()}",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="stock_proxy_encryption",
            translation_placeholders={
                "device": self.entry.data.get("device_name") or self.address,
            },
        )

    def _clear_proxy_encryption_issue(self) -> None:
        from homeassistant.helpers import issue_registry as ir
        ir.async_delete_issue(
            self.hass, DOMAIN, f"stock_proxy_encryption_{self.address.lower()}"
        )

    def _scanner_needs_eager_smp(self) -> bool:
        """True when the active transport is a stock ``bluetooth_proxy``."""
        return self.adapter_type == "stock_proxy"

    async def _eager_smp_probe(self) -> None:
        """Poll-read ``CHAR_HANDLE_STATE`` until it succeeds, signalling
        that SMP has finished and the link is encrypted.

        The first attempt triggers SMP on lazy-encrypt stacks (Bluedroid
        in stock ``bluetooth_proxy``). Each subsequent attempt costs
        one ATT round-trip (~50–100 ms) and either fails again with
        Insufficient-auth (SMP still in flight) or succeeds (SMP done).

        Returning only after a successful read means the regular read
        burst that follows runs against an already-encrypted link, so
        none of the user-facing chars need to retry — and the subscribe
        burst after that is unconditionally safe.

        That read starts nothing when the brush answers "insufficient
        encryption" (0x0F) instead of "insufficient authentication": the
        proxy then has to be asked to pair, or to encrypt with the bond it
        holds (#64). Brushes with an open GATT never get here.

        Capped at a 3 s deadline so a genuinely broken bond doesn't
        hang setup; if we time out we proceed anyway (the ``_setup``
        path's existing per-char failures still apply).
        """
        if not self.transport.is_connected:
            return
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        deadline = t0 + 3.0
        poll_interval = 0.2
        attempt = 0
        pair_asked = False
        while True:
            attempt += 1
            if not self.transport.is_connected:
                _LOGGER.debug(
                    "%s: SMP probe aborted — transport disconnected after "
                    "%d attempt(s)",
                    self.address, attempt,
                )
                return
            value = await self.transport.read_char(CHAR_HANDLE_STATE)
            elapsed_ms = (loop.time() - t0) * 1000
            if value is not None:
                _LOGGER.info(
                    "%s: SMP ready after %d probe(s) in %.0f ms — "
                    "link is encrypted",
                    self.address, attempt, elapsed_ms,
                )
                return
            err_text = (
                self.transport.pop_read_error(CHAR_HANDLE_STATE)
                or "no response"
            )
            if not pair_asked and (
                is_encryption_refusal(err_text)
                or (loop.time() >= deadline and is_auth_refusal(err_text))
            ):
                pair_asked = True
                await self._pair_classic_through_proxy()
                deadline = loop.time() + 3.0
                continue
            if loop.time() >= deadline:
                _LOGGER.warning(
                    "%s: SMP probe didn't succeed within 3 s after %d "
                    "attempt(s) (last error: %s) — proceeding anyway, "
                    "subscribes may fail",
                    self.address, attempt, err_text,
                )
                return
            await asyncio.sleep(poll_interval)

    async def _pair_classic_through_proxy(self) -> None:
        """Encrypt the link of a Classic brush over a stock proxy.

        A pairing the proxy reports as failed ends this connect and counts
        towards the repair issue. Anything else says nothing about the bond
        and leaves the setup to go on as before.
        """
        _LOGGER.info(
            "%s: the toothbrush wants an encrypted link — asking the "
            "Bluetooth proxy for it",
            self.address,
        )
        try:
            await self.transport.pair(timeout=PROXY_PAIR_TIMEOUT)
        except ProxyEncryptionError:
            raise
        except TransportError as err:
            _LOGGER.warning("%s: %s", self.address, err)

    async def _select_routine_records(self) -> None:
        """Point the storage counters back at sessions before reading them.

        The session count and the newest id describe whichever kind of record
        is selected. A link that dropped in the middle of fetching a pressure
        recording leaves that kind selected, and the handle then reports how
        many recordings it keeps instead of how many sessions - a drop the
        session count would carry into its history as a reset.
        """
        try:
            if self._keeps_pressure_records:
                await self.transport.write_char(
                    CHAR_SESSION_TYPE, bytes([SESSION_RECORD_ROUTINE])
                )
        except Exception as err:  # noqa: BLE001 - only costs the guard
            _LOGGER.debug("%s: could not select session records: %s",
                          self.address, err)
        finally:
            self._session_records_selected = True

    # ── Values in the order they were current ───────────────────────────────
    # Subscriptions come ahead of most reads, so a value can be reported while
    # a read of it, asked for earlier, is still on its way. Whatever was
    # reported or read since a read began is newer than its answer.
    _value_seq = 0
    _value_seen: dict[str, int] | None = None
    # Heads put on, taken off or swapped. What was read of one is not taken
    # for the next.
    _head_changes = 0

    def _note_current(self, char_uuid: str) -> None:
        if self._value_seen is None:
            self._value_seen = {}
        self._value_seq += 1
        self._value_seen[char_uuid] = self._value_seq

    async def _read_current(self, chars: list[str]) -> dict[str, bytes | None]:
        """Read values and publish those not overtaken meanwhile.

        Returns the answers as they came, overtaken ones included.
        """
        began, head = self._value_seq, self._head_changes
        results = await self._protocol.read_chars(chars)
        seen = self._value_seen or {}
        current = {
            uuid: raw for uuid, raw in results.items()
            if raw is not None and seen.get(uuid, 0) <= began
            and (head == self._head_changes or uuid not in (
                CHAR_BRUSHHEAD_LIFETIME_LIMIT, CHAR_BRUSHHEAD_LIFETIME_USAGE))
        }
        if current:
            for uuid in current:
                self._note_current(uuid)
            new_data = self._process_results(current)
            new_data.pop("_connecting", None)
            self.async_set_updated_data(new_data)
        return results

    # ── Setting up a link ───────────────────────────────────────────────────
    # Whether the brush runs comes first, then what a running brush shows,
    # then the rest. On a link that has just come up a single read has taken
    # over a second, and reading everything ahead of the subscriptions left
    # the countdown standing for half a minute.
    #
    # Until the head's serial was asked for, a missing one says nothing.
    _head_serial_asked = True
    # Until the session records are selected, the storage counters may
    # describe another kind of record.
    _session_records_selected = True

    # Bridges without a queue of their own lose the answer to a read that
    # meets a subscribe still under way.
    OLD_BRIDGE_SUBSCRIBE_PAUSE_S = 1.0

    async def _setup_classic_session(self) -> int:
        """Set up a Classic link: subscriptions, then the values not reported.

        Returns the count of successful subscriptions so the caller can fail
        the session if the device answered nothing.
        """
        self._live_setup_event = event = asyncio.Event()
        try:
            return await self._set_up_classic_link()
        finally:
            event.set()

    async def _set_up_classic_link(self) -> int:
        # What the last link left. Its callback is no use on this one: a brush
        # found running by the first read would have its sensor stream
        # subscribed with it, and again further down. A proxy refuses the
        # second subscribe and the stream is never stopped.
        self._live_cb = None
        self._sensor_subscribed = False
        self._timer_last_tick = None
        self._value_seen = None
        self._forget_link_head()
        self._session_records_selected = not self._keeps_pressure_records
        self._head_serial_asked = False
        self._cancel_counterfeit_timer()
        self._cancel_brushhead_probe()
        # A recording that did not come on the last link is worth asking for
        # again.
        self._pressure_tried_on_link.clear()

        if self._scanner_needs_eager_smp():
            _LOGGER.info(
                "%s: stock bluetooth_proxy detected — polling SMP probe "
                "until link is encrypted",
                self.address,
            )
            await self._eager_smp_probe()
        else:
            _LOGGER.debug(
                "%s: transport handles encryption proactively — skipping "
                "eager SMP probe",
                self.address,
            )

        answered: set[str] = set()

        async def read(chars: list[str]) -> dict[str, bytes | None]:
            results = await self._read_current(
                [c for c in chars if c not in answered])
            answered.update(u for u, raw in results.items() if raw is not None)
            return results

        await read([c for c in STATE_CHARS if c in self._live_chars])
        subscribed = await self._start_state_notifications()

        subscribed += await self._subscribe_live(ROUTINE_CHARS)
        routine = [c for c in ROUTINE_CHARS if c in self._live_chars]
        if not self.entry.data.get("model") and CHAR_MODEL_NUMBER in self._poll_chars:
            routine.append(CHAR_MODEL_NUMBER)
        await read(routine)

        async with self._link_lock:
            await self._select_routine_records()
            await self._set_handle_clock()

        reads_serial = CHAR_BRUSHHEAD_SERIAL in self._live_chars
        serial_before = (self.data or {}).get("brushhead_serial")
        self._brushhead_probe_active = reads_serial
        subscribed += await self._subscribe_live(
            [CHAR_LATEST_SESSION_ID, CHAR_BRUSHHEAD_SERIAL])
        # The serial last, as _live_chars has it. Along with it whatever did
        # not answer further up.
        results = await read(list(self._live_chars))
        self._head_serial_asked = True
        if self.data:
            # A brush already running without a serial: the countdown was
            # held back until here.
            self._update_counterfeit(self.data, self.data)
        _LOGGER.info("%s: initial data read complete", self.address)

        connected = bool(subscribed) and self.transport.is_connected
        if reads_serial:
            self._after_connect_serial_read(results, serial_before, probe=connected)
        if connected:
            self._start_backfill()
            self._start_device_details(answered)
        return subscribed

    async def _subscribe_live(self, chars: list[str]) -> int:
        """Subscribe the live callback to those of ``chars`` that report."""
        if self._live_cb is None or not self.transport.is_connected:
            # Without a callback the link was gone when the setup got to the
            # state, and a new one needs a setup of its own.
            return 0
        count = await self._protocol.subscribe_notifications(
            [c for c in chars if c in self._notify_chars], self._live_cb)
        if (self._is_esp_bridge
                and not getattr(self.transport, "queues_operations", True)):
            await asyncio.sleep(self.OLD_BRIDGE_SUBSCRIBE_PAUSE_S)
        return count

    # ── Values that hardly ever change ──────────────────────────────────────
    # Model, firmware, settings, error registers: kept over a restart, so none
    # of them is worth a wait while somebody brushes.
    # On as many links, one try each: a brush falling asleep stops answering
    # before its link is gone.
    DEVICE_DETAILS_TRIES = 3
    DEVICE_DETAILS_PAUSE_S = 1.0

    def _device_details_missing(self, asked: set[str]) -> list[str]:
        # The head's own details are read when its serial is new or they are
        # missing, see _after_connect_serial_read.
        return [
            c for c in self._poll_chars
            if c not in self._live_chars and c not in BRUSHHEAD_CHARS
            and c not in self._device_details_read and c not in asked
            and self._device_details_tries.get(c, 0) < self.DEVICE_DETAILS_TRIES
        ]

    def _start_device_details(self, answered: set[str]) -> None:
        if self._full_read_done:
            return
        self._device_details_read |= answered
        self._device_details_task = self.entry.async_create_background_task(
            self.hass, self._read_device_details(),
            "philips_sonicare_device_details",
        )

    def _in_session(self) -> bool:
        """Brushing or paused, or the session just over still to be fetched."""
        data = self.data or {}
        return (
            data.get("brushing_state") in ("on", "pause")
            or data.get("handle_state_value") == HANDLE_STATE_RUNNING
            or bool(self._session_task and not self._session_task.done())
        )

    async def _read_device_details(self) -> None:
        """Read the device details in the gaps, a few at a time.

        Stops for a session and carries on after it, on this link or the
        next. A bridge answers a block in one go; elsewhere a block is a
        single read, so that a session starting meanwhile waits for no more.
        """
        await self._live_notifications_set_up()
        size = 6 if self._is_esp_bridge else 1
        asked: set[str] = set()
        while (self.transport.is_connected
               and (missing := self._device_details_missing(asked))):
            if self._in_session():
                await asyncio.sleep(self.DEVICE_DETAILS_PAUSE_S)
                continue
            async with self._link_lock:
                if self._in_session():
                    continue
                results = await self._read_current(missing[:size])
            if not self.transport.is_connected:
                return
            asked.update(missing[:size])
            for uuid in missing[:size]:
                if results.get(uuid) is not None:
                    self._device_details_read.add(uuid)
                else:
                    self._device_details_tries[uuid] = (
                        self._device_details_tries.get(uuid, 0) + 1)
        if (self.transport.is_connected
                and not self._device_details_missing(set())):
            self._full_read_done = True
            _LOGGER.info("%s: device details read", self.address)

    async def _end_link_tasks(self) -> None:
        """Stop what was still asking the handle when the link ended.

        A fetch left waiting for its answer would keep the link lock for up
        to a minute, and the next link's sensor stream with it.
        """
        tasks = [
            t for t in (self._session_task, self._backfill_task,
                        self._device_details_task)
            if t is not None and not t.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=5)

    def _after_connect_serial_read(
        self,
        results: dict[str, bytes | None],
        serial_before: str | None,
        *,
        probe: bool,
    ) -> None:
        """Act on the head serial read on connect."""
        raw = results.get(CHAR_BRUSHHEAD_SERIAL)
        if raw and any(raw):
            self._brushhead_probe_active = False
            limit = results.get(CHAR_BRUSHHEAD_LIFETIME_LIMIT)
            held = self.data or {}
            stale = (
                self._serial_text(raw) != serial_before
                or (limit is not None and len(limit) > 0 and not any(limit))
                # Only read on the first connect after a start: empty when
                # that read came while no head was on, or before the scan.
                or not held.get("brushhead_nfc_version")
                or not held.get("brushhead_date")
            )
            # Another head than the one held, limit and usage read before the
            # scan was done, or the rest of the head never read for this
            # one: read the rest of the head again.
            if stale and not self._brushhead_read_pending:
                self._brushhead_read_pending = True
                self.hass.async_create_task(self._read_brushhead_chars())
            return
        if not probe:
            # No link to read again on.
            self._brushhead_probe_active = False
            return
        # Zeros, or a read that failed (a slow link can drop the last reads
        # of the batch): read the serial again shortly.
        self._start_brushhead_probe()
        # _start_brushhead_probe cancels and so clears the flag first.
        self._brushhead_probe_active = True

    async def _setup_condor_session(self) -> int:
        """Condor protocol setup: run the framed handshake, subscribe the
        ports that report, then read the others.

        The handle answers a subscribe with the port's values, so whether it
        is brushing comes with the first two. Which ports it has is known
        from an earlier connect; without that everything is read first, as
        asking for one it does not have costs a full timeout.

        Returns the number of ports that successfully subscribed —
        callers treat zero as a fatal session error just like Classic's
        subscription count.
        """
        if self._scanner_needs_eager_smp():
            # Stock bluetooth_proxy: Bluedroid never encrypts on its own,
            # so the handshake's first CCCD write fails with Insufficient
            # Encryption (ATT 0x0F) on every reconnect (#52). With a bond
            # on the proxy, pair() only starts encryption.
            _LOGGER.info(
                "%s: stock bluetooth_proxy — encrypting the link before "
                "the Condor handshake",
                self.address,
            )
            await self.transport.pair(timeout=PROXY_PAIR_TIMEOUT)
        await self._protocol.connect()

        self._forget_link_head()
        self._head_serial_asked = False
        self._cancel_counterfeit_timer()
        self._connected_latest_id = None
        self._condor_setting_up = True
        self._condor_stopped = False
        try:
            return await self._set_up_condor_link()
        finally:
            self._condor_setting_up = False
            self._head_serial_asked = True

    # While set, what follows the end of a session waits for the setup.
    _condor_setting_up = False
    _condor_stopped = False

    def _on_condor_state(self, state: dict[str, Any]) -> None:
        """Take in what a port held when it was subscribed."""
        if self._connected_latest_id is None:
            # Sessions above the newest at connect were filed while connected.
            self._connected_latest_id = state.get("latest_session_id")
        new_data = self._apply_parsed(state)
        new_data.pop("_connecting", None)
        self.async_set_updated_data(new_data)

    async def _set_up_condor_link(self) -> int:
        ports = self.entry.data.get(CONF_CONDOR_PORTS)
        subscribe_first = bool(ports) and not self._is_mqtt_gateway
        if subscribe_first:
            self._protocol.enumerated_ports = {
                prod: list(names) for prod, names in ports.items()}
            await self._protocol.start_live_updates(
                self._on_condor_delta, self._on_condor_state)

        initial = await self._protocol.refresh_all()
        if initial:
            new_data = self._apply_parsed(initial)
            new_data.pop("_connecting", None)
            self.async_set_updated_data(new_data)
            if not self._full_read_done:
                self._full_read_done = True
                _LOGGER.info(
                    "%s: Condor refresh_all complete (%d keys)",
                    self.address, len(initial),
                )
            else:
                _LOGGER.info("%s: Condor refresh_all complete", self.address)

        if self._connected_latest_id is None:
            self._connected_latest_id = (self.data or {}).get("latest_session_id")
        if self.keeps_history:
            # Set as on a Classic handle, so the sessions it files from now
            # on carry the date.
            await self._set_handle_clock()
        if not subscribe_first:
            await self._protocol.start_live_updates(
                self._on_condor_delta, self._on_condor_state)
        self._head_serial_asked = True
        if self.data:
            # Held back until the head's port was read.
            self._update_counterfeit(self.data, self.data)

        sub_count = len(getattr(self._protocol, "_subscribed_ports", []))
        if sub_count and (self.data or {}).get("brushing_state") == "on":
            # Still in the session the last link was lost in: no change of
            # state will start the stream.
            self._sensor_wanted = True
            await self._subscribe_sensor_data()
        self._condor_setting_up = False
        if sub_count and self._condor_stopped:
            self._after_condor_stop()
        elif sub_count:
            self._set_clock_once_filed()
            self._start_backfill()
        # Last, not first: this can schedule a reload, and a reload that lands
        # between the subscribes above would tear down a half-built session.
        # Only from a session that actually came up: one without a single
        # subscription failed, and what it enumerated is not trustworthy.
        if sub_count:
            self._learn_condor_ports()

        return sub_count

    def _learn_condor_ports(self) -> None:
        """Persist the enumerated port set, so entity creation can follow it.

        Entities are built in ``async_setup_entry`` from data that exists
        before the first connection, while the port list only exists after
        one. Writing it into the entry closes that gap for the next setup;
        when the gate outcome changes, the entry is reloaded once so it
        takes effect now rather than at the next restart.
        """
        proto = self._protocol
        if not getattr(proto, "enumeration_complete", False):
            return
        observed = {
            prod: sorted(ports) for prod, ports in proto.enumerated_ports.items()
        }
        if not observed.get(CONDOR_DEVICE_PRODUCT):
            # The device product carries every entity; an enumeration without
            # it says nothing about the handle.
            return

        self._note_observed_brushhead(observed)

        stored = self.entry.data.get(CONF_CONDOR_PORTS)
        if stored == observed:
            self._pending_condor_ports = None
            return

        # Before anything was learned the entry runs on the service gate, which
        # behaves as if every gating port were there. A first observation that
        # lacks one would remove entities, so it needs the second look too.
        baseline = stored if stored is not None else {
            CONDOR_DEVICE_PRODUCT: list(CONDOR_GATING_PORTS)
        }
        if _condor_ports_shrink(baseline, observed):
            # Growing is safe: a port that answered exists. Shrinking is the
            # destructive direction — it removes entities — and refresh_all
            # keeps going after a failed GetPorts, so a session that died
            # mid-enumeration looks exactly like a smaller handle. Require the
            # same reduced set twice before acting on it.
            #
            # The pending candidate is deliberately not persisted: a restart
            # resetting it only delays a removal, never causes a wrong one.
            if self._pending_condor_ports != observed:
                self._pending_condor_ports = observed
                _LOGGER.debug(
                    "%s: Condor port set shrank, waiting for a second "
                    "observation before removing entities (%s)",
                    self.address, observed,
                )
                return

        self._pending_condor_ports = None
        gate_changed = _condor_gate_signature(stored) != _condor_gate_signature(
            observed
        )
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, CONF_CONDOR_PORTS: observed}
        )
        _LOGGER.info("%s: learned Condor port set %s", self.address, observed)
        if not gate_changed:
            return
        # Two deliberate choices here. Not entry.async_create_task: the reload
        # unloads this entry and would cancel a task owned by it. And not
        # eager_start: this runs partway through session setup, and an eager
        # task would begin tearing the entry down before the subscribes that
        # follow this call have run.
        self.hass.async_create_task(
            self.hass.config_entries.async_reload(self.entry.entry_id),
            name=f"philips_sonicare reload {self.address} for learned ports",
            eager_start=False,
        )

    def _note_observed_brushhead(self, observed: dict[str, list[str]]) -> None:
        """Stop counterfeit detection once a handle shows it has no BrushHead.

        Entity removal waits for a second observation, because removing is
        destructive. Not running a check is not: a complete enumeration
        without the port is enough to stop warning about a brush head the
        handle cannot report. Otherwise an upgraded HX6600 raised a
        counterfeit warning in the session before its port set was written
        (#34).
        """
        if not self._has_brushhead:
            return
        services = {s.lower() for s in self.entry.data.get(CONF_SERVICES, [])}
        if SVC_BRUSHHEAD.lower() in services:
            return
        if CONDOR_PORT_BRUSHHEAD in observed.get(CONDOR_DEVICE_PRODUCT, []):
            return
        self._has_brushhead = False
        self._cancel_counterfeit_timer()
        was_flagged = self._counterfeit_detected or bool(
            self.data and self.data.get("brushhead_counterfeit")
        )
        self._counterfeit_detected = False
        self._counterfeit_cleanup_done = True
        self._clear_counterfeit_issue()
        if was_flagged and self.data:
            self.async_set_updated_data(
                {**self.data, "brushhead_counterfeit": False}
            )

    @callback
    def _on_condor_delta(self, delta: dict[str, Any]) -> None:
        """Route a Condor ChangeIndication delta into ``coordinator.data``.

        Runs in the HA event loop from the BLE notification callback —
        safe to call ``async_set_updated_data`` inline.
        """
        if not delta:
            return
        old = self.data or {}
        new_data = self._apply_parsed(delta)
        new_data.pop("_connecting", None)
        if new_data == self.data:
            return
        self.async_set_updated_data(new_data)
        if not self.keeps_history:
            return
        stopped = (old.get("brushing_state") == "on"
                   and new_data.get("brushing_state") != "on")
        if self._condor_setting_up:
            # The setup sets the clock and then fetches what is missing.
            self._condor_stopped |= stopped
            return
        latest, before = new_data.get("latest_session_id"), old.get("latest_session_id")
        if stopped:
            self._after_condor_stop()
        elif isinstance(latest, int) and (not isinstance(before, int) or latest > before):
            self._set_clock_once_filed()
            self._start_backfill()

    # Newest session when setting the clock was put off.
    _clock_deferred_id: int | None = None

    def _set_clock_once_filed(self) -> None:
        """Set a clock put off for a session, once the handle has filed it.

        The motor standing still is not enough: it does so in a pause too,
        and a session stopped early is filed only seconds later. A clock moved
        before that lands inside the session. One that is never filed leaves
        the clock to the next session or connect.
        """
        data = self.data or {}
        latest, before = data.get("latest_session_id"), self._clock_deferred_id
        if (not getattr(self, "_clock_deferred", False)
                or data.get("brushing_state") == "on"
                or not isinstance(latest, int)
                or (isinstance(before, int) and latest == before)):
            return
        self.entry.async_create_background_task(
            self.hass, self._set_deferred_clock(), "philips_sonicare_clock")

    def _after_condor_stop(self) -> None:
        self._set_clock_once_filed()
        # A session was filed, or the motor stopped - whichever the handle
        # reports first, the other may come while a fetch would still be held
        # back by the session. After the motor stops the handle is left a
        # moment: requests sent while it winds the session down were measured
        # going unanswered.
        self.entry.async_create_background_task(
            self.hass, self._backfill_after_session(),
            "philips_sonicare_backfill_settle")

    # How long a Condor handle is left after its motor stops.
    CONDOR_SETTLE_S = 3.0

    async def _backfill_after_session(self) -> None:
        await asyncio.sleep(self.CONDOR_SETTLE_S)
        if self.transport.is_connected:
            self._start_backfill()

    async def _set_deferred_clock(self) -> None:
        # Left a moment, as before the fetch.
        await asyncio.sleep(self.CONDOR_SETTLE_S)
        if not self.transport.is_connected or not self._clock_deferred:
            return
        async with self._link_lock:
            await self._set_handle_clock()

    async def _start_state_notifications(self) -> int:
        """Subscribe to whether the brush runs, and to its sensors if it does.

        Returns the number of successful subscriptions.
        """
        if not self.transport.is_connected:
            return 0

        self._live_cb = self._make_live_callback()
        self._sensor_subscribed = False
        running = self._is_running(self.data or {})
        # Running as read: the timer's first step, which can come before the
        # last subscribe is through, is no reason to read the state again.
        self._timer_last_tick = time.monotonic() if running else None
        count = await self._subscribe_live(STATE_CHARS)
        if count and self._is_running(self.data or {}):
            # If it ended before the subscribe, no timer step will ever come
            # to say so.
            self._arm_stall_watch()

        # Already in a session: no change of state will start the stream.
        if (self.data or {}).get("brushing_state") == "on":
            self._sensor_wanted = True
            await self._subscribe_sensor_data()

        return count

    # ── Timer watch ───────────────────────────────────────────────────────
    # The handle state, the brushing state and the two session ids are
    # reported once, when they change. A change that falls between the
    # connect read and the subscribe is in neither and stays missing until
    # the value changes again. Seen in the field: started three seconds after
    # the connect, the timer counted up live while the handle stayed
    # "standby" for the whole session. The timer is the one value reported
    # every second while the motor runs, so it tells when the others are
    # due: its first step after a rest means a session (re)started, and no
    # step for a while in a running session means it ended. Either way the
    # four are read once.
    STATE_REREAD_CHARS = (
        CHAR_HANDLE_STATE,
        CHAR_BRUSHING_STATE,
        CHAR_SESSION_ID,
        CHAR_LATEST_SESSION_ID,
    )
    TIMER_STALL_SECONDS = 3.0

    _timer_last_tick: float | None = None
    _stall_task: asyncio.Task | None = None
    _state_read_pending = False

    @staticmethod
    def _is_running(data: dict[str, Any]) -> bool:
        """Brushing, by the brushing state, or by the handle where it has none."""
        state = data.get("brushing_state")
        if state is not None:
            return state == "on"
        return data.get("handle_state_value") == HANDLE_STATE_RUNNING

    @callback
    def _watch_timer(
        self, char_uuid: str, old: dict[str, Any], new: dict[str, Any]
    ) -> None:
        if self._use_condor:
            return
        if char_uuid == CHAR_BRUSHING_TIME:
            if new.get("brushing_time") == old.get("brushing_time"):
                return
            now = time.monotonic()
            last = self._timer_last_tick
            self._timer_last_tick = now
            if last is None or now - last > self.TIMER_STALL_SECONDS:
                self._request_state_read("timer started")
            self._arm_stall_watch()
            return
        if self._is_running(new) and not self._is_running(old):
            self._arm_stall_watch()

    def _arm_stall_watch(self) -> None:
        self._cancel_stall_watch()
        self._stall_task = self.entry.async_create_background_task(
            self.hass, self._stall_watch(), "philips_sonicare_timer_stall"
        )

    def _cancel_stall_watch(self) -> None:
        task = self._stall_task
        self._stall_task = None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _stall_watch(self) -> None:
        await asyncio.sleep(self.TIMER_STALL_SECONDS)
        self._stall_task = None
        # Once per stall: only the next timer step arms it again.
        if self._is_running(self.data or {}):
            await self._read_state("timer stalled")

    def _request_state_read(self, reason: str) -> None:
        if self._state_read_pending:
            return
        self._state_read_pending = True
        self.entry.async_create_background_task(
            self.hass, self._read_state(reason, claimed=True),
            "philips_sonicare_state_read",
        )

    async def _read_state(self, reason: str, *, claimed: bool = False) -> None:
        if not claimed:
            if self._state_read_pending:
                return
            self._state_read_pending = True
        try:
            chars = [c for c in self.STATE_REREAD_CHARS if c in self._live_chars]
            if not chars or not self.transport.is_connected:
                return
            try:
                await self._read_current(chars)
            except Exception as err:  # noqa: BLE001 - notifications still come
                _LOGGER.debug("%s: state read (%s) failed: %s",
                              self.address, reason, err)
                return
            _LOGGER.debug("%s: state read (%s)", self.address, reason)
        finally:
            self._state_read_pending = False

    def _compute_sensor_enable_mask(self) -> int:
        """Compute sensor enable bitmask from options."""
        options = self.entry.options
        mask = 0
        if options.get(CONF_SENSOR_PRESSURE, DEFAULT_SENSOR_PRESSURE):
            mask |= SENSOR_ENABLE_PRESSURE
        if options.get(CONF_SENSOR_TEMPERATURE, DEFAULT_SENSOR_TEMPERATURE):
            mask |= SENSOR_ENABLE_TEMPERATURE
        if options.get(CONF_SENSOR_GYROSCOPE, DEFAULT_SENSOR_GYROSCOPE):
            mask |= SENSOR_ENABLE_GYROSCOPE
        return mask

    # Whether a session is running, for a stream still being set up.
    _sensor_wanted = True

    async def _subscribe_sensor_data(self) -> None:
        """Enable sensors and subscribe to sensor data stream."""
        async with self._link_lock:
            await self._subscribe_sensor_data_locked()

    async def _subscribe_sensor_data_locked(self) -> None:
        if self._sensor_subscribed or not self.transport.is_connected:
            return
        # Classic delivers the stream through the char callback; Condor routes
        # it through the change-indication callback set at connect, so it does
        # not need ``_live_cb``.
        if not self._use_condor and not self._live_cb:
            return
        mask = self._compute_sensor_enable_mask()
        if mask == 0:
            _LOGGER.debug("%s: all sensors disabled in options — skipping sensor subscribe", self.address)
            return
        if await self._protocol.start_sensor_stream(mask, self._live_cb):
            self._sensor_subscribed = True
            _LOGGER.info("%s: sensor data stream subscribed (session active)", self.address)
            if not self._sensor_wanted:
                # The session ended while the stream was being set up, when
                # there was nothing to stop yet.
                await self._unsubscribe_sensor_data_locked()

    async def _unsubscribe_sensor_data(self) -> None:
        """Unsubscribe from sensor data stream and disable sensors."""
        async with self._link_lock:
            await self._unsubscribe_sensor_data_locked()

    async def _unsubscribe_sensor_data_locked(self) -> None:
        if not self._sensor_subscribed:
            return
        await self._protocol.stop_sensor_stream()
        self._sensor_subscribed = False
        _LOGGER.info("%s: sensor data stream unsubscribed (session ended)", self.address)

    async def _stop_all_notifications(self) -> None:
        """Stop all GATT notifications."""
        await self._protocol.unsubscribe_all()

    async def async_set_brushing_mode(self, mode_key: str) -> None:
        """Write the selected brushing mode to the toothbrush."""
        await self._protocol.set_brushing_mode(mode_key)
        self.data["brushing_mode"] = mode_key
        self.async_set_updated_data(self.data)

    async def async_set_intensity(self, intensity_key: str) -> None:
        """Write the selected intensity to the toothbrush."""
        await self._protocol.set_intensity(intensity_key)
        self.data["intensity"] = intensity_key
        self.async_set_updated_data(self.data)

    async def async_read_settings(self) -> int:
        """Read the settings bitmask."""
        return await self._protocol.read_settings_bitmask()

    # A handle on its charger goes to sleep after a while (a 7100 after one
    # minute), and the link drops with it. The Sonicare app keeps a Prestige
    # awake there by reading the handle clock and setting it again every
    # 20 s, for at most 10 minutes from the moment the handle reports
    # charging (the app's limit; this one's is CHARGE_KEEPALIVE_LIMIT).
    # Tried here on every model for now, to learn which ones it keeps awake.
    CHARGE_KEEPALIVE_INTERVAL = 20.0
    # How far a dated clock may be off and still be set again here; one
    # further off - a Kids clock behind by the UTC offset, say - is left to
    # the next connect, which keeps its books first.
    CHARGE_KEEPALIVE_CLOCK_SPAN = 60
    # Seconds per charging spell; None: as long as the handle keeps charging.
    # The handles seen end the link after about 20 minutes on the charger
    # anyway - this keeps the reads and clock writes from going on beyond
    # that where one does not.
    CHARGE_KEEPALIVE_LIMIT: float | None = 20 * 60

    _keepalive_task: asyncio.Task | None = None
    _keepalive_spent = False

    def _charging_on_link(self) -> bool:
        # The MQTT gateway runs its own link to the brush; direct Bluetooth
        # and the ESP bridge both carry the reads.
        if self._is_mqtt_gateway or not self.transport.is_connected:
            return False
        if not self._live_setup_done:
            return False
        return (self.data or {}).get("handle_state_value") == HANDLE_STATE_CHARGING

    @callback
    def _check_charge_keepalive(self) -> None:
        """Start the keepalive when the handle starts charging, end it when it stops.

        Started once per charging spell: after its 20 minutes the handle is
        left to sleep, until it reports something other than charging (or
        reconnects) and starts charging again.
        """
        if not self._charging_on_link():
            self._stop_charge_keepalive()
            return
        if self._keepalive_spent:
            return
        self._keepalive_spent = True
        _LOGGER.debug("%s: charging - keeping the link awake (limit %s s)",
                      self.address, self.CHARGE_KEEPALIVE_LIMIT)
        self._keepalive_task = self.entry.async_create_background_task(
            self.hass, self._charge_keepalive(), "philips_sonicare_charge_keepalive"
        )

    def _stop_charge_keepalive(self) -> None:
        self._keepalive_spent = False
        task = self._keepalive_task
        self._keepalive_task = None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _charge_keepalive(self) -> None:
        limit = self.CHARGE_KEEPALIVE_LIMIT
        deadline = None if limit is None else time.monotonic() + limit
        reads = 0
        while True:
            await asyncio.sleep(self.CHARGE_KEEPALIVE_INTERVAL)
            current = self._keepalive_task
            if current is not None and current is not asyncio.current_task():
                # Stopped from within this task and started again since: the
                # new one keeps the link awake, this one would run beside it.
                break
            if not self._charging_on_link():
                break
            if not self._link_lock.locked():
                # Busy otherwise (a session fetch): that traffic keeps the
                # link awake just as well.
                try:
                    await self._read_handle_time()
                    reads += 1
                    await self._refresh_charging_battery()
                except Exception as err:  # noqa: BLE001 - next round tries again
                    _LOGGER.debug("%s: keepalive read failed: %s", self.address, err)
            if deadline is not None and time.monotonic() >= deadline:
                _LOGGER.debug("%s: charging keepalive ended, the handle may sleep",
                              self.address)
                break
        _LOGGER.debug("%s: charging keepalive stopped after %d reads",
                      self.address, reads)
        if self._keepalive_task is asyncio.current_task():
            self._keepalive_task = None

    async def _refresh_charging_battery(self) -> None:
        """Read the battery level again while the handle charges.

        A Classic handle sends no battery notifications: the level read on
        connect would stand still on the charger. A Condor handle reports
        it on its own.
        """
        if self._use_condor:
            return
        raw = await self.transport.read_char(CHAR_BATTERY_LEVEL)
        if not raw:
            return
        level = bytes(raw)[0]
        if (self.data or {}).get("battery") == level:
            return
        data = dict(self.data or {})
        data["battery"] = level
        self.async_set_updated_data(data)

    async def _read_handle_time(self) -> None:
        """Read the handle clock and write it back, as the app does.

        The app reads the clock and then sets it to the time, every round.
        Here it is written back only while it already shows the date and
        is right within a minute: a clock still counting from zero, or
        set wrong, is left to :meth:`_set_handle_clock` on the next connect,
        which first writes down how its old count places the sessions filed
        on it.
        """
        if self._use_condor:
            props = await self._protocol.get_props("1", "Sonicare")
            clock = props.get("HandleTime") if isinstance(props, dict) else None
        else:
            raw = await self.transport.read_char(CHAR_HANDLE_TIME)
            clock = (int.from_bytes(bytes(raw)[:4], "little")
                     if raw and len(raw) >= 4 else None)
        if not isinstance(clock, int) or clock < HANDLE_CLOCK_DATE_MIN:
            return
        now = int(time.time())
        if abs(clock - now) > self.CHARGE_KEEPALIVE_CLOCK_SPAN:
            return
        if self._clock_deferred or self._open_running_skew(self.data):
            # Put off for a session, and books are kept of when it is set.
            return
        await self._write_handle_clock(now)

    async def async_write_settings_bit(self, bit_mask: int, enabled: bool) -> None:
        """Toggle a single bit in the settings bitmask."""
        await self._protocol.write_settings_bit(bit_mask, enabled)

    async def async_shutdown(self) -> None:
        """Called on unload - clean up everything."""
        self._cancel_counterfeit_timer()
        self._cancel_stall_watch()
        self._cancel_brushhead_probe()
        self._stop_charge_keepalive()
        if self._backfill_task and not self._backfill_task.done():
            self._backfill_task.cancel()
        if self._device_details_task and not self._device_details_task.done():
            self._device_details_task.cancel()
        if self.keeps_history:
            await self.history.async_flush()

        if self._unsub_adv_debug:
            self._unsub_adv_debug()
            self._unsub_adv_debug = None

        if self._dbus_bus:
            self._dbus_bus.disconnect()
            self._dbus_bus = None

        if self._use_condor:
            try:
                await self._protocol.stop_live_updates()
            except Exception:  # noqa: BLE001
                pass
            try:
                await self._protocol.disconnect()
            except Exception:  # noqa: BLE001
                pass
        else:
            await self._protocol.unsubscribe_all()

        if self._live_task:
            self._live_task.cancel()
            try:
                await self._live_task
            except asyncio.CancelledError:
                pass

        await self.transport.disconnect()
        if isinstance(self.transport, EspBridgeTransport):
            self.transport.stop_pairing_watch()
