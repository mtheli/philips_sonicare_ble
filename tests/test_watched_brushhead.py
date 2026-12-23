"""The head read live, for a session the handle filed without one.

A handle keeps a session stopped early open for about half a minute. Taken
off in that time, the head is missing from the record, though its serial was
read while brushing.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from custom_components.philips_sonicare_ble.classic_protocol import StoredHead
from custom_components.philips_sonicare_ble.const import (
    CHAR_BRUSHHEAD_SERIAL,
    CHAR_BRUSHING_STATE,
    CHAR_BRUSHING_TIME,
)

from .test_brushhead_connect_probe import (
    RAW_OTHER,
    RAW_VALID,
    RAW_ZERO,
    SERIAL_OTHER,
    SERIAL_VALID,
    make_coordinator,
    with_head,
)

OFF, ON, PAUSE, COMPLETE, ABORTED = range(5)


class Brush:
    """A brush on a link, seen through the live callback."""

    def __init__(self, hass):
        self.c = make_coordinator(hass)
        self.c._start_session_end_task = lambda **kw: None
        self.c._subscribe_sensor_data = self.c._read_brushhead_chars
        self.c._watch_timer = lambda *a: None
        self.c.data["last_session"] = {"session_id": 42}
        self.live = self.c._make_live_callback()

    def head(self, raw):
        self.live(CHAR_BRUSHHEAD_SERIAL, raw)

    def state(self, value):
        self.live(CHAR_BRUSHING_STATE, bytes([value]))

    def runs(self, seconds, end=ABORTED, start=0):
        self.state(ON)
        self.time(start + 1)
        self.time(start + seconds)
        self.state(end)

    def time(self, seconds):
        self.live(CHAR_BRUSHING_TIME, seconds.to_bytes(2, "little"))

    def files(self, sid, duration, head=None, ago=0):
        """The handle's record, and then its head, as the fetch notes them."""
        started = datetime.now(timezone.utc) - timedelta(seconds=duration + ago)
        self.c.history.sessions[sid] = {
            "session_id": sid, "duration": duration,
            "started_at": started.isoformat(timespec="seconds"),
        }
        self.c.history.set_brushhead(sid, head, self.c._watched_head(sid))
        return self.c.history.sessions[sid]


@pytest.fixture
async def brush(hass):
    yield Brush(hass)
    await hass.async_block_till_done()


def _serial(session):
    return session["brushhead_serial"], session.get("brushhead_source")


@pytest.mark.parametrize("end", [ABORTED, OFF, PAUSE])
async def test_head_taken_off_after_the_stop(brush, end):
    brush.head(RAW_VALID)
    brush.runs(20, end)
    brush.head(RAW_ZERO)
    session = brush.files(43, 20)
    assert _serial(session) == (SERIAL_VALID, "live")
    assert "brushhead_usage" not in session


async def test_the_next_head_gets_the_next_session(brush):
    brush.head(RAW_VALID)
    brush.runs(20)
    brush.head(RAW_ZERO)
    assert _serial(brush.files(43, 20)) == (SERIAL_VALID, "live")
    brush.head(RAW_OTHER)
    brush.runs(20)
    brush.head(RAW_ZERO)
    assert _serial(brush.files(44, 20)) == (SERIAL_OTHER, "live")


async def test_the_record_comes_first(brush):
    brush.head(RAW_VALID)
    brush.runs(25)
    session = brush.files(43, 25, StoredHead(SERIAL_OTHER, 60, "clean"))
    assert _serial(session) == (SERIAL_OTHER, None)


async def test_a_serial_held_from_before_does_not_count(brush):
    """The sensor shows the last head known; this link has read none."""
    with_head(brush.c)
    brush.runs(20)
    assert brush.c.data["brushhead_serial"] == SERIAL_VALID
    assert _serial(brush.files(43, 20)) == (None, None)


async def test_a_serial_from_the_last_link_does_not_count(brush):
    brush.head(RAW_VALID)
    brush.c._forget_link_head()
    brush.runs(20)
    assert _serial(brush.files(43, 20)) == (None, None)


async def test_a_head_first_read_while_brushing_counts(brush):
    brush.state(ON)
    brush.time(5)
    brush.head(RAW_VALID)
    brush.time(20)
    brush.state(ABORTED)
    assert _serial(brush.files(43, 20)) == (SERIAL_VALID, "live")


@pytest.mark.parametrize("change", [(RAW_OTHER,), (RAW_ZERO,), (RAW_ZERO, RAW_VALID)])
async def test_a_change_while_brushing_leaves_it_open(brush, change):
    brush.head(RAW_VALID)
    brush.state(ON)
    brush.time(5)
    for raw in change:
        brush.head(raw)
    brush.time(20)
    brush.state(ABORTED)
    assert _serial(brush.files(43, 20)) == (None, None)


async def test_a_swap_in_a_pause_leaves_it_open(brush):
    brush.head(RAW_VALID)
    brush.runs(20, PAUSE)
    brush.head(RAW_ZERO)
    brush.head(RAW_OTHER)
    brush.runs(2, start=20)
    assert _serial(brush.files(43, 22)) == (None, None)


async def test_a_pause_with_the_same_head_is_one_session(brush):
    brush.head(RAW_VALID)
    brush.runs(20, PAUSE)
    brush.runs(30, start=20)
    assert len(brush.c._watched_runs) == 1
    assert _serial(brush.files(43, 50)) == (SERIAL_VALID, "live")


async def test_two_runs_alike_with_different_heads_stay_open(brush):
    brush.head(RAW_VALID)
    brush.runs(20)
    brush.head(RAW_OTHER)
    brush.runs(21)
    assert _serial(brush.files(43, 20, ago=25)) == (None, None)


@pytest.mark.parametrize(("sid", "duration", "ago"), [
    (42, 20, 0),      # filed before this run began
    (43, 40, 0),      # not as long
    (43, 20, 3600),   # another hour
])
async def test_another_session_does_not_get_the_head(brush, sid, duration, ago):
    brush.head(RAW_VALID)
    brush.runs(20)
    assert _serial(brush.files(sid, duration, ago=ago)) == (None, None)


async def test_a_later_record_keeps_where_the_head_is_from(brush):
    brush.head(RAW_VALID)
    brush.runs(20)
    session = brush.files(43, 20)
    brush.c.history.add({**session, "pressure": {"too_high_seconds": 1.0}})
    held = brush.c.history.sessions[43]
    assert held["pressure_seconds"] == 1.0
    assert _serial(held) == (SERIAL_VALID, "live")
