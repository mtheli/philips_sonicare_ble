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
    CHAR_HANDLE_TIME,
    HANDLE_CLOCK_DATE_MIN,
)


class ClockHandle:
    def __init__(self, clock: int | None, *, fail_read=False, fail_write=False):
        self.clock = clock
        self.fail_read = fail_read
        self.fail_write = fail_write
        self.writes: list[tuple[str, bytes]] = []

    async def read_char(self, uuid):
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
    basis = c.data["clock_basis"]
    assert basis["clock"] == 2_643_143
    # Where the count stood against the date, for what was stamped on it.
    assert abs(basis["offset"] - (written - 2_643_143)) <= 1
    assert c.data["handle_time"] == written
    assert c.data["battery"] == 80


async def test_a_clock_on_time_is_left_alone():
    handle = ClockHandle(int(time.time()))
    c = _coordinator(handle)
    await c._set_handle_clock()
    assert handle.writes == []
    assert c.published == []


async def test_a_clock_set_to_the_date_but_off_is_set_without_a_new_basis():
    """Stamps on a date clock need no basis; the one from the count before
    it is still the one that places the older sessions."""
    handle = ClockHandle(int(time.time()) - 3600)
    old_basis = {"clock": 5000, "offset": 1_790_000_000}
    c = _coordinator(handle, {"clock_basis": old_basis})
    await c._set_handle_clock()
    assert len(handle.writes) == 1
    assert c.data["clock_basis"] == old_basis


@pytest.mark.parametrize("handle", [
    ClockHandle(None),
    ClockHandle(5000, fail_read=True),
    ClockHandle(5000, fail_write=True),
])
async def test_a_clock_that_cannot_be_read_or_set_gets_no_basis(handle):
    """No basis without the write: it would describe a count still running."""
    c = _coordinator(handle)
    await c._set_handle_clock()
    assert "clock_basis" not in c.data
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
    c = _coordinator(handle, {"clock_reading": {"clock": 5000, "at": an_hour_ago}})
    await c._set_handle_clock()
    assert handle.writes == []
    basis = c.data["clock_basis"]
    assert basis == {"clock": 5000, "offset": an_hour_ago - 5000, "open": True}
    # Stamped 20 minutes after that reading, on the same count.
    at, source = c._session_started_at(
        {"timestamp": 5000 + 1200, "duration": 120, "handle_clock": int(time.time())},
        witnessed=False,
    )
    assert source == "handle_clock"
    assert abs(datetime.fromisoformat(at).timestamp() - (an_hour_ago + 1200)) < 2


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
    c = _coordinator(data={"clock_basis": {"clock": 2_643_143,
                                           "offset": set_at - 2_643_143}})
    at, source = _placed(c, {"timestamp": 2_640_000, "duration": 120,
                             "handle_clock": int(time.time())})
    expected = datetime.fromtimestamp(set_at - 3143, timezone.utc)
    assert at == expected.isoformat()
    assert source == "handle_clock"


def test_a_count_stamp_above_the_basis_belongs_to_another_count():
    """Higher than the count ever stood before it was set: stamped on a count
    from before a reset, which nothing here can place."""
    c = _coordinator(data={"clock_basis": {"clock": 2_643_143,
                                           "offset": int(time.time()) - 2_643_143}})
    at, source = _placed(c, {"timestamp": 2_700_000, "duration": 120,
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
