"""What a connect asks of a Classic handle, and in which order.

Whether the brush runs comes first, then what a running brush shows, then the
rest; what hardly ever changes waits until nobody is brushing. Values are
reported while others are still being read, so an answer that was overtaken
must not put an old value back.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble.const import (
    CHAR_AVAILABLE_ROUTINE_IDS,
    CHAR_BATTERY_LEVEL,
    CHAR_BRUSHHEAD_LIFETIME_LIMIT,
    CHAR_BRUSHHEAD_LIFETIME_USAGE,
    CHAR_BRUSHHEAD_SERIAL,
    CHAR_BRUSHING_MODE,
    CHAR_BRUSHING_STATE,
    CHAR_BRUSHING_TIME,
    CHAR_FIRMWARE_REVISION,
    CHAR_HANDLE_STATE,
    CHAR_HANDLE_TIME,
    CHAR_INTENSITY,
    CHAR_LATEST_SESSION_ID,
    CHAR_MODEL_NUMBER,
    CHAR_SENSOR_DATA,
    CHAR_SESSION_COUNT,
    CHAR_SESSION_TYPE,
    CONF_ADDRESS,
    CONF_SERVICES,
    DOMAIN,
    LIVE_READ_CHARS,
    NOTIFICATION_CHARS,
    POLL_READ_CHARS,
    SVC_BATTERY,
    SVC_BRUSHHEAD,
    SVC_DEVICE_INFO,
    SVC_DIAGNOSTIC,
    SVC_EXTENDED,
    SVC_ROUTINE,
    SVC_SENSOR,
    SVC_SONICARE,
    SVC_STORAGE,
)
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)

from .test_kids_lost_link import KidsTransport

HEAD = bytes.fromhex("04A15C32F08011")
OTHER_HEAD = bytes.fromhex("04B26D43A19122")
DETAILS = [c for c in POLL_READ_CHARS if c not in LIVE_READ_CHARS]
STATE = [CHAR_HANDLE_STATE, CHAR_BRUSHING_STATE, CHAR_BRUSHING_TIME]


def _u16(value: int) -> bytes:
    return value.to_bytes(2, "little")


class Handle:
    """Answers one operation after another and keeps what it was asked."""

    disconnect_count = 0

    def __init__(self, *, running: bool) -> None:
        self.is_connected = True
        self.values = {
            CHAR_HANDLE_STATE: bytes([2 if running else 1]),
            CHAR_BRUSHING_STATE: bytes([1 if running else 0]),
            CHAR_BRUSHING_TIME: _u16(5 if running else 0),
            CHAR_BRUSHING_MODE: bytes([0]),
            CHAR_INTENSITY: bytes([1]),
            CHAR_BATTERY_LEVEL: bytes([80]),
            CHAR_LATEST_SESSION_ID: _u16(100),
            CHAR_SESSION_COUNT: _u16(50),
            CHAR_BRUSHHEAD_SERIAL: HEAD,
            CHAR_BRUSHHEAD_LIFETIME_LIMIT: _u16(21600),
            CHAR_BRUSHHEAD_LIFETIME_USAGE: _u16(1000),
            CHAR_FIRMWARE_REVISION: b"1.15.4",
            CHAR_MODEL_NUMBER: b"HX992X",
            CHAR_HANDLE_TIME: int(time.time()).to_bytes(4, "little"),
        }
        for uuid in DETAILS:
            self.values.setdefault(uuid, bytes([1]))
        self.log: list[tuple[str, str]] = []
        self.subscribed: dict[str, object] = {}
        # Called with (kind, uuid) while that operation is under way.
        self.during = lambda kind, uuid: None

    async def _do(self, kind, uuid):
        self.log.append((kind, uuid))
        answer = self.values.get(uuid)
        await asyncio.sleep(0)
        self.during(kind, uuid)
        await asyncio.sleep(0)
        return answer

    async def read_char(self, uuid):
        return await self._do("read", uuid)

    async def write_char(self, uuid, data):
        await self._do("write", uuid)

    async def subscribe(self, uuid, cb):
        await self._do("subscribe", uuid)
        self.subscribed[uuid] = cb

    async def unsubscribe(self, uuid):
        await self._do("unsubscribe", uuid)
        self.subscribed.pop(uuid, None)

    async def unsubscribe_all(self):
        self.subscribed.clear()

    def report(self, uuid, raw: bytes) -> None:
        self.values[uuid] = raw
        if cb := self.subscribed.get(uuid):
            cb(uuid, raw)

    def at(self, kind, uuid) -> int:
        return self.log.index((kind, uuid))

    def reads(self) -> list[str]:
        return [u for kind, u in self.log if kind == "read"]


def _coordinator(hass, handle, *, details_read=True, model="HX992X",
                 services=None):
    entry = MockConfigEntry(domain=DOMAIN, data={
        CONF_ADDRESS: "AA:BB:CC:DD:EE:FF",
        CONF_SERVICES: services or [
            SVC_SONICARE, SVC_ROUTINE, SVC_STORAGE, SVC_SENSOR, SVC_BRUSHHEAD,
            SVC_BATTERY, SVC_DEVICE_INFO, SVC_DIAGNOSTIC, SVC_EXTENDED],
        "model": model,
    })
    entry.add_to_hass(hass)
    c = PhilipsSonicareCoordinator(hass, entry, handle)
    c.async_set_updated_data = MagicMock(
        side_effect=lambda data: setattr(c, "data", data))
    c._scanner_needs_eager_smp = lambda: False
    c._start_backfill = MagicMock()
    c._start_session_end_task = MagicMock()
    c._full_read_done = details_read
    c.DEVICE_DETAILS_PAUSE_S = 0.01
    c.data.update(
        _connecting=True, brushhead_serial=c._serial_text(HEAD),
        brushhead_lifetime_limit=21600, brushhead_nfc_version=513,
        brushhead_date="260322 43M", brushing_time=120,
    )
    return c


@pytest.fixture
async def connect(hass):
    made = []

    def make(*, running, **kw):
        handle = Handle(running=running)
        c = _coordinator(hass, handle, **kw)
        made.append(c)
        return c, handle

    yield make
    for c in made:
        c._cancel_counterfeit_timer()
        c._cancel_stall_watch()
        c._cancel_brushhead_probe()
        await c._end_link_tasks()


async def _until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.002)


async def test_a_running_brush_shows_before_anything_else_is_asked(connect):
    c, handle = connect(running=True)
    seen = {}

    def during(kind, uuid):
        if not seen and kind == "subscribe":
            seen.update(c.data)

    handle.during = during
    assert await c._setup_classic_session() == len(NOTIFICATION_CHARS)

    assert handle.log[:3] == [("read", u) for u in STATE]
    assert {u for kind, u in handle.log[3:6] if kind == "subscribe"} == set(STATE)
    # The sensor stream next, then the mode, then clock, battery and head.
    assert (handle.at("subscribe", CHAR_SENSOR_DATA)
            < handle.at("subscribe", CHAR_BRUSHING_MODE)
            < handle.at("read", CHAR_BRUSHING_MODE)
            < handle.at("write", CHAR_SESSION_TYPE)
            < handle.at("read", CHAR_HANDLE_TIME)
            < handle.at("subscribe", CHAR_LATEST_SESSION_ID)
            < handle.at("read", CHAR_BATTERY_LEVEL)
            < handle.at("read", CHAR_BRUSHHEAD_SERIAL))
    assert seen["brushing_state"] == "on"
    assert seen["brushing_time"] == 5
    assert "_connecting" not in seen
    assert c.data["battery"] == 80


async def test_a_brush_at_rest_is_not_initializing_either(connect):
    c, handle = connect(running=False)
    handle.during = lambda kind, uuid: (
        kind == "subscribe" and "_connecting" in c.data and pytest.fail(uuid))
    await c._setup_classic_session()
    assert CHAR_SENSOR_DATA not in handle.subscribed
    assert set(handle.subscribed) == set(NOTIFICATION_CHARS)
    # Each value of the connect once: HX992X takes its mode from 0x4080.
    asked = [u for u in handle.reads() if u in LIVE_READ_CHARS]
    assert set(asked) == set(c._live_chars)


async def test_no_answer_stays_initializing(connect):
    c, handle = connect(running=False)
    handle.values.clear()
    c._start_state_notifications = AsyncMock(return_value=0)
    c._subscribe_live = AsyncMock(return_value=0)
    assert await c._setup_classic_session() == 0
    assert c.data["_connecting"] is True


async def test_an_answer_overtaken_by_a_report_is_dropped(connect):
    c, handle = connect(running=True)

    def during(kind, uuid):
        if (kind, uuid) == ("read", CHAR_INTENSITY):
            handle.report(CHAR_INTENSITY, bytes([2]))
        if (kind, uuid) == ("read", CHAR_BATTERY_LEVEL):
            handle.report(CHAR_LATEST_SESSION_ID, _u16(101))

    handle.during = during
    await c._setup_classic_session()
    assert c.data["intensity_value"] == 2
    assert c.data["latest_session_id"] == 101


async def test_the_same_value_reported_again_counts_as_newer(connect):
    c, handle = connect(running=False)
    await c._setup_classic_session()
    c.data["intensity_value"] = 2

    def during(kind, uuid):
        # Answered 1, then set to 2 - which is what is held already.
        handle.during = lambda *_: None
        handle.report(CHAR_INTENSITY, bytes([2]))

    handle.during = during
    raw = await c._read_current([CHAR_INTENSITY])
    assert raw[CHAR_INTENSITY] == bytes([1])
    assert c.data["intensity_value"] == 2


async def test_wear_read_of_the_last_head_is_not_taken_for_the_next(connect):
    c, handle = connect(running=False)
    await c._setup_classic_session()
    c._read_brushhead_chars = AsyncMock()
    handle.values[CHAR_BRUSHHEAD_LIFETIME_USAGE] = _u16(1100)

    await c._read_current([CHAR_BRUSHHEAD_LIFETIME_USAGE])
    assert c.data["brushhead_lifetime_usage"] == 1100

    def swap(kind, uuid):
        handle.during = lambda *_: None
        handle.report(CHAR_BRUSHHEAD_SERIAL, OTHER_HEAD)

    handle.values[CHAR_BRUSHHEAD_LIFETIME_USAGE] = _u16(1200)
    handle.during = swap
    await c._read_current([CHAR_BRUSHHEAD_LIFETIME_USAGE])
    assert c.data["brushhead_lifetime_usage"] == 1100
    await c.hass.async_block_till_done()


async def test_the_same_head_reported_again_keeps_the_wear_readable(connect):
    """Over a bridge every answer to a read is reported as well."""
    c, handle = connect(running=False)
    await c._setup_classic_session()
    c._read_brushhead_chars = AsyncMock()
    handle.values[CHAR_BRUSHHEAD_LIFETIME_USAGE] = _u16(1100)
    handle.during = lambda kind, uuid: handle.subscribed[CHAR_BRUSHHEAD_SERIAL](
        CHAR_BRUSHHEAD_SERIAL, HEAD)
    await c._read_current([CHAR_BRUSHHEAD_LIFETIME_USAGE])
    assert c.data["brushhead_lifetime_usage"] == 1100
    await c.hass.async_block_till_done()


async def test_a_session_over_while_its_sensors_start_leaves_no_stream(connect):
    c, handle = connect(running=True)

    def during(kind, uuid):
        if (kind, uuid) == ("subscribe", CHAR_SENSOR_DATA):
            handle.report(CHAR_BRUSHING_STATE, bytes([0]))

    handle.during = during
    await c._setup_classic_session()
    await c.hass.async_block_till_done()
    assert c.data["brushing_state"] == "off"
    assert CHAR_SENSOR_DATA not in handle.subscribed
    assert c._sensor_subscribed is False


async def test_the_counters_are_not_believed_before_sessions_are_selected(connect):
    c, handle = connect(running=False)
    believed = {}

    def during(kind, uuid):
        # Noted here, checked below: a failed subscribe is only logged.
        believed.setdefault((kind, uuid), not c._storage_counters_unreliable())

    handle.during = during
    await c._setup_classic_session()
    assert believed[("subscribe", CHAR_BRUSHING_MODE)] is False
    assert believed[("write", CHAR_SESSION_TYPE)] is False
    assert believed[("subscribe", CHAR_LATEST_SESSION_ID)] is True


# ── What hardly ever changes ────────────────────────────────────────────────

async def test_device_details_wait_for_the_session_to_end(connect):
    c, handle = connect(running=True, details_read=False)
    await c._setup_classic_session()
    await asyncio.sleep(0.05)
    assert CHAR_FIRMWARE_REVISION not in handle.reads()

    handle.report(CHAR_BRUSHING_STATE, bytes([0]))
    handle.report(CHAR_HANDLE_STATE, bytes([1]))
    await _until(lambda: c._full_read_done)
    assert c.data["firmware"] == "1.15.4"


async def test_device_details_carry_on_over_links(connect):
    c, handle = connect(running=False, details_read=False)

    def drop(kind, uuid):
        if (kind, uuid) == ("read", CHAR_FIRMWARE_REVISION):
            handle.during = lambda *_: None
            c.data.update(brushing_state="on")

    handle.during = drop
    await c._setup_classic_session()
    await _until(lambda: "1.15.4" == c.data.get("firmware"))
    handle.is_connected = False
    await c._end_link_tasks()
    assert not c._full_read_done
    first = [u for u in handle.reads() if u in DETAILS]

    handle.is_connected = True
    handle.log.clear()
    c.data["brushing_state"] = "off"
    await c._setup_classic_session()
    await _until(lambda: c._full_read_done)
    second = [u for u in handle.reads() if u in DETAILS and handle.values.get(u)]
    assert CHAR_FIRMWARE_REVISION in first
    assert CHAR_FIRMWARE_REVISION not in second

    # Done: the next connect leaves them alone.
    await c._end_link_tasks()
    handle.log.clear()
    await c._setup_classic_session()
    await asyncio.sleep(0.03)
    assert CHAR_FIRMWARE_REVISION not in handle.reads()


async def test_a_value_the_handle_does_not_have_is_not_asked_for_ever(connect):
    """Once a link, on three links: a brush falling asleep answers nothing."""
    c, handle = connect(running=False, details_read=False)
    handle.values.pop(CHAR_FIRMWARE_REVISION)
    for link in range(1, c.DEVICE_DETAILS_TRIES + 2):
        await c._setup_classic_session()
        if c._device_details_task:
            await _until(c._device_details_task.done)
        assert (handle.reads().count(CHAR_FIRMWARE_REVISION)
                == min(link, c.DEVICE_DETAILS_TRIES))
        assert c._full_read_done is (link >= c.DEVICE_DETAILS_TRIES)


async def test_a_session_begun_while_waiting_for_the_link_stops_the_details(connect):
    c, handle = connect(running=False, details_read=False)
    async with c._link_lock:
        task = asyncio.create_task(c._read_device_details())
        await asyncio.sleep(0.01)
        c.data["brushing_state"] = "on"
    await asyncio.sleep(0.03)
    assert handle.reads() == []
    task.cancel()


async def test_device_details_wait_for_the_setup(connect):
    c, handle = connect(running=False, details_read=False)
    c._live_setup_event = asyncio.Event()
    task = asyncio.create_task(c._read_device_details())
    await asyncio.sleep(0.02)
    assert handle.reads() == []
    c._live_setup_event.set()
    await _until(task.done)
    assert handle.reads()


async def test_a_read_cut_off_by_the_link_is_no_missing_value(connect):
    """However often it happens."""
    c, handle = connect(running=False, details_read=False)
    c._start_state_notifications = AsyncMock(return_value=3)

    def drop(kind, uuid):
        if (kind, uuid) == ("read", CHAR_FIRMWARE_REVISION):
            handle.is_connected = False

    for _ in range(c.DEVICE_DETAILS_TRIES + 1):
        handle.is_connected = True
        handle.values[CHAR_FIRMWARE_REVISION] = None
        handle.during = drop
        await c._setup_classic_session()
        await _until(c._device_details_task.done)
        assert not c._full_read_done

    handle.is_connected = True
    handle.during = lambda *_: None
    handle.values[CHAR_FIRMWARE_REVISION] = b"1.15.4"
    await c._setup_classic_session()
    await _until(lambda: c._full_read_done)
    assert c.data["firmware"] == "1.15.4"


async def test_an_unknown_model_is_asked_for_with_the_mode(hass, connect):
    c, handle = connect(running=True)
    hass.config_entries.async_update_entry(c.entry, data={**c.entry.data, "model": ""})
    hass.config_entries.async_schedule_reload = MagicMock()
    await c._setup_classic_session()
    assert handle.at("read", CHAR_MODEL_NUMBER) < handle.at("read", CHAR_HANDLE_TIME)
    assert c.entry.data["model"] == "HX992X"


# ── The end of a link ───────────────────────────────────────────────────────


async def test_a_fetch_left_hanging_does_not_hold_up_the_next_link(hass, connect):
    c, handle = connect(running=True)
    held = asyncio.Event()

    async def hang():
        async with c._link_lock:
            held.set()
            await asyncio.Event().wait()

    c._session_task = hass.async_create_background_task(hang(), "hang")
    await held.wait()
    await c._end_link_tasks()
    async with asyncio.timeout(1):
        await c._setup_classic_session()
    assert CHAR_SENSOR_DATA in handle.subscribed


@pytest.fixture
async def live_loop(hass):
    """The real loop around a link, its setup replaced by ``setup``."""
    tasks = []

    async def start(setup, *, bridge=False):
        entry = MockConfigEntry(domain=DOMAIN, data={
            CONF_ADDRESS: "AA:BB:CC:DD:EE:FF", CONF_SERVICES: [SVC_SONICARE],
            "model": "HX992X",
        })
        entry.add_to_hass(hass)
        c = PhilipsSonicareCoordinator(hass, entry, KidsTransport())
        c._is_esp_bridge = bridge
        for check in ("_check_bridge_version", "_check_bridge_idf",
                      "_check_bridge_address_resolution",
                      "_update_bridge_device_version",
                      "_clear_adv_history"):
            setattr(c, check, MagicMock())
        c._setup_classic_session = lambda: setup(c)
        tasks.append(hass.async_create_task(c._start_live_monitoring()))
        return c

    yield start
    for task in tasks:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def _hanging(hass, c):
    async def hang():
        await asyncio.Event().wait()

    c._session_task = hass.async_create_background_task(hang(), "session")
    c._backfill_task = hass.async_create_background_task(hang(), "backfill")
    c._device_details_task = hass.async_create_background_task(hang(), "details")
    return [c._session_task, c._backfill_task, c._device_details_task]


async def test_what_still_asks_the_handle_stops_with_the_link(hass, live_loop):
    async def setup(c):
        return 1

    c = await live_loop(setup)
    await _until(lambda: c._live_setup_done)
    tasks = _hanging(hass, c)
    c.transport.is_connected = False
    c._wake_event.set()
    await _until(lambda: all(t.cancelled() for t in tasks))


async def test_and_with_a_setup_that_failed(hass, live_loop):
    tasks = []

    async def setup(c):
        tasks.extend(_hanging(hass, c))
        raise RuntimeError("gone")

    c = await live_loop(setup)
    await _until(lambda: tasks and all(t.cancelled() for t in tasks))


async def test_a_link_back_during_the_setup_is_not_half_subscribed(connect):
    """Gone when the state was to be subscribed, back right after."""
    c, handle = connect(running=False)

    def during(kind, uuid):
        if (kind, uuid) == ("read", CHAR_BRUSHING_TIME):
            handle.is_connected = False

    handle.during = during
    start = c._start_state_notifications

    async def back_after():
        count = await start()
        handle.is_connected = True
        return count

    c._start_state_notifications = back_after
    assert await c._setup_classic_session() == 0
    assert handle.subscribed == {}
    c._start_backfill.assert_not_called()


async def test_a_link_lost_during_the_setup_starts_nothing(connect):
    c, handle = connect(running=False, details_read=False)

    def during(kind, uuid):
        if (kind, uuid) == ("read", CHAR_BATTERY_LEVEL):
            handle.is_connected = False

    handle.during = during
    assert await c._setup_classic_session()
    c._start_backfill.assert_not_called()
    assert c._device_details_task is None


async def test_the_timers_first_step_reads_nothing_again(connect):
    """Reported while the state is still being subscribed."""
    c, handle = connect(running=True)
    c._read_state = AsyncMock()

    def during(kind, uuid):
        if kind == "subscribe" and CHAR_BRUSHING_TIME in handle.subscribed:
            handle.during = lambda *_: None
            handle.report(CHAR_BRUSHING_TIME, _u16(6))

    handle.during = during
    # Subscribed one by one, the timer first.
    c._notify_chars = [CHAR_BRUSHING_TIME, CHAR_HANDLE_STATE, CHAR_BRUSHING_STATE]
    subscribe = c._subscribe_live
    c._subscribe_live = lambda chars: subscribe(
        sorted(chars, key=lambda u: u != CHAR_BRUSHING_TIME))
    await c._setup_classic_session()
    assert c.data["brushing_time"] == 6
    c._read_state.assert_not_called()


async def test_a_new_link_starts_without_the_last_ones_leftovers(connect):
    c, handle = connect(running=True)
    c._sensor_subscribed = True
    c._sensor_wanted = False
    c._start_counterfeit_timer()
    c.data["brushing_state"] = "on"
    timers = []
    handle.during = lambda kind, uuid: timers.append(c._counterfeit_timer_task)
    await c._setup_classic_session()
    assert timers[0] is None
    assert CHAR_SENSOR_DATA in handle.subscribed
    assert c._sensor_subscribed is True


async def test_a_head_taken_off_ends_what_was_read_of_it(connect):
    c, handle = connect(running=False)
    await c._setup_classic_session()

    def off(kind, uuid):
        handle.during = lambda *_: None
        c._clear_brushhead_data()

    handle.during = off
    await c._read_current([CHAR_BRUSHHEAD_LIFETIME_USAGE])
    assert c.data["brushhead_lifetime_usage"] is None


async def test_a_later_read_beats_an_earlier_one_answered_after_it(connect):
    c, handle = connect(running=False)
    slow = asyncio.Event()
    answers = [bytes([1]), bytes([2])]

    async def read_chars(chars):
        raw = answers.pop(0)
        if raw == bytes([1]):
            await slow.wait()
        return {CHAR_INTENSITY: raw}

    c._protocol.read_chars = read_chars
    first = asyncio.create_task(c._read_current([CHAR_INTENSITY]))
    await asyncio.sleep(0)
    await c._read_current([CHAR_INTENSITY])
    slow.set()
    await first
    assert c.data["intensity_value"] == 2


async def test_the_clock_is_set_with_the_link_to_itself(connect):
    c, handle = connect(running=False)
    locked = {}
    handle.during = lambda kind, uuid: locked.setdefault(
        (kind, uuid), c._link_lock.locked())
    await c._setup_classic_session()
    assert locked[("write", CHAR_SESSION_TYPE)] is True
    assert locked[("read", CHAR_HANDLE_TIME)] is True
    assert locked[("read", CHAR_BATTERY_LEVEL)] is False


async def test_a_bridge_too_old_is_reported_before_the_setup(hass, live_loop):
    seen = []

    async def setup(c):
        seen.append(c._check_bridge_version.called)
        return 1

    await live_loop(setup, bridge=True)
    await _until(lambda: seen)
    assert seen == [True]


@pytest.mark.parametrize(("queues", "pauses"), [(True, 0), (False, 3)])
async def test_a_bridge_without_a_queue_is_given_time(
        connect, monkeypatch, queues, pauses):
    c, handle = connect(running=False)
    handle.queues_operations = queues
    c._is_esp_bridge = True
    c.OLD_BRIDGE_SUBSCRIBE_PAUSE_S = 0.0123
    slept = []
    sleep = asyncio.sleep

    async def note(delay, *args):
        slept.append(delay)
        await sleep(0)

    monkeypatch.setattr(asyncio, "sleep", note)
    await c._setup_classic_session()
    assert slept.count(0.0123) == pauses


@pytest.mark.parametrize(("model", "services", "first", "mode_read"), [
    ("HX6340", [SVC_SONICARE, SVC_ROUTINE],
     [CHAR_HANDLE_STATE, CHAR_BRUSHING_TIME], None),
    ("HX999X", None, STATE, CHAR_AVAILABLE_ROUTINE_IDS),
])
async def test_the_order_on_other_handles(hass, connect, model, services,
                                          first, mode_read):
    c, handle = connect(running=True, model=model, services=services)
    await c._setup_classic_session()
    assert [u for kind, u in handle.log[:len(first)]] == first
    if services:  # Kids: no brushing state, so no sensor stream either
        assert CHAR_BRUSHING_STATE not in handle.reads()
        assert CHAR_SENSOR_DATA not in handle.subscribed
    if mode_read:
        assert handle.at("read", mode_read) < handle.at("read", CHAR_HANDLE_TIME)
