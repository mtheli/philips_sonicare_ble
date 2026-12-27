"""A handle whose clock shows a date, but the wrong one (#73)."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from types import SimpleNamespace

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

async def _brushed(off, model="HX999X", *, set_after=True):
    """A clock off by ``off`` seconds as the brush connects mid-session, and
    set once the motor stops."""
    c, handle = _brush(-off, {"clock_ok_id": 40}, state=2, model=model)
    c._motor_running = _yes
    await c._set_handle_clock()
    assert handle.writes == [] and "date_skews" not in c.data
    if set_after:
        c._motor_running = _no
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
    c, now = await _brushed(off, "HX6600")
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
