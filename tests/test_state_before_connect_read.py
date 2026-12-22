"""Handle state, brushing state and time are published ahead of the connect read.

The connect read asks for one value at a time and is published as a whole.
On a link that has just come up it has taken over half a minute, and
Activity said "initializing" for all of it while the brush was running.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble import coordinator as coord_mod
from custom_components.philips_sonicare_ble.const import (
    CHAR_BATTERY_LEVEL,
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
    HANDLE_STATE_CHARGING,
    HANDLE_STATE_RUNNING,
    LIVE_READ_CHARS,
    SVC_BRUSHHEAD,
    SVC_ROUTINE,
    SVC_SENSOR,
    SVC_SONICARE,
    TRANSPORT_ESP_BRIDGE,
)

HANDLE_STATE_STANDBY = 1


class Protocol:
    """Answers reads and keeps the order they were asked in."""

    def __init__(self, values: dict[str, bytes | None]):
        self.values = values
        self.batches: list[list[str]] = []

    async def read_chars(self, uuids):
        self.batches.append(list(uuids))
        return {u: self.values.get(u) for u in uuids}


def _coordinator(values, data=None, live_chars=None):
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c.address = "AA:BB:CC:DD:EE:FF"
    c.data = {"_connecting": True, **(data or {})}
    c._protocol = Protocol(values)
    c._live_chars = list(LIVE_READ_CHARS if live_chars is None else live_chars)
    c.published = []
    c.steps = []
    c._counterfeit_timer_task = None

    def process(results):
        new = dict(c.data)
        if results.get(CHAR_HANDLE_STATE) is not None:
            new["handle_state_value"] = results[CHAR_HANDLE_STATE][0]
        if results.get(CHAR_BRUSHING_STATE) is not None:
            new["brushing_state"] = (
                "on" if results[CHAR_BRUSHING_STATE][0] == 2 else "off"
            )
        return new

    def publish(new):
        c.data = new
        c.published.append(dict(new))
        c.steps.append("publish")

    c._process_results = process
    c.async_set_updated_data = publish
    return c


EARLY = [CHAR_HANDLE_STATE, CHAR_BRUSHING_STATE, CHAR_BRUSHING_TIME]

RUNNING = {CHAR_HANDLE_STATE: bytes([HANDLE_STATE_RUNNING]),
           CHAR_BRUSHING_STATE: bytes([2])}


async def test_a_running_brush_is_published_ahead_of_the_connect_read():
    c = _coordinator(RUNNING)
    await c._report_state_first()

    assert c._protocol.batches == [EARLY]
    [published] = c.published
    assert published["brushing_state"] == "on"
    assert "_connecting" not in published


async def test_standby_is_published_and_stays_initializing():
    """The other values are not read yet."""
    c = _coordinator({CHAR_HANDLE_STATE: bytes([HANDLE_STATE_STANDBY]),
                      CHAR_BRUSHING_STATE: bytes([0])})
    await c._report_state_first()

    [published] = c.published
    assert published["handle_state_value"] == HANDLE_STATE_STANDBY
    assert published["_connecting"] is True


async def test_charging_is_published_and_stays_initializing():
    c = _coordinator({CHAR_HANDLE_STATE: bytes([HANDLE_STATE_CHARGING]),
                      CHAR_BRUSHING_STATE: bytes([0])})
    await c._report_state_first()

    [published] = c.published
    assert published["handle_state_value"] == HANDLE_STATE_CHARGING
    assert published["_connecting"] is True


async def test_a_handle_without_a_brushing_state_is_asked_for_its_handle_state_only():
    c = _coordinator(
        {CHAR_HANDLE_STATE: bytes([HANDLE_STATE_RUNNING])},
        live_chars=[CHAR_BATTERY_LEVEL, CHAR_HANDLE_STATE],
    )
    await c._report_state_first()

    assert c._protocol.batches == [[CHAR_HANDLE_STATE]]
    assert c.published[0]["handle_state_value"] == HANDLE_STATE_RUNNING


async def test_no_answer_publishes_nothing_and_stays_initializing():
    c = _coordinator({})
    await c._report_state_first()

    assert c.published == []
    assert c.data["_connecting"] is True


async def test_a_session_held_from_the_last_link_waits_for_the_connect_read():
    c = _coordinator(RUNNING, data={"brushing_state": "on"})
    await c._report_state_first()

    assert c._protocol.batches == []
    assert c.published == []


async def test_the_state_is_published_before_the_clock_and_the_connect_read():
    c = _coordinator(RUNNING)
    c._full_read_done = True
    c._live_cb = None
    c._brushhead_probe_task = None
    c._brushhead_probe_active = False
    c._pressure_tried_on_link = set()
    c._scanner_needs_eager_smp = lambda: False

    async def select():
        c.steps.append("select records")

    async def clock():
        c.steps.append("clock")

    async def notifications():
        return 0

    c._select_routine_records = select
    c._set_handle_clock = clock
    c._start_all_notifications = notifications
    await c._setup_classic_session()

    assert c.steps[:3] == ["publish", "select records", "clock"]
    assert c._protocol.batches == [
        EARLY,
        list(LIVE_READ_CHARS),
    ]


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
        if uuid == CHAR_ROUTINE_LENGTH:  # only in the connect read
            during_read.append({
                k: c.data[k] for k in
                ("brushing_state", "pressure", "pressure_alarm", "pressure_state")
            })
        return await read_char(uuid)

    transport.read_char = note
    await c._setup_classic_session()
    await hass.async_block_till_done()

    assert during_read == [{
        "brushing_state": "on", "pressure": None,
        "pressure_alarm": None, "pressure_state": None,
    }]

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
        if uuid == CHAR_ROUTINE_LENGTH:  # only in the connect read
            during_read.append(countdown.native_value)
        return await read_char(uuid)

    transport.read_char = note
    await c._setup_classic_session()
    await hass.async_block_till_done()

    assert during_read == [115]
    assert c._session_peak == 5
