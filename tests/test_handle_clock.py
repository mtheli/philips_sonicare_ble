"""Setting the handle's clock to the date, and placing sessions by it.

A handle stamps each session with its own clock. Set to the date, the stamp
is the date the session began. Left alone - or reset by a flat battery - the
clock counts from zero, and a stamp only says how long before the clock's
current reading the session began.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.philips_sonicare_ble.const import (
    CHAR_BRUSHING_TIME,
    CHAR_HANDLE_STATE,
    CHAR_HANDLE_TIME,
    CHAR_LATEST_SESSION_ID,
    HANDLE_CLOCK_DATE_MIN,
)


class ClockHandle:
    def __init__(self, clock: int | None, *, fail_read=False, fail_write=False,
                 latest: int | None = 573, state: int = 1, brushing: int = 0,
                 counting: bool = False):
        self.clock = clock
        self.counting = counting
        self.state = state
        self.brushing = brushing
        self.latest = latest
        self.fail_read = fail_read
        self.fail_write = fail_write
        self.writes: list[tuple[str, bytes]] = []

    async def read_char(self, uuid):
        if uuid == CHAR_LATEST_SESSION_ID:
            return None if self.latest is None else self.latest.to_bytes(2, "little")
        if uuid == CHAR_HANDLE_STATE:
            return bytes([self.state])
        if uuid == CHAR_BRUSHING_TIME:
            value = self.brushing
            if self.counting:
                self.brushing += 1
            return value.to_bytes(2, "little")
        assert uuid == CHAR_HANDLE_TIME
        if self.fail_read:
            raise RuntimeError("gone")
        return None if self.clock is None else self.clock.to_bytes(4, "little")

    async def write_char(self, uuid, data):
        if self.fail_write:
            raise RuntimeError("refused")
        self.writes.append((uuid, bytes(data)))
        self.clock = int.from_bytes(data[:4], "little")


def _coordinator(transport=None, data=None):
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c.address = "AA:BB:CC:DD:EE:FF"
    c.transport = transport
    c.data = dict(data or {})
    c.published = []

    def publish(new):
        c.data = new
        c.published.append(new)

    c.async_set_updated_data = publish
    return c


# ── Setting it ──────────────────────────────────────────────────────────────

async def test_a_clock_counting_from_zero_is_set_and_its_count_kept():
    handle = ClockHandle(2_643_143)
    c = _coordinator(handle, {"battery": 80})
    before = int(time.time())
    await c._set_handle_clock()

    assert len(handle.writes) == 1
    written = int.from_bytes(handle.writes[0][1], "little")
    assert abs(written - before) <= 2
    [basis] = c.data["clock_bases"]
    assert basis["clock"] == 2_643_143
    # Covering the sessions filed on that count, read as it was set.
    assert basis["latest_id"] == 573
    # Where the count stood against the date, for what was stamped on it.
    assert abs(basis["offset"] - (written - 2_643_143)) <= 1
    assert c.data["handle_time"] == written
    assert c.data["battery"] == 80


async def test_a_reading_that_comes_in_while_the_clock_is_set_is_kept():
    """Notifications keep coming while the handle is asked. Set after a
    session, the handle resets its timer as its clock moves; the session's
    120 must not be put back over that 0 (shown twice in a day view)."""
    handle = ClockHandle(int(time.time()) - 3600)
    c = _coordinator(handle, {"brushing_time": 120, "battery": 80})
    write = handle.write_char

    async def write_and_notify(uuid, data):
        await write(uuid, data)
        c.data = {**c.data, "brushing_time": 0, "battery": 79}

    handle.write_char = write_and_notify
    await c._set_handle_clock()

    assert len(handle.writes) == 1
    assert c.data["brushing_time"] == 0
    assert c.data["battery"] == 79
    assert c.data["handle_time"] == int.from_bytes(handle.writes[0][1], "little")


async def test_a_clock_on_time_is_left_alone():
    handle = ClockHandle(int(time.time()))
    c = _coordinator(handle)
    await c._set_handle_clock()
    assert handle.writes == []
    # Only that it was right up to this session is noted.
    assert c.published == [{"clock_ok_id": 573}]


async def test_a_clock_set_to_the_date_but_off_is_set_without_a_new_basis():
    """Stamps on a date clock need no basis; the one from the count before
    it is still the one that places the older sessions."""
    handle = ClockHandle(int(time.time()) - 3600)
    old_basis = {"clock": 5000, "offset": 1_790_000_000, "latest_id": 40}
    c = _coordinator(handle, {"clock_bases": [old_basis]})
    await c._set_handle_clock()
    assert len(handle.writes) == 1
    assert c.data["clock_bases"] == [old_basis]


@pytest.mark.parametrize("handle", [
    ClockHandle(None),
    ClockHandle(5000, fail_read=True),
    ClockHandle(5000, fail_write=True),
])
async def test_a_clock_that_cannot_be_read_or_set_gets_no_basis(handle):
    """No basis without the write: it would describe a count still running."""
    c = _coordinator(handle)
    await c._set_handle_clock()
    assert "clock_bases" not in c.data
    assert "handle_time" not in c.data


async def test_a_count_read_but_not_set_is_remembered():
    c = _coordinator(ClockHandle(5000, fail_write=True))
    await c._set_handle_clock()
    assert c.data["clock_reading"]["clock"] == 5000


async def test_a_clock_set_by_something_else_is_placed_from_the_last_count_seen():
    """Read at 5000 on the last connect, an hour ago; set to the date since,
    by something else. The count is placed from that reading, and open above:
    sessions stamped after it ran on the same count."""
    an_hour_ago = int(time.time()) - 3600
    handle = ClockHandle(int(time.time()))
    c = _coordinator(handle, {"clock_reading": {"clock": 5000, "at": an_hour_ago,
                                                "latest_id": 40}})
    await c._set_handle_clock()
    assert handle.writes == []
    assert c.data["clock_bases"] == [
        {"clock": 5000, "offset": an_hour_ago - 5000, "latest_id": 40, "open": True}
    ]
    assert "clock_reading" not in c.data
    # Filed after that reading, stamped 20 minutes on, on the same count.
    at, source = c._session_started_at(
        {"session_id": 41, "timestamp": 5000 + 1200, "duration": 120,
         "handle_clock": int(time.time())},
        witnessed=False,
    )
    assert source == "handle_clock"
    assert abs(datetime.fromisoformat(at).timestamp() - (an_hour_ago + 1200)) < 2


async def test_a_reading_newer_than_a_basis_is_used_as_well():
    """The clock was set here once (basis up to session 40), ran down, was
    read counting again at session 60 and set by something else after. The
    newer reading places 41..60 and on; the old basis still places up to 40."""
    now = int(time.time())
    old = {"clock": 900_000, "offset": now - 86400 * 20 - 900_000, "latest_id": 40}
    c = _coordinator(ClockHandle(now), {
        "clock_bases": [old],
        "clock_reading": {"clock": 30_000, "at": now - 3600, "latest_id": 60},
    })
    await c._set_handle_clock()
    assert len(c.data["clock_bases"]) == 2
    # On the new count, below the reading.
    at, _ = _placed(c, {"session_id": 55, "timestamp": 20_000, "duration": 120,
                        "handle_clock": now})
    assert abs(datetime.fromisoformat(at).timestamp() - (now - 3600 - 10_000)) < 2
    # On the old count, placed by the old basis.
    at, _ = _placed(c, {"session_id": 30, "timestamp": 800_000, "duration": 120,
                        "handle_clock": now})
    assert abs(datetime.fromisoformat(at).timestamp()
               - (800_000 + old["offset"])) < 2


def test_a_basis_does_not_reach_sessions_filed_after_it():
    """Set here at count 2 643 143 with 573 the newest; the battery ran flat,
    and the sessions after - on a new count with small stamps - were dated
    by nothing here. The old basis must not place them weeks too early."""
    now = int(time.time())
    c = _coordinator(data={"clock_bases": [
        {"clock": 2_643_143, "offset": now - 86400 * 30 - 2_643_143, "latest_id": 573}
    ]})
    at, _ = _placed(c, {"session_id": 580, "timestamp": 5000, "duration": 120,
                        "handle_clock": now})
    assert at is None


# ── Placing sessions by it ─────────────────────────────────────────────────

def _placed(c, record):
    return c._session_started_at(record, witnessed=False)


def test_a_date_stamp_is_the_start():
    c = _coordinator()
    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=3)
    at, source = _placed(c, {"timestamp": int(start.timestamp()), "duration": 120,
                             "handle_clock": int(time.time())})
    assert at == start.isoformat()
    assert source == "handle_date"


def test_a_date_stamp_needs_no_reading_of_the_clock():
    c = _coordinator()
    start = datetime.now(timezone.utc) - timedelta(hours=2)
    at, source = _placed(c, {"timestamp": int(start.timestamp()), "duration": 120})
    assert source == "handle_date"


def test_a_date_stamp_in_the_future_is_not_placed():
    c = _coordinator()
    at, _ = _placed(c, {"timestamp": int(time.time()) + 86400, "duration": 120,
                        "handle_clock": int(time.time())})
    assert at is None


def test_a_count_stamp_read_after_the_clock_was_set_is_placed_by_the_basis():
    """The count stood at 2 643 143 when the clock was set; a session stamped
    at 2 640 000 began that many seconds earlier."""
    set_at = int(time.time()) - 600
    c = _coordinator(data={"clock_bases": [{"clock": 2_643_143,
                                            "offset": set_at - 2_643_143,
                                            "latest_id": 573}]})
    at, source = _placed(c, {"session_id": 570, "timestamp": 2_640_000, "duration": 120,
                             "handle_clock": int(time.time())})
    expected = datetime.fromtimestamp(set_at - 3143, timezone.utc)
    assert at == expected.isoformat()
    assert source == "handle_clock"


def test_a_count_stamp_above_the_basis_belongs_to_another_count():
    """Higher than the count ever stood before it was set: stamped on a count
    from before a reset, which nothing here can place."""
    c = _coordinator(data={"clock_bases": [{"clock": 2_643_143,
                                            "offset": int(time.time()) - 2_643_143,
                                            "latest_id": 573}]})
    at, source = _placed(c, {"session_id": 450, "timestamp": 2_700_000, "duration": 120,
                             "handle_clock": int(time.time())})
    assert (at, source) == (None, None)


def test_a_count_stamp_against_a_date_clock_without_a_basis_is_not_placed():
    c = _coordinator()
    at, _ = _placed(c, {"timestamp": 2_640_000, "duration": 120,
                        "handle_clock": int(time.time())})
    assert at is None


def test_both_on_a_count_is_placed_as_before():
    c = _coordinator()
    at, source = _placed(c, {"timestamp": 1000, "duration": 120,
                             "handle_clock": 4600})
    placed = datetime.fromisoformat(at)
    assert abs((datetime.now(timezone.utc) - placed).total_seconds() - 3600) < 5
    assert source == "handle_clock"


# ── The entity ──────────────────────────────────────────────────────────────

def _sensor(value):
    from custom_components.philips_sonicare_ble.sensor import SonicareHandleTimeSensor
    s = SonicareHandleTimeSensor.__new__(SonicareHandleTimeSensor)
    s.coordinator = SimpleNamespace(data={"handle_time": value})
    return s


def test_the_sensor_shows_the_date_on_the_clock():
    now = int(time.time())
    assert _sensor(now).native_value == datetime.fromtimestamp(now, timezone.utc)


@pytest.mark.parametrize("value", [2_643_143, None, HANDLE_CLOCK_DATE_MIN - 1])
def test_a_clock_without_a_date_reads_as_unknown(value):
    assert _sensor(value).native_value is None


def _runtime(value):
    from custom_components.philips_sonicare_ble.sensor import SonicareMotorRuntimeSensor
    s = SonicareMotorRuntimeSensor.__new__(SonicareMotorRuntimeSensor)
    s.coordinator = SimpleNamespace(data={"motor_runtime": value})
    return s


def test_a_plausible_motor_runtime_is_shown():
    assert _runtime(88_526).native_value == 88_526


def test_a_motor_runtime_that_jumped_by_a_date_is_unknown():
    """Seen on an HX9992: the count jumped by Unix seconds and counted on."""
    assert _runtime(1_788_618_440).native_value is None


# ── Not while the motor runs ────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    monkeypatch.setattr(PhilipsSonicareCoordinator, "MOTOR_COUNT_WAIT_S", 0, raising=False)


@pytest.mark.parametrize("running", [{"state": 2}, {"brushing": 12, "counting": True}],
                         ids=["handle state run", "session time counting"])
async def test_the_clock_is_not_set_while_the_motor_runs(running):
    """The handle adds a session's motor time as the clock at its end less
    the clock at its start: a clock moved from a count to the date in the
    middle of a session put 1.8 billion seconds into Motor runtime."""
    handle = ClockHandle(5000, **running)
    c = _coordinator(handle)
    await c._set_handle_clock()
    assert handle.writes == []
    assert c._clock_deferred
    # The count is still noted, for the sessions stamped on it.
    assert c.data["clock_reading"]["clock"] == 5000


async def test_a_clock_put_off_is_set_once_the_motor_stops():
    handle = ClockHandle(5000, state=2)
    c = _coordinator(handle)
    await c._set_handle_clock()
    handle.state, handle.brushing = 1, 0
    await c._set_handle_clock()
    assert len(handle.writes) == 1
    assert not c._clock_deferred
    assert c.data["clock_bases"][-1]["clock"] == 5000


async def test_the_last_session_time_left_standing_does_not_put_the_clock_off():
    """The handle keeps the last session's time (the Kids its 111 s for
    hours) until the next one starts: standing, not counting, the motor is
    off and the clock is set."""
    handle = ClockHandle(5000, state=1, brushing=111)
    c = _coordinator(handle)
    await c._set_handle_clock()
    assert len(handle.writes) == 1
    assert not c._clock_deferred
