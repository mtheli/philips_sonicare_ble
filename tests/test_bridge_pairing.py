"""Pairing state an ESP bridge reports (firmware >= 1.17.0, #55).

The heartbeat says whether the bridge holds a bond and how many connections
in a row failed to encrypt. The coordinator turns that into the Pairing
sensor and into a repair issue once the brush has to be paired again.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble import coordinator as coord_mod
from custom_components.philips_sonicare_ble import sensor as sensor_mod
from custom_components.philips_sonicare_ble.const import SVC_CONDOR
from custom_components.philips_sonicare_ble.coordinator import (
    BRIDGE_AUTH_FAIL_SPAN_S,
    PhilipsSonicareCoordinator,
)
from custom_components.philips_sonicare_ble.transport import (
    BridgePairing,
    EspBridgeTransport,
)

IDENTITY = "24:E5:AA:92:32:F9"
BOND = "5E:6C:30:FC:02:CE"
ISSUE = f"esp_bridge_pairing_{IDENTITY.lower()}"


@pytest.fixture
def issues(monkeypatch):
    active: dict[str, dict] = {}
    monkeypatch.setattr(
        ir, "async_create_issue",
        lambda hass, domain, issue_id, **kw: active.__setitem__(issue_id, kw),
    )
    monkeypatch.setattr(
        ir, "async_delete_issue",
        lambda hass, domain, issue_id: active.pop(issue_id, None),
    )
    return active


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(
        coord_mod, "time",
        SimpleNamespace(monotonic=lambda: now.value, time=lambda: now.value),
    )
    return now


def _coordinator(condor=True):
    coord = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    coord.hass = None
    coord.address = IDENTITY
    coord.entry = SimpleNamespace(
        data={"esp_device_name": "atom-lite", "device_name": "Series 7100"}
    )
    coord._use_condor = condor
    coord._bridge_pairing_shown = None
    coord._bridge_pairing_issue = None
    coord._bridge_bond_missing = 0
    coord._bridge_auth_fails = 0
    coord._bridge_auth_fail_first = coord._bridge_auth_fail_last = 0.0
    coord.async_update_listeners = MagicMock()
    transport = EspBridgeTransport.__new__(EspBridgeTransport)
    transport._detected_mac = IDENTITY
    transport._bond_address = BOND
    transport.set_pairing_callback(coord._on_bridge_pairing)
    coord.transport = transport
    return coord


def _beat(coord, times=1, **fields):
    for _ in range(times):
        coord.transport._note_pairing(fields)


# --- parsing ---------------------------------------------------------------

def test_old_firmware_reports_nothing(issues) -> None:
    coord = _coordinator()
    _beat(coord, status="heartbeat", ble_connected="false")
    assert coord.transport.pairing is None
    assert coord.bridge_pairing_state is None
    assert issues == {}


def test_fields_are_parsed() -> None:
    assert BridgePairing.from_event({
        "paired": "true", "auth_fail_count": "2", "auth_fail_reason": "0x61",
        "auth_ok": "false", "open_gatt": "false",
    }) == BridgePairing(True, 2, "0x61", False, False)


def test_open_gatt_survives_a_bridge_restart() -> None:
    before = BridgePairing.from_event({"paired": "false", "open_gatt": "true"})
    assert BridgePairing.from_event({"paired": "false"}, before).open_gatt is True


# --- state -----------------------------------------------------------------

@pytest.mark.parametrize(("condor", "fields", "state"), [
    (True, {"paired": "true"}, "paired"),
    (True, {"paired": "true", "auth_fail_count": "1"}, "auth_failed"),
    (True, {"paired": "false"}, "not_paired"),
    (False, {"paired": "false", "open_gatt": "true"}, "not_required"),
    (False, {"paired": "false", "open_gatt": "false"}, "not_paired"),
    # Not seen since the bridge started: may be a brush without pairing.
    (False, {"paired": "false"}, None),
])
def test_state(issues, condor, fields, state) -> None:
    coord = _coordinator(condor)
    _beat(coord, **fields)
    assert coord.bridge_pairing_state == state


def test_listeners_only_run_on_changes(issues) -> None:
    coord = _coordinator()
    _beat(coord, 4, paired="true", auth_ok="true")
    assert coord.async_update_listeners.call_count == 1
    _beat(coord, 2, paired="true", auth_ok="false", auth_fail_count="1")
    assert coord.async_update_listeners.call_count == 2


# --- repair issue ----------------------------------------------------------

def test_missing_condor_bond_raises_after_three_reports(issues) -> None:
    coord = _coordinator()
    _beat(coord, 2, paired="false")
    assert issues == {}
    _beat(coord, paired="false")
    assert issues[ISSUE]["translation_key"] == "esp_bridge_pairing"
    assert "KNOWN_ISSUES.md#" in issues[ISSUE]["learn_more_url"]
    assert issues[ISSUE]["translation_placeholders"] == {
        "device": "Series 7100", "esp_device": "atom-lite",
    }
    _beat(coord, paired="true", auth_ok="true")
    assert issues == {}


def test_missing_classic_bond_raises_nothing(issues) -> None:
    # A Classic brush pairs anew by itself, a Kids HX63xx needs no pairing.
    coord = _coordinator(condor=False)
    _beat(coord, 10, paired="false", open_gatt="false")
    assert issues == {}


@pytest.mark.parametrize("condor", [True, False])
def test_failures_in_one_session_raise_nothing(issues, clock, condor) -> None:
    coord = _coordinator(condor)
    for count in range(1, 9):
        _beat(coord, paired="true", auth_ok="false", auth_fail_count=str(count))
        clock.value += 15
    assert issues == {}
    _beat(coord, paired="true", auth_ok="true", auth_fail_count="0")
    clock.value += BRIDGE_AUTH_FAIL_SPAN_S
    _beat(coord, paired="true", auth_ok="false", auth_fail_count="3")
    assert issues == {}


def test_sleep_after_a_bad_session_raises_nothing(issues, clock) -> None:
    coord = _coordinator()
    for count in (1, 2, 3):
        _beat(coord, paired="true", auth_ok="false", auth_fail_count=str(count))
        clock.value += 15
    for _ in range(500):  # asleep: the bridge repeats its last count
        _beat(coord, paired="true", auth_ok="false", auth_fail_count="3")
        clock.value += 60
    assert issues == {}
    _beat(coord, paired="true", auth_ok="false", auth_fail_count="4")
    assert ISSUE in issues


def test_issue_of_the_previous_run_needs_a_success_to_clear(issues) -> None:
    issues[ISSUE] = {}
    coord = _coordinator()
    _beat(coord, 3, paired="true", auth_fail_count="0")
    assert ISSUE in issues
    _beat(coord, paired="true", auth_fail_count="0", auth_ok="true")
    assert issues == {}


def test_two_failures_raise_nothing_however_long(issues, clock) -> None:
    # A brush that sleeps after two failures: nothing new was tried.
    coord = _coordinator()
    for _ in range(100):
        _beat(coord, paired="true", auth_ok="false", auth_fail_count="2")
        clock.value += 60
    assert issues == {}


def test_lasting_failures_raise_and_a_success_clears(issues, clock) -> None:
    coord = _coordinator()
    _beat(coord, paired="true", auth_ok="false", auth_fail_count="2")
    clock.value += 8 * 3600
    _beat(coord, paired="true", auth_ok="false", auth_fail_count="3")
    assert ISSUE in issues
    # The bridge restarted: no failure to report is no success.
    _beat(coord, 5, paired="true", auth_fail_count="0")
    assert ISSUE in issues
    _beat(coord, paired="true", auth_fail_count="0", auth_ok="true")
    assert issues == {}


# --- events ----------------------------------------------------------------

@pytest.fixture
async def live():
    """Coordinator whose transport has its status listener attached."""
    listeners = []

    def listen(name, cb):
        listeners.append(entry := (name, cb))
        return lambda: listeners.remove(entry)

    def send(**data):
        for name, cb in list(listeners):
            if name == "esphome.philips_sonicare_ble_status":
                cb(SimpleNamespace(data=data))

    coord = _coordinator()
    transport = EspBridgeTransport(MagicMock(), BOND, "atom-lite", "slot")
    transport._hass.bus.async_listen = listen
    transport._detected_mac = IDENTITY
    transport.set_bond_address(BOND)
    transport.set_pairing_callback(coord._on_bridge_pairing)
    coord.transport = transport
    transport._wait_for_bridge = AsyncMock()  # nothing answers here
    await transport.connect()
    yield coord, send
    await transport.disconnect()
    transport.stop_pairing_watch()
    assert listeners == []


async def test_heartbeat_without_identity_still_counts(issues, live) -> None:
    # With the bond gone, the bridge names only the old bond address.
    coord, send = live
    for _ in range(3):
        send(status="heartbeat", mac=BOND, ble_connected="false", paired="false")
    assert coord.bridge_pairing_state == "not_paired"
    assert ISSUE in issues


async def test_reports_count_between_two_attempts(issues, live) -> None:
    # The live loop disconnects the transport while it waits to try again.
    coord, send = live
    lost = {"status": "heartbeat", "mac": BOND, "paired": "false"}
    send(**lost)
    await coord.transport.disconnect()
    send(**lost)
    await coord.transport.connect()
    assert ISSUE not in issues  # one listener, so each report counts once
    send(**lost)
    assert ISSUE in issues


async def test_other_brush_is_ignored(issues, live) -> None:
    coord, send = live
    send(status="heartbeat", mac="AA:AA:AA:AA:AA:AA", paired="false")
    send(status="unpaired", mac="00:00:00:00:00:00",
         previous_mac="AA:AA:AA:AA:AA:AA")
    assert coord.transport.pairing is None


async def test_unpaired_slot_shows_at_once(issues, live) -> None:
    coord, send = live
    send(status="heartbeat", mac=BOND, peer_identity=IDENTITY, paired="true")
    assert coord.bridge_pairing_state == "paired"
    send(status="unpaired", mac="00:00:00:00:00:00", previous_mac=BOND)
    assert coord.bridge_pairing_state == "not_paired"


# --- sensor ----------------------------------------------------------------

def test_sensor_appears_with_the_first_report(monkeypatch) -> None:
    monkeypatch.setattr(
        sensor_mod, "SonicareBridgePairingSensor", lambda c, e: "sensor"
    )
    listeners = []

    def add_listener(cb):
        listeners.append(cb)
        return lambda: listeners.remove(cb)

    coord = SimpleNamespace(
        transport=SimpleNamespace(pairing=None), async_add_listener=add_listener
    )
    unload = []
    entry = SimpleNamespace(async_on_unload=unload.append)
    added = []
    sensor_mod._add_pairing_sensor_once_reported(coord, entry, added.extend)
    listeners[0]()
    assert added == []
    coord.transport.pairing = BridgePairing(True)
    listeners[0]()
    assert added == ["sensor"]
    assert listeners == []
    unload[0]()  # nothing left to remove


def test_sensor_attributes() -> None:
    sensor = sensor_mod.SonicareBridgePairingSensor.__new__(
        sensor_mod.SonicareBridgePairingSensor
    )
    sensor.coordinator = SimpleNamespace(
        bridge_pairing_state="auth_failed",
        transport=SimpleNamespace(pairing=BridgePairing(True, 2, "0x61", False)),
    )
    assert sensor.native_value == "auth_failed"
    assert sensor.extra_state_attributes == {
        "failed_connections": 2, "last_failure": "0x61",
    }


async def test_protocol_comes_from_the_entry(hass, issues) -> None:
    # A brush with a rotating address never connects without its bond, so
    # nothing here may depend on a connection.
    entry = MockConfigEntry(
        domain="philips_sonicare_ble", unique_id=IDENTITY,
        data={
            "transport_type": "esp_bridge", "address": IDENTITY,
            "bond_address": BOND, "esp_device_name": "atom_lite",
            "esp_bridge_id": "slot", "services": [SVC_CONDOR],
        },
    )
    entry.add_to_hass(hass)
    transport = EspBridgeTransport(hass, IDENTITY, "atom_lite", "slot")
    coord = PhilipsSonicareCoordinator(hass, entry, transport)
    _beat(coord, 3, paired="false")
    assert coord.bridge_pairing_state == "not_paired"
    assert ISSUE in issues
