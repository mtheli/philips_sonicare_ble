"""A handle whose clock shows a date, but the wrong one (#73)."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.philips_sonicare_ble.session_history import compact

from .test_handle_clock import ClockHandle, _coordinator as _clock_coordinator
from .test_kids_history import _held_on_date
from .test_session_history import StoreHandle, _coordinator

DAY = 86400
BEHIND = int(222.5 * DAY)


def _start(c, sid, stamp, duration=120):
    started, source = c._session_started_at(
        {"session_id": sid, "timestamp": stamp, "duration": duration}, witnessed=False)
    return (round(datetime.fromisoformat(started).timestamp()), source) if started else None


def _brush(behind, data=None, latest=40, state=1, model="HX999X"):
    handle = ClockHandle(int(time.time()) - behind, latest=latest, state=state)
    c = _clock_coordinator(handle, data)
    c.entry = SimpleNamespace(entry_id="e1", options={}, data={"model": model})
    return c, handle


@pytest.mark.parametrize("model", ["HX999X", "HX742X", "HX6340", "HX6600"])
@pytest.mark.parametrize("behind", [BEHIND, -3 * DAY], ids=["behind", "ahead"])
async def test_how_far_the_date_is_off_is_kept_before_it_is_set(model, behind):
    c, handle = _brush(behind, model=model)
    now = int(time.time())
    await c._set_handle_clock()
    assert len(handle.writes) == 1
    [skew] = c.data["date_skews"]
    assert abs(skew["offset"] - behind) <= 1
    assert (skew["from_id"], skew["to_id"]) == (None, 40)
    brushed = now - 5 * DAY
    began, source = _start(c, 38, brushed - behind)
    assert abs(began - brushed) <= 1 and source == "handle_date"


async def test_sessions_from_when_the_clock_was_right_stay_where_they_are():
    c, _ = _brush(BEHIND, {"clock_ok_id": 30})
    now = int(time.time())
    await c._set_handle_clock()
    right = now - 300 * DAY
    assert _start(c, 30, right) == (right, "handle_date")
    assert c.data["clock_ok_id"] == 40


async def test_a_stamp_the_wrong_clock_never_reached_is_not_moved():
    c, _ = _brush(BEHIND)
    now = int(time.time())
    await c._set_handle_clock()
    assert _start(c, 39, now - DAY) == (now - DAY, "handle_date")


async def test_sessions_held_already_are_the_limit_without_a_note():
    c, _ = _brush(BEHIND)
    c.history = SimpleNamespace(sessions={33: {}, 35: {}})
    c.redate_history = lambda: 0
    await c._set_handle_clock()
    assert c.data["date_skews"][0]["from_id"] == 35


async def test_numbers_started_over_are_not_held_against_the_old_ones():
    c, _ = _brush(BEHIND, {"clock_ok_id": 900}, latest=4)
    await c._set_handle_clock()
    assert c.data["date_skews"][0]["from_id"] is None


@pytest.mark.parametrize("behind", [1050, -1050, 3600])
async def test_a_clock_that_only_drifted_is_no_wrong_date(behind):
    c, handle = _brush(behind)
    await c._set_handle_clock()
    assert len(handle.writes) == 1 and "date_skews" not in c.data


@pytest.mark.parametrize("behind", [BEHIND, -3 * DAY], ids=["behind", "ahead"])
async def test_the_session_running_as_it_is_found(behind):
    """Filed after the clock was read, once on the old and once on the new."""
    c, handle = _brush(behind, state=2)
    c._motor_running = _yes
    await c._set_handle_clock()
    assert handle.writes == [] and c._clock_deferred
    now = int(time.time())
    assert abs(_start(c, 41, now - 130 - behind)[0] - (now - 130)) <= 1
    assert _start(c, 41, now - 130)[0] == now - 130
    # Set after it: one note of it, reaching up to that session now.
    handle.latest = 41
    c._motor_running = _no
    await c._set_handle_clock()
    assert len(handle.writes) == 1
    assert [s["to_id"] for s in c.data["date_skews"]] == [41]


async def _yes():
    return True


async def _no():
    return False


async def test_a_condor_clock_put_off_is_read_again():
    now = int(time.time())
    c = _clock_coordinator(None, {"handle_time": now - BEHIND - 150,
                                  "latest_session_id": 41})
    c._use_condor, c._clock_deferred, c._motor_running = True, True, _no
    written = []

    async def get_props(product, port):
        return {"HandleTime": now - BEHIND}

    async def put_props(product, port, props):
        written.append(props)
        return True

    c._protocol = SimpleNamespace(get_props=get_props, put_props=put_props)
    await c._set_handle_clock()
    assert len(written) == 1
    assert abs(c.data["date_skews"][0]["offset"] - BEHIND) <= 1


# ── By hand, where the clock has been set right already ─────────────────────

def _held():
    c = _coordinator(StoreHandle({}), {"latest_session_id": 41})
    c.async_set_updated_data = lambda d: setattr(c, "data", d)
    c.history.save = lambda: None
    now = datetime.now(timezone.utc).replace(microsecond=0)
    for sid in range(36, 41):
        _held_on_date(c, sid, datetime.fromtimestamp(
            now.timestamp() - (45 - sid) * DAY, timezone.utc), behind=BEHIND)
    return c, now


def test_sessions_months_off_are_moved_by_the_action():
    c, now = _held()
    assert c.add_date_skew(BEHIND, 36, 40)["moved"] == 5
    began = datetime.fromisoformat(c.history.sessions[40]["started_at"])
    assert (now - began).total_seconds() == 5 * DAY


def test_an_offset_into_the_future_changes_nothing():
    c, _ = _held()
    before = {k: dict(v) for k, v in c.history.sessions.items()}
    assert c.add_date_skew(BEHIND + 7 * DAY, 36, 40) == {
        "status": "bad_offset", "session_id": 38}
    assert c.history.sessions == before and not c.data.get("date_skews")
    assert c.add_date_skew(BEHIND, 36, 40)["status"] == "ok"


# ── Running fast or slow, found while brushing ──────────────────────────────

async def _brushed(off, model="HX999X", *, set_after=True, filed=True):
    """A clock off by ``off`` seconds as the brush connects mid-session, and
    set once the session is filed."""
    c, handle = _brush(-off, {"clock_ok_id": 40}, state=2, model=model)
    c._motor_running = _yes
    await c._set_handle_clock()
    assert handle.writes == [] and "date_skews" not in c.data
    if set_after:
        c._motor_running = _no
        if filed:
            handle.latest = 41
        await c._set_handle_clock()
        assert len(handle.writes) == 1
    return c, int(time.time())


@pytest.mark.parametrize("model", ["HX999X", "HX742X", "HX6340", "HX6600"])
@pytest.mark.parametrize("off", [600, -600, 45])
@pytest.mark.parametrize("set_after", [True, False], ids=["set", "link lost"])
async def test_the_session_under_way_is_dated_by_the_clock_read_in_it(
        model, off, set_after):
    c, now = await _brushed(off, model, set_after=set_after)
    began = now - 121
    assert abs(_start(c, 41, began + off)[0] - began) <= 1


async def test_only_that_session_is_moved():
    c, now = await _brushed(600)
    for sid, began in ((40, now - 50_000), (42, now - 130), (41, now - 9000)):
        assert _start(c, sid, began)[0] == began


@pytest.mark.parametrize("off", [600, -600])
async def test_a_session_an_hx6600_files_on_the_clock_set_right_is_not_moved(off):
    """Stopped early: the clock is set at once, the session filed 8 s later."""
    c, now = await _brushed(off, "HX6600", filed=False)
    began = now + 8 - 34
    assert _start_raw(c, 41, began, 34) == began


def _start_raw(c, sid, stamp, duration):
    record = {"session_id": sid, "timestamp": stamp, "duration": duration}
    return stamp + (c._date_skew(sid, stamp) or c._running_skew(record, stamp))


async def test_every_reading_replaces_the_one_of_the_same_session():
    c, handle = _brush(-600, state=2)
    c._motor_running = _yes
    await c._set_handle_clock()
    handle.clock += 1
    await c._set_handle_clock()
    [skew] = c.data["running_skews"]
    assert skew["after_id"] == 40


async def test_a_clock_off_between_sessions_moves_none():
    c, _ = _brush(-600)
    await c._set_handle_clock()
    assert "running_skews" not in c.data


async def test_an_offset_given_by_hand_is_not_added_to():
    c, now = await _brushed(600)
    began = now - 121
    c.data["date_skews"] = [{"offset": -610, "from_id": 40, "to_id": 41}]
    assert abs(_start(c, 41, began + 600)[0] - (began - 10)) <= 1


@pytest.mark.parametrize("off", [600, -600])
async def test_the_record_and_the_log_say_how_far_the_clock_was_off(off, caplog):
    c, now = await _brushed(off)
    record = {"session_id": 41, "timestamp": now - 121 + off, "duration": 120}
    with caplog.at_level("DEBUG"):
        c._stamped_start(record)
    assert abs(record["clock_off_seconds"] - off) <= 1
    assert "session 41 stamped" in caplog.text
    assert compact(record)["clock_off_seconds"] == record["clock_off_seconds"]


async def test_nothing_is_said_of_a_clock_that_was_right():
    c, now = await _brushed(600)
    record = {"session_id": 43, "timestamp": now - 121, "duration": 120}
    assert c._stamped_start(record)[0]
    assert "clock_off_seconds" not in record and "clock_off_seconds" not in compact(record)


# ── When the clock is set, and what that leaves behind ──────────────────────

BEGINS = ["HX999X", "HX742X", "HX6340"]


class Brushing:
    """A brush and the time around it, moved on by hand."""

    def __init__(self, monkeypatch, off, model="HX999X", latest=40):
        self.now = self.began = 1_798_460_000
        monkeypatch.setattr(
            "custom_components.philips_sonicare_ble.coordinator.time",
            SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now))
        self.c, self.handle = _brush(0, {"clock_ok_id": latest}, latest=latest,
                                     model=model)
        self.handle.clock = self.now + off
        self.c._motor_running = self._motor
        self.motor, self.motor_takes = False, 0

    async def _motor(self):
        self.wait(self.motor_takes)
        return self.motor

    def wait(self, seconds):
        self.now += seconds
        self.handle.clock += seconds

    async def look(self):
        """As after a session."""
        await self.c._set_handle_clock(once_filed=True)

    async def connect(self):
        """Connected to while it rests."""
        await self.c._set_handle_clock()

    async def run(self, seconds, *, read=False):
        """Brush, found by a connect two seconds in."""
        self.motor, stamp = True, self.handle.clock
        if read:
            self.wait(2)
            await self.look()
            seconds -= 2
        self.c._begin_run()
        self.wait(seconds)
        self.motor = False
        return self.now - seconds - 2 * read, stamp

    def dated(self, sid, stamp, duration=40):
        return _start_raw(self.c, sid, stamp, duration)

    @property
    def sets(self):
        return len(self.handle.writes)


@pytest.mark.parametrize("model", BEGINS)
@pytest.mark.parametrize("off", [298, 45, 8, -8, -45, -298])
@pytest.mark.parametrize("gap", [15, 90, 400])
async def test_a_run_never_filed_moves_the_next_session_by_what_it_is_off(
        monkeypatch, model, off, gap):
    b = Brushing(monkeypatch, off, model)
    await b.run(3, read=True)
    b.wait(6)
    await b.look()
    b.wait(gap)
    began, stamp = await b.run(40)
    b.handle.latest = 41
    assert abs(b.dated(41, stamp) - began) <= 1
    b.wait(3)
    await b.look()
    assert b.sets == 1 and abs(b.handle.clock - b.now) <= 1
    assert abs(b.dated(41, stamp) - began) <= 1
    # And the one after it is on the clock set right.
    b.wait(60)
    began, stamp = await b.run(40)
    assert b.dated(42, stamp) == began


@pytest.mark.parametrize("model", BEGINS)
@pytest.mark.parametrize("off", [298, 60, 45, 30, -45, -298])
@pytest.mark.parametrize("first", [8, 20, 40])
@pytest.mark.parametrize("pause", [10, 28, 48])
async def test_a_session_paused_and_gone_on_with_keeps_its_start(
        monkeypatch, model, off, first, pause):
    b = Brushing(monkeypatch, off, model)
    began, stamp = await b.run(first, read=True)
    b.wait(6)
    await b.look()
    b.wait(pause - 6)
    b.motor = True
    b.wait(60)
    b.motor, b.handle.latest = False, 41
    await b.look()
    assert abs(b.dated(41, stamp, first + 60) - began) <= 1
    assert b.sets == 1 and abs(b.handle.clock - b.now) <= 1


async def test_a_clock_ahead_waits_for_the_session_to_be_filed(monkeypatch):
    b = Brushing(monkeypatch, 298)
    await b.run(40, read=True)
    noted = dict(b.c.data["running_skews"][0])
    for _ in range(3):
        b.wait(6)
        await b.look()
    assert b.sets == 0 and b.c._clock_deferred and b.c._clock_deferred_id == 40
    # Looking again does not move what it was found at: else it waits for ever.
    assert b.c.data["running_skews"] == [noted]
    b.handle.latest = 41
    await b.look()
    assert b.sets == 1 and not b.c._clock_deferred


async def test_a_clock_ahead_is_set_once_the_time_has_passed_it(monkeypatch):
    b = Brushing(monkeypatch, 298)
    await b.run(3, read=True)
    b.wait(290)
    await b.connect()
    assert b.sets == 0
    b.wait(30)
    await b.connect()
    assert b.sets == 1
    began, stamp = await b.run(40)
    assert b.dated(41, stamp) == began


@pytest.mark.parametrize("off", [298, -298])
async def test_after_a_session_it_is_set_only_once_that_is_filed(monkeypatch, off):
    b = Brushing(monkeypatch, off)
    began, stamp = await b.run(40, read=True)
    b.wait(6)
    await b.look()
    assert b.sets == 0 and b.c._clock_deferred
    b.wait(25)
    b.handle.latest = 41
    await b.look()
    assert b.sets == 1 and abs(b.dated(41, stamp) - began) <= 1


async def test_a_classic_kids_clock_behind_is_set_as_the_motor_stops(monkeypatch):
    """It files a session stopped early only as it switches off."""
    b = Brushing(monkeypatch, -298, "HX6340")
    began, stamp = await b.run(40, read=True)
    b.wait(6)
    await b.look()
    assert b.sets == 1 and abs(b.dated(41, stamp) - began) <= 1


async def test_a_run_never_filed_leaves_a_clock_behind_to_the_next_connect(monkeypatch):
    b = Brushing(monkeypatch, -298)
    await b.run(3, read=True)
    b.wait(6)
    await b.look()
    assert b.sets == 0
    b.wait(300)
    await b.connect()
    assert b.sets == 1
    began, stamp = await b.run(40)
    assert b.dated(41, stamp) == began


@pytest.mark.parametrize("off", [-DAY * 200, None], ids=["wrong date", "from zero"])
async def test_stopped_early_on_a_clock_off_altogether(monkeypatch, off):
    """Filed half a minute later, the session is still on the old clock."""
    b = Brushing(monkeypatch, off if off is not None else 5000 - 1_798_460_000)
    began, stamp = await b.run(40, read=True)
    b.wait(6)
    await b.look()
    assert b.sets == 0
    b.wait(25)
    b.handle.latest = 41
    await b.look()
    assert b.sets == 1
    placed = (b.dated(41, stamp) if off
              else stamp + b.c._count_offset(41, stamp, b.handle.clock))
    assert abs(placed - began) <= 1


async def test_brushed_with_again_the_wait_starts_from_there(monkeypatch):
    b = Brushing(monkeypatch, 100)
    await b.run(3, read=True)
    b.wait(6)
    await b.look()
    b.wait(80)
    began, stamp = await b.run(20)
    b.wait(6)
    await b.look()
    assert b.sets == 0
    b.handle.latest = 41
    await b.look()
    assert b.sets == 1 and abs(b.dated(41, stamp) - began) <= 1


async def test_filed_after_a_restart_while_it_waited(monkeypatch):
    b = Brushing(monkeypatch, 298)
    began, stamp = await b.run(40, read=True)
    b.wait(6)
    await b.look()
    data = b.c.data
    c, _ = _brush(0, model="HX999X")
    c.transport, c.data, c._motor_running = b.handle, data, b._motor
    b.c = c
    b.wait(60)
    await b.look()
    assert b.sets == 0 and c._clock_deferred_id == 40
    b.handle.latest = 41
    await b.look()
    assert b.sets == 1 and abs(b.dated(41, stamp) - began) <= 1


async def test_an_hx6600_waits_for_nothing_at_rest(monkeypatch):
    """It stamps a session as it files it: an open one gets the right time."""
    b = Brushing(monkeypatch, 298, "HX6600")
    await b.run(3, read=True)
    b.wait(30)
    await b.connect()
    assert b.sets == 1 and b.c.data["running_skews"] == []


async def test_several_sessions_before_it_could_be_set(monkeypatch):
    b = Brushing(monkeypatch, 298)
    seen = [await b.run(120, read=True)]
    for _ in range(2):
        b.wait(300)
        seen.append(await b.run(120))
    b.handle.latest = 43
    b.wait(600)
    await b.look()
    for sid, (began, stamp) in enumerate(seen, 41):
        assert abs(b.dated(sid, stamp, 120) - began) <= 1
    assert b.dated(44, b.now + 5) == b.now + 5


async def test_a_note_left_open_by_an_earlier_one_reaches_one_session_only():
    """As the versions before left them: closed or not, one session each."""
    c, _ = _brush(0)
    now = int(time.time())
    c.data["running_skews"] = [
        {"offset": -298, "after_id": 10, "clock": now - 90_000},
        {"offset": -20, "after_id": 30, "clock": now - 5000, "set_at": now - 4900,
         "set_from": now - 4880}]
    assert c._running_skew({"session_id": 11}, now - 90_100) == -298
    assert c._running_skew({"session_id": 12}, now - 90_100) == 0
    assert c._running_skew({"session_id": 31}, now - 5010) == -20
    assert c._running_skew({"session_id": 31}, now - 4000) == 0


async def test_numbers_started_over_do_not_meet_an_old_note(monkeypatch):
    b = Brushing(monkeypatch, 298)
    await b.run(120, read=True)
    b.handle.latest = 41
    await b.look()
    b.wait(40 * DAY)
    assert b.dated(41, b.now) == b.now


async def test_a_clock_set_by_something_else_ends_the_note(monkeypatch):
    b = Brushing(monkeypatch, 298)
    began, stamp = await b.run(120, read=True)
    b.handle.latest = 41
    b.handle.clock = b.now
    await b.look()
    assert b.sets == 0 and not b.c._clock_deferred
    assert abs(b.dated(41, stamp, 120) - began) <= 1
    b.wait(30)
    assert b.dated(42, b.now) == b.now


async def test_the_clock_is_set_to_the_time_of_the_write(monkeypatch):
    """Telling whether the motor runs takes a while."""
    b = Brushing(monkeypatch, -300)
    b.motor_takes = 3
    await b.look()
    assert b.sets == 1 and b.handle.clock == b.now == b.c.data["handle_time"]


async def test_the_charger_leaves_a_clock_put_off_alone(monkeypatch):
    b = Brushing(monkeypatch, 30)
    b.c._use_condor = False
    await b.run(3, read=True)
    await b.c._read_handle_time()
    assert b.sets == 0
    b.handle.latest = 41
    await b.look()
    b.handle.clock += 5
    await b.c._read_handle_time()
    assert b.sets == 2


async def test_a_count_from_zero_does_not_touch_an_open_note(monkeypatch):
    b = Brushing(monkeypatch, 298)
    await b.run(40, read=True)
    noted = dict(b.c.data["running_skews"][0])
    b.handle.clock, b.motor = 5000, True
    b.c._begin_run()
    await b.look()
    assert b.c._clock_deferred and b.c.data["running_skews"] == [noted]


async def test_a_brush_without_any_session_waits_for_none(monkeypatch):
    b = Brushing(monkeypatch, 298, latest=0xFFFF)
    await b.run(3, read=True)
    b.wait(6)
    await b.look()
    assert b.sets == 1


async def test_stopped_early_it_is_set_as_the_brush_reports_the_session(hass):
    """As it runs: the motor stops, and the session is reported 30 s later."""
    from custom_components.philips_sonicare_ble.const import SVC_SENSOR, SVC_STORAGE

    from .test_brushhead_connect_probe import make_coordinator

    now = int(time.time())
    handle = ClockHandle(now + 298, latest=40, state=2)
    handle.is_connected = True
    handle.has_characteristic = lambda uuid: True
    handle.set_notify_throttle = AsyncMock()
    began, fetched = now - 40, []

    async def fetch(sid, with_pressure=False, abort=None):
        fetched.append(sid)
        await asyncio.sleep(0)  # as any answer over the air
        return {"session_id": sid, "timestamp": began + 298, "duration": 40,
                "routine_length": 120} if sid == 41 else None

    c = make_coordinator(hass, (SVC_SENSOR, SVC_STORAGE))
    c.transport = handle
    c._protocol = SimpleNamespace(fetch_stored_session=fetch, model="HX999X",
                                  last_fetch_outcome="ok", direct_session_read=False,
                                  read_chars=AsyncMock(return_value={}))
    c.history.save = lambda: None
    c.SESSION_END_POLL_S = c.SESSION_END_SETTLE_S = 0
    # Long over by the time the session is reported.
    c.STORAGE_COUNTER_GRACE_S = 0
    c._sensor_subscribed = c._sensor_wanted = False
    c._start_after_session = c._start_backfill = lambda *a, **k: None
    c._refresh_after_session = c._reread_storage_counters = _no
    c._subscribe_sensor_data = c._unsubscribe_sensor_data = _no

    async def reports(**parsed):
        c.async_set_updated_data(c._apply_parsed(parsed))
        if c._session_task:
            await c._session_task

    c.data = {**(c.data or {}), "latest_session_id": 40, "brushing_state": "off",
              "last_session": {"session_id": 40, "started_at": "2026-01-01T00:00:00+00:00"}}
    await c._set_handle_clock()
    await reports(brushing_state="on", handle_state_value=2, brushing_time=2)
    await reports(brushing_time=40)
    handle.state = 1
    await reports(brushing_state="off", handle_state_value=1)
    assert handle.writes == [] and c._clock_deferred
    handle.latest = 41
    await reports(latest_session_id=41)
    assert 41 in fetched
    assert len(handle.writes) == 1 and not c._clock_deferred
    held = c.data["last_session"]
    assert held["session_id"] == 41
    assert abs(datetime.fromisoformat(held["started_at"]).timestamp() - began) <= 1
