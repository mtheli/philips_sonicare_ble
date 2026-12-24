"""A reconnect to a running brush: what shows before everything is read."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble import coordinator as coord_mod
from custom_components.philips_sonicare_ble.const import (
    CHAR_BRUSHHEAD_SERIAL,
    CHAR_BRUSHING_STATE,
    CHAR_BRUSHING_TIME,
    CHAR_HANDLE_STATE,
    CHAR_ROUTINE_LENGTH,
    CHAR_SENSOR_DATA,
    CONF_ADDRESS,
    CONF_ESP_DEVICE_NAME,
    CONF_SERVICES,
    CONF_TRANSPORT_TYPE,
    DOMAIN,
    HANDLE_STATE_RUNNING,
    SVC_BRUSHHEAD,
    SVC_ROUTINE,
    SVC_SENSOR,
    SVC_SONICARE,
    TRANSPORT_ESP_BRIDGE,
)

HANDLE_STATE_STANDBY = 1


# ---------------------------------------------------------------------------
# A reconnect, with the real _process_results
# ---------------------------------------------------------------------------


class ProxyTransport:
    """Refuses a second subscribe to a characteristic, as a stock ESPHome
    Bluetooth proxy does."""

    is_connected = True
    disconnect_count = 0

    def __init__(self, values: dict[str, bytes]):
        self.values = values
        self.subscribed: dict[str, object] = {}
        self.refused: list[str] = []

    head_listed = True

    def has_characteristic(self, uuid):
        return self.head_listed

    async def read_char(self, uuid):
        return self.values.get(uuid)

    async def write_char(self, uuid, data) -> None:
        pass

    async def subscribe(self, uuid, cb) -> None:
        if uuid in self.subscribed:
            self.refused.append(uuid)
            raise RuntimeError("already subscribed")
        self.subscribed[uuid] = cb

    async def unsubscribe(self, uuid) -> None:
        self.subscribed.pop(uuid, None)

    async def unsubscribe_all(self) -> None:
        self.subscribed.clear()

    async def disconnect(self) -> None:
        pass


def _reconnecting(hass, values, extra_services=()):
    """A coordinator whose last link ended with the brush at standby."""
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ADDRESS: "AA:BB:CC:DD:EE:FF",
            CONF_TRANSPORT_TYPE: TRANSPORT_ESP_BRIDGE,
            CONF_ESP_DEVICE_NAME: "sonicare-bridge",
            CONF_SERVICES: [
                SVC_SONICARE, SVC_ROUTINE, SVC_SENSOR, *extra_services
            ],
            "model": "HX9911",
        },
    )
    entry.add_to_hass(hass)
    transport = ProxyTransport(values)
    c = PhilipsSonicareCoordinator(hass, entry, transport)
    c.async_set_updated_data = MagicMock(
        side_effect=lambda data: setattr(c, "data", data)
    )
    c._scanner_needs_eager_smp = lambda: False
    c._select_routine_records = AsyncMock()
    c._set_handle_clock = AsyncMock()
    c._start_backfill = MagicMock()
    c._arm_stall_watch = MagicMock()
    c._file_observed_session = MagicMock()
    c._start_session_end_task = MagicMock()

    # As the last link left it.
    c.data.update(
        _connecting=True,
        handle_state_value=HANDLE_STATE_STANDBY,
        handle_state="standby",
        brushing_state="off",
    )
    c._full_read_done = True
    c._live_cb = c._make_live_callback()
    c._sensor_subscribed = False
    return c, transport


async def test_a_reconnect_to_a_running_brush_subscribes_the_sensor_stream_once(hass):
    c, transport = _reconnecting(hass, {
        CHAR_HANDLE_STATE: bytes([HANDLE_STATE_RUNNING]),
        CHAR_BRUSHING_STATE: bytes([1]),
    })
    last_link_cb = c._live_cb

    await c._setup_classic_session()
    await hass.async_block_till_done()

    assert transport.refused == []
    assert transport.subscribed[CHAR_SENSOR_DATA] is c._live_cb
    assert c._live_cb is not last_link_cb
    assert c._sensor_subscribed is True
    assert c.data["brushing_state"] == "on"
    assert "_connecting" not in c.data

    # The session ends: the stream is stopped.
    c._live_cb(CHAR_BRUSHING_STATE, bytes([0]))
    await hass.async_block_till_done()

    assert CHAR_SENSOR_DATA not in transport.subscribed
    assert c._sensor_subscribed is False


@pytest.mark.parametrize(
    ("serial", "warned"),
    [(bytes.fromhex("04A15C32F08011D0"), False), (bytes(8), True)],
    ids=["genuine head", "no serial"],
)
async def test_the_counterfeit_countdown_waits_for_the_head_serial(
    hass, monkeypatch, serial, warned
):
    """The serial is the last value of a connect read that takes longer than
    the countdown. Only a head without one is warned about, and only after
    the read."""
    c, transport = _reconnecting(
        hass,
        {
            CHAR_HANDLE_STATE: bytes([HANDLE_STATE_RUNNING]),
            CHAR_BRUSHING_STATE: bytes([1]),
            CHAR_BRUSHHEAD_SERIAL: serial,
        },
        extra_services=[SVC_BRUSHHEAD],
    )
    monkeypatch.setattr(coord_mod, "COUNTERFEIT_DETECTION_DELAY", 0.01)
    c._create_counterfeit_issue = MagicMock()
    c._after_connect_serial_read = MagicMock()
    read_char = transport.read_char
    warned_during_read = []

    async def slow_serial(uuid):
        if uuid == CHAR_BRUSHHEAD_SERIAL:
            await asyncio.sleep(0.1)
            warned_during_read.append(c._create_counterfeit_issue.called)
        return await read_char(uuid)

    transport.read_char = slow_serial

    await c._setup_classic_session()
    assert warned_during_read == [False]
    await asyncio.sleep(0.1)

    assert c._create_counterfeit_issue.called is warned
    c._cancel_counterfeit_timer()


async def test_a_missing_serial_characteristic_is_no_counterfeit(hass, monkeypatch):
    """A table without 4230 says nothing about the head (#69)."""
    c, transport = _reconnecting(
        hass,
        {
            CHAR_HANDLE_STATE: bytes([HANDLE_STATE_RUNNING]),
            CHAR_BRUSHING_STATE: bytes([1]),
        },
        extra_services=[SVC_BRUSHHEAD],
    )
    transport.head_listed = False
    monkeypatch.setattr(coord_mod, "COUNTERFEIT_DETECTION_DELAY", 0.01)
    c._create_counterfeit_issue = MagicMock()
    c._after_connect_serial_read = MagicMock()

    await c._setup_classic_session()
    await asyncio.sleep(0.1)

    c._create_counterfeit_issue.assert_not_called()
    assert c._counterfeit_timer_task is None


PRESSED_TOO_HARD = bytes.fromhex("01000000680102")


async def test_the_last_sessions_pressure_is_not_shown_for_a_new_one(hass):
    """Neither on a reconnect to a running brush, where the first sensor frame
    only comes after the connect read, nor for a second session on the link."""
    c, transport = _reconnecting(hass, {
        CHAR_HANDLE_STATE: bytes([HANDLE_STATE_RUNNING]),
        CHAR_BRUSHING_STATE: bytes([1]),
    })
    c.data.update(pressure=360, pressure_alarm=2, pressure_state="too_high")
    read_char = transport.read_char
    during_read = []

    async def note(uuid):
        if uuid == CHAR_ROUTINE_LENGTH:  # after the state
            during_read.append({
                k: c.data[k] for k in
                ("brushing_state", "pressure", "pressure_alarm", "pressure_state")
            })
        return await read_char(uuid)

    transport.read_char = note
    await c._setup_classic_session()
    await hass.async_block_till_done()

    assert during_read[0] == {
        "brushing_state": "on", "pressure": None,
        "pressure_alarm": None, "pressure_state": None,
    }

    # A reading of this session stays while it runs.
    c._live_cb(CHAR_SENSOR_DATA, PRESSED_TOO_HARD)
    c._live_cb(CHAR_BRUSHING_STATE, bytes([1]))
    assert c.data["pressure_alarm"] == 2

    c._live_cb(CHAR_BRUSHING_STATE, bytes([0]))
    await hass.async_block_till_done()
    c._live_cb(CHAR_BRUSHING_STATE, bytes([1]))
    assert c.data["brushing_state"] == "on"
    assert c.data["pressure_alarm"] is None
    await hass.async_block_till_done()


async def test_the_countdown_is_this_sessions_before_the_connect_read(hass):
    """The last session ran its 120 s, this one is 5 s old."""
    from custom_components.philips_sonicare_ble.sensor import (
        SonicareRoutineCountdownSensor,
    )
    c, transport = _reconnecting(hass, {
        CHAR_HANDLE_STATE: bytes([HANDLE_STATE_RUNNING]),
        CHAR_BRUSHING_STATE: bytes([1]),
        CHAR_BRUSHING_TIME: (5).to_bytes(2, "little"),
        CHAR_ROUTINE_LENGTH: (120).to_bytes(2, "little"),
    })
    c.data.update(brushing_time=120, routine_length=120)
    countdown = SonicareRoutineCountdownSensor(c, c.entry)
    read_char = transport.read_char
    during_read = []

    async def note(uuid):
        if uuid == CHAR_ROUTINE_LENGTH:  # after the state
            during_read.append(countdown.native_value)
        return await read_char(uuid)

    transport.read_char = note
    await c._setup_classic_session()
    await hass.async_block_till_done()

    assert during_read == [115]
    assert c._session_peak == 5
