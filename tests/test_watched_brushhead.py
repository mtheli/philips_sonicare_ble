"""The head read live, for a session the handle filed without one.

A handle keeps a session stopped early open for about half a minute. Taken
off in that time, the head is missing from the record, though its serial was
read while brushing.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from custom_components.philips_sonicare_ble.classic_protocol import StoredHead
from custom_components.philips_sonicare_ble.condor_adapter import map_port_props
from custom_components.philips_sonicare_ble.const import (
    CHAR_BRUSHHEAD_LIFETIME_LIMIT,
    CHAR_BRUSHHEAD_LIFETIME_USAGE,
    CHAR_BRUSHHEAD_SERIAL,
    CHAR_BRUSHING_STATE,
    CHAR_BRUSHING_TIME,
    CONF_CONDOR_PORTS,
    CONF_SERVICES,
    SVC_CONDOR,
)
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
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
from .test_condor_live_session import FIXTURE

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


# ── Condor ──────────────────────────────────────────────────────────────────

HEAD_CONDOR = "04:01:02:03:04:05:06"
SERIAL = [4, 1, 2, 3, 4, 5, 6]
OTHER = [4, 9, 9, 9, 9, 9, 9]


@pytest.fixture
async def condor(hass):
    """The same brush, spoken to by port."""
    brush = Brush(hass)
    c = brush.c
    c._use_condor = True
    c._connected_latest_id = 42
    c.entry = type("Entry", (), {
        "options": {}, "entry_id": "e1", "data": {CONF_SERVICES: [SVC_CONDOR],
                                CONF_CONDOR_PORTS: {"1": ["SessionStorage", "SessionStorage.b"]}},
    })()
    # What the handle filed is put in by files().
    c._after_condor_stop = lambda: None
    c._start_backfill = lambda: None
    c._start_counterfeit_timer = lambda: None
    brush.port = lambda port, **props: c._on_condor_delta(map_port_props(port, props))
    assert c.keeps_history
    yield brush
    await hass.async_block_till_done()


async def test_the_real_condor_session_keeps_its_head(condor):
    """A run with a short stop in it; the head came off 3 s after the end."""
    condor.c.data.update(latest_session_id=99, last_session={"session_id": 99})
    for frame in json.loads(FIXTURE.read_text())["frames"]:
        if "props" in frame:
            condor.port(frame["port"], **frame["props"])
    assert condor.c._head_on_link is None
    assert "_head_unread" not in condor.c.data
    assert len(condor.c._watched_runs) == 1
    session = condor.files(100, 160)
    assert _serial(session) == (HEAD_CONDOR, "live")
    # As reported after the stop, the session counted in.
    assert session["brushhead_usage"] == 19158


async def test_a_condor_swap_in_a_pause_leaves_it_open(condor):
    condor.port("BrushHead", SerialNumber=SERIAL)
    condor.port("Sonicare", HandleState=2)
    condor.port("RoutineStatus", Duration=20)
    condor.port("Sonicare", HandleState=1)
    condor.port("BrushHead", SerialNumber=[0] * 7)
    condor.port("BrushHead", SerialNumber=OTHER)
    condor.port("Sonicare", HandleState=2)
    condor.port("RoutineStatus", Duration=21)
    condor.port("RoutineStatus", Duration=40)
    condor.port("Sonicare", HandleState=1)
    assert _serial(condor.files(101, 40)) == (None, None)


async def test_a_condor_session_after_a_swap_starts_over(condor):
    """The time stood until the next session began; that one is its own."""
    condor.port("BrushHead", SerialNumber=SERIAL)
    condor.port("Sonicare", HandleState=2)
    condor.port("RoutineStatus", Duration=20)
    condor.port("Sonicare", HandleState=1)
    condor.port("BrushHead", SerialNumber=OTHER)
    condor.port("Sonicare", HandleState=2)
    condor.port("RoutineStatus", Duration=1)
    condor.port("RoutineStatus", Duration=30)
    condor.port("Sonicare", HandleState=1)
    assert _serial(condor.files(102, 30)) == ("04:09:09:09:09:09:09", "live")
    assert _serial(condor.files(101, 20, ago=40)) == (HEAD_CONDOR, "live")


@pytest.mark.parametrize("together", [False, True])
@pytest.mark.parametrize("swap", [False, True])
async def test_a_condor_run_going_on(condor, swap, together):
    """The start and the time further on may come in one update."""
    condor.port("BrushHead", SerialNumber=SERIAL)
    condor.port("Sonicare", HandleState=2)
    condor.port("RoutineStatus", Duration=20)
    condor.port("Sonicare", HandleState=1)
    if swap:
        condor.port("BrushHead", SerialNumber=OTHER)
    started = map_port_props("Sonicare", {"HandleState": 2})
    timed = map_port_props("RoutineStatus", {"Duration": 22})
    if together:
        condor.c._on_condor_state({**started, **timed})
    else:
        condor.c._on_condor_state(started)
        condor.c._on_condor_state(timed)
    condor.port("RoutineStatus", Duration=40)
    condor.port("Sonicare", HandleState=1)
    assert _serial(condor.files(43, 40)) == (
        (None, None) if swap else (HEAD_CONDOR, "live"))


async def test_a_classic_swap_between_stop_and_going_on(brush):
    brush.head(RAW_VALID)
    brush.runs(20)
    brush.head(RAW_ZERO)
    brush.head(RAW_OTHER)
    brush.state(ON)
    brush.time(21)
    brush.time(40)
    brush.state(ABORTED)
    assert _serial(brush.files(43, 40)) == (None, None)


# ── How worn the head is ────────────────────────────────────────────────────

async def _rereads(brush, usage, meanwhile=None):
    """The rest of the head's data, read once its serial was reported."""
    async def read_chars(chars):
        if meanwhile:
            meanwhile()
        return {CHAR_BRUSHHEAD_LIFETIME_LIMIT: (21600).to_bytes(2, "little"),
                CHAR_BRUSHHEAD_LIFETIME_USAGE: usage.to_bytes(2, "little")}

    brush.c._protocol.read_chars = read_chars
    with patch("custom_components.philips_sonicare_ble.coordinator.asyncio.sleep"):
        await PhilipsSonicareCoordinator._read_brushhead_chars(brush.c)


@pytest.fixture
def connected(brush, monkeypatch):
    monkeypatch.setattr(type(brush.c.transport), "is_connected", True, raising=False)
    return brush


async def test_the_usage_comes_with_the_head(connected):
    connected.head(RAW_VALID)
    await _rereads(connected, 5543)
    connected.runs(19)
    connected.head(RAW_ZERO)
    session = connected.files(45, 19)
    assert _serial(session) == (SERIAL_VALID, "live")
    assert session["brushhead_usage"] == 5543


async def test_one_read_after_the_stop_is_better(connected):
    connected.head(RAW_VALID)
    await _rereads(connected, 5543)
    connected.runs(19)
    await _rereads(connected, 5562)
    connected.head(RAW_ZERO)
    assert connected.files(45, 19)["brushhead_usage"] == 5562


async def test_a_head_swapped_while_read_gets_no_usage(connected):
    """The answer can still be of the head before."""
    connected.head(RAW_VALID)
    await _rereads(connected, 9000, lambda: connected.head(RAW_OTHER))
    connected.runs(19)
    session = connected.files(45, 19)
    assert _serial(session) == (SERIAL_OTHER, "live")
    assert "brushhead_usage" not in session


async def test_the_usage_does_not_pass_to_the_next_head(connected):
    connected.head(RAW_VALID)
    await _rereads(connected, 9000)
    connected.runs(19)
    connected.head(RAW_ZERO)
    connected.head(RAW_OTHER)
    connected.runs(30)
    assert "brushhead_usage" not in connected.files(46, 30)
    assert connected.files(45, 19, ago=40)["brushhead_usage"] == 9000


async def test_a_usage_only_held_is_not_taken(brush):
    """On display from before; it can be of another head."""
    with_head(brush.c)
    brush.head(RAW_VALID)
    brush.runs(19)
    assert "brushhead_usage" not in brush.files(45, 19)
