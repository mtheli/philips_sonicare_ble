"""The last second of a session that runs to its end comes after the end."""
from __future__ import annotations

from datetime import datetime

import pytest

from custom_components.philips_sonicare_ble.const import HANDLE_STATE_RUNNING

from .test_kids_lost_link import (  # noqa: F401
    HANDLE_STATE_STANDBY, HELD, _report, link)


def _end_of(record):
    return datetime.fromisoformat(record["started_at"]).timestamp() + record["duration"]


def _brush_to(c, seconds):
    _report(c, handle_state_value=HANDLE_STATE_STANDBY, brushing_state="off",
            brushing_time=0)
    _report(c, brushing_state="on")
    _report(c, handle_state_value=HANDLE_STATE_RUNNING)
    _report(c, brushing_time=1)
    _report(c, brushing_time=seconds)


async def test_the_last_second_after_the_end_is_counted(link):
    """As a Prestige reports it: end, 120, standby, within 40 ms."""
    _brush_to(link, 119)
    _report(link, brushing_state="off")
    first = link.data["last_session"]
    assert (first["source"], first["duration"]) == ("observed", 119)

    _report(link, brushing_time=120)
    _report(link, handle_state_value=HANDLE_STATE_STANDBY)

    record = link.data["last_session"]
    assert (record["source"], record["duration"]) == ("observed", 120)
    assert record["previous_id"] == HELD["session_id"]
    assert _end_of(record) == pytest.approx(_end_of(first), abs=0.01)
    # What the head of the session is matched by follows along.
    (run,) = link._watched_runs
    assert run["duration"] == 120
    assert run["started"].isoformat() == record["started_at"]
    assert len(link.fetches) == 1


async def test_a_wiped_timer_leaves_the_duration(link):
    _brush_to(link, 32)
    _report(link, brushing_state="off")
    _report(link, brushing_time=0)
    assert link.data["last_session"]["duration"] == 32


async def test_a_reading_long_after_the_end_is_not_its_last_second(link):
    _brush_to(link, 119)
    _report(link, brushing_state="off")
    filed_at, ended, duration = link._just_filed
    link._just_filed = (filed_at - 5, ended, duration)
    _report(link, brushing_time=120)
    assert link.data["last_session"]["duration"] == 119


async def test_a_new_session_does_not_lengthen_the_one_before(link):
    _brush_to(link, 10)
    _report(link, brushing_state="off")
    _report(link, brushing_state="on", brushing_time=1)
    _report(link, brushing_time=15)
    assert link.data["last_session"]["duration"] == 10
    _report(link, brushing_state="off")
    assert link.data["last_session"]["duration"] == 15


async def test_the_record_of_the_handle_is_not_touched(link):
    _brush_to(link, 119)
    _report(link, brushing_state="off")
    link.data["last_session"] = stored = {**HELD, "session_id": 701, "duration": 119}
    _report(link, brushing_time=120)
    assert link.data["last_session"] == stored


async def test_a_handle_with_only_its_state(link):
    """A Sonicare for Kids gives no brushing state."""
    _report(link, handle_state_value=HANDLE_STATE_STANDBY, brushing_time=0)
    _report(link, handle_state_value=HANDLE_STATE_RUNNING, brushing_time=1)
    _report(link, brushing_time=59)
    _report(link, handle_state_value=HANDLE_STATE_STANDBY)
    _report(link, brushing_time=60)
    assert link.data["last_session"]["duration"] == 60
