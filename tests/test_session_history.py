"""Collecting the sessions a handle keeps, newest first, one link at a time."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock


from custom_components.philips_sonicare_ble.const import (
    CONF_SERVICES,
    SVC_SENSOR,
    SVC_STORAGE,
)
from custom_components.philips_sonicare_ble.session_history import SessionHistory


def _history():
    h = SessionHistory.__new__(SessionHistory)
    h._store = MagicMock()
    h.sessions, h.missing, h.archived = {}, set(), []
    h.unanswered, h.given_up = {}, set()
    h.known_up_to = None
    h._reset_suspected = False
    return h


# ── Which ids are outstanding ──────────────────────────────────────────────

def test_everything_the_handle_keeps_is_outstanding_newest_first():
    assert _history().outstanding(573, 5) == [573, 572, 571, 570, 569]


def test_held_and_missing_ids_are_not_asked_again():
    h = _history()
    h.sessions = {572: {"session_id": 572}}
    h.missing = {570}
    assert h.outstanding(573, 5) == [573, 571, 569]


def test_missing_ids_out_of_range_are_forgotten():
    h = _history()
    h.missing = {100, 570}
    h.outstanding(573, 5)
    assert h.missing == {570}


def test_nothing_without_a_newest_id():
    assert _history().outstanding(None, 5) == []
    assert _history().outstanding(0, 5) == []


def test_nothing_from_a_handle_that_keeps_no_sessions():
    # Right after a reset the handle reports 0xFFFF as its newest id and 0
    # sessions kept; neither is a session to ask for.
    assert _history().outstanding(0xFFFF, 0) == []
    assert _history().outstanding(0xFFFF, 5) == []
    assert _history().outstanding(140, 0) == []


def test_an_unknown_count_still_asks_for_the_newest():
    assert _history().outstanding(140, None) == [140]


def test_a_reset_handle_reporting_nothing_leaves_the_history_alone():
    h = _history()
    h.sessions = {140: {"session_id": 140, "started_at": "2026-12-20T07:00:00+00:00"}}
    assert h.outstanding(0xFFFF, 0) == []
    assert 140 in h.sessions
    assert h._reset_suspected is False
    assert h.known_up_to is None


def test_a_handle_that_started_its_numbers_over_keeps_the_old_sessions():
    h = _history()
    h.sessions = {500: {"session_id": 500, "started_at": "2026-11-01T07:00:00+00:00"},
                  501: {"session_id": 501, "started_at": None}}
    # Once could be a misreading: nothing is fetched, nothing set aside.
    assert h.outstanding(3, 3) == []
    assert 500 in h.sessions
    assert h.outstanding(3, 3) == [3, 2, 1]
    assert h.sessions == {}
    assert [s["session_id"] for s in h.archived] == [500]
    assert h.placed_count == 1


# ── Judging a count stamp by the one above ────────────────────────────────

def test_a_count_stamp_is_judged_by_the_session_above():
    h = _history()
    h.sessions = {11: {"timestamp": 5000, "started_at": "x"}}
    assert h.chain_reference(10) == (True, 5000)


def test_below_an_unplaced_count_nothing_is_placed():
    h = _history()
    h.sessions = {11: {"timestamp": 5000, "started_at": None}}
    assert h.chain_reference(10) == (False, None)


def test_below_a_date_stamp_the_clock_decides():
    h = _history()
    h.sessions = {11: {"timestamp": 1_795_000_000, "started_at": "x"}}
    assert h.chain_reference(10) == (True, None)


def test_a_gap_above_is_bridged_to_the_nearest_held():
    h = _history()
    h.sessions = {14: {"timestamp": 5000, "started_at": "x"}}
    assert h.chain_reference(10) == (True, 5000)


def _unix(days_ago):
    return int((datetime.now(timezone.utc) - timedelta(days=days_ago)).timestamp())


def test_a_start_must_lie_between_the_dated_sessions_around_it():
    h = _history()
    h.sessions = {
        10: {"timestamp": _unix(10), "duration": 120, "started_at": "x"},
        20: {"timestamp": _unix(2), "duration": 120, "started_at": "x"},
    }

    def iso(days_ago):
        return datetime.fromtimestamp(_unix(days_ago), timezone.utc).isoformat()

    assert h.fits_between(15, iso(5), 120)
    assert not h.fits_between(15, iso(12), 120)   # before 10 ended
    assert not h.fits_between(15, iso(1), 120)    # after 20 began
    assert h.fits_between(25, iso(1), 120)        # nothing dated above
    assert h.fits_between(15, None, 120)


def test_with_nothing_above_the_clock_decides():
    assert _history().chain_reference(10) == (True, None)


# ── Keeping them ───────────────────────────────────────────────────────────

def test_a_later_fetch_does_not_lose_a_start_or_a_pressure_reading():
    h = _history()
    h.add({"session_id": 5, "started_at": "2026-12-01T07:00:00+00:00",
           "time_source": "session_end", "duration": 120,
           "pressure": {"too_high_seconds": 3.0}})
    assert not h.add({"session_id": 5, "started_at": None, "duration": 120})
    assert h.sessions[5]["started_at"] == "2026-12-01T07:00:00+00:00"
    assert h.sessions[5]["pressure_seconds"] == 3.0


def test_recent_lists_placed_sessions_newest_first_without_stamps():
    h = _history()
    for sid, day in ((1, 1), (2, 3), (3, 2)):
        h.add({"session_id": sid, "timestamp": 99,
               "started_at": f"2026-12-0{day}T07:00:00+00:00"})
    h.add({"session_id": 4, "started_at": None})
    assert [s["session_id"] for s in h.recent()] == [2, 3, 1]
    assert "timestamp" not in h.recent()[0]


# ── The loop ───────────────────────────────────────────────────────────────

class StoreHandle:
    """Answers stored-session requests from a dict, like a handle would."""

    def __init__(self, records, *, sleep_after=None):
        self.records = records
        self.asked: list[int] = []
        self.connected = True
        self.sleep_after = sleep_after
        self.direct_session_read = False
        self.last_fetch_outcome = None
        # Ids that time out although the link still looks up - a handle gone
        # to sleep before anybody noticed.
        self.silent: set[int] = set()

    async def fetch_stored_session(self, sid, with_pressure=False, abort=None):
        self.asked.append(sid)
        if self.sleep_after is not None and len(self.asked) > self.sleep_after:
            self.connected = False
            self.last_fetch_outcome = "timeout"
            return None
        if sid in self.silent:
            self.last_fetch_outcome = "timeout"
            return None
        rec = self.records.get(sid)
        self.last_fetch_outcome = "ok" if rec else "not_kept"
        return dict(rec) if rec else None


class _Link:
    def __init__(self, handle):
        self._handle = handle

    @property
    def is_connected(self):
        return self._handle.connected


def _coordinator(handle, data, history=None):
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c.address = "AA:BB:CC:DD:EE:FF"
    c.data = data
    c.history = history or _history()
    c._protocol = handle
    c.transport = _Link(handle)
    c._session_task = None
    c._link_lock = asyncio.Lock()
    c._unanswered_on_link = set()
    c._storage_fetch_active = False
    c.entry = SimpleNamespace(entry_id="e1", options={},
                              data={CONF_SERVICES: [SVC_SENSOR, SVC_STORAGE]})
    c.hass = SimpleNamespace(bus=SimpleNamespace(async_fire=MagicMock()))
    c.async_update_listeners = MagicMock()
    c._reread_storage_counters = AsyncMock()
    c._is_esp_bridge = False
    c._use_condor = False
    return c


def _date_record(sid, days_ago, duration=120):
    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=days_ago)
    return {"session_id": sid, "timestamp": int(start.timestamp()),
            "duration": duration, "routine_length": 120,
            "pressure": {"too_high_seconds": 2.0}}


async def test_the_loop_fetches_newest_first_and_announces_each(monkeypatch):
    handle = StoreHandle({sid: _date_record(sid, 10 - sid) for sid in range(5, 10)})
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 5})
    # Collecting began at 4: everything above ran while nobody listened.
    c.history.known_up_to = 4
    await c._run_backfill()
    assert handle.asked == [9, 8, 7, 6, 5]
    assert sorted(c.history.sessions) == [5, 6, 7, 8, 9]
    assert c.history.sessions[9]["time_source"] == "handle_date"
    assert c.history.sessions[9]["pressure_seconds"] == 2.0
    events = [call.args[1] for call in c.hass.bus.async_fire.call_args_list]
    assert [e["session_id"] for e in events] == [9, 8, 7, 6, 5]
    assert all(e["backfill"] for e in events)


async def test_the_first_run_fills_the_history_without_events():
    handle = StoreHandle({sid: _date_record(sid, 10 - sid) for sid in range(5, 10)})
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 5})
    await c._run_backfill()
    assert sorted(c.history.sessions) == [5, 6, 7, 8, 9]
    assert c.history.known_up_to == 9
    c.hass.bus.async_fire.assert_not_called()


async def test_sessions_after_the_first_run_are_announced_across_links():
    """The first link gets through part of what the handle kept before it
    goes to sleep; the next one finishes it - still without events - and
    announces only the sessions run since."""
    records = {sid: _date_record(sid, 1) for sid in range(1, 13)}
    handle = StoreHandle(records, sleep_after=3)
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 9})
    await c._run_backfill()
    assert sorted(c.history.sessions) == [7, 8, 9]
    handle.sleep_after = None
    handle.connected = True  # the next connect
    c.data = {"latest_session_id": 12, "session_count": 12}
    await c._run_backfill()
    assert sorted(c.history.sessions) == list(range(1, 13))
    events = [call.args[1] for call in c.hass.bus.async_fire.call_args_list]
    assert [e["session_id"] for e in events] == [12, 11, 10]


def test_where_collecting_began_is_kept_and_set_again_after_a_reset():
    h = _history()
    h.outstanding(573, 5)
    assert h.known_up_to == 573
    assert h._data_to_save()["known_up_to"] == 573
    h.sessions = {573: {"session_id": 573, "started_at": None}}
    h.outstanding(3, 3)
    h.outstanding(3, 3)
    assert h.known_up_to == 3
    assert not h.is_news(3)


async def test_the_loop_stops_when_the_handle_goes_to_sleep():
    handle = StoreHandle({sid: _date_record(sid, 1) for sid in range(1, 10)},
                         sleep_after=3)
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 9})
    await c._run_backfill()
    assert handle.asked == [9, 8, 7, 6]
    # Nothing marked missing for a handle that went away.
    assert c.history.missing == set()
    assert sorted(c.history.sessions) == [7, 8, 9]


async def test_the_loop_stops_for_brushing():
    handle = StoreHandle({sid: _date_record(sid, 1) for sid in range(1, 10)})
    data = {"latest_session_id": 9, "session_count": 9}
    c = _coordinator(handle, data)
    orig = handle.fetch_stored_session

    async def fetch(sid, **kw):
        rec = await orig(sid, **kw)
        if sid == 8:
            c.data = {**c.data, "brushing_state": "on"}
        return rec

    handle.fetch_stored_session = fetch
    await c._run_backfill()
    assert handle.asked == [9, 8]


async def test_ids_the_handle_cannot_answer_are_noted_and_skipped():
    handle = StoreHandle({9: _date_record(9, 1), 7: _date_record(7, 2)})
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 3})
    await c._run_backfill()
    assert c.history.missing == {8}
    assert sorted(c.history.sessions) == [7, 9]


async def test_a_handle_that_stops_answering_on_a_live_link_loses_nothing():
    handle = StoreHandle({sid: _date_record(sid, 1) for sid in range(1, 10)})
    handle.silent = {7, 6, 5}
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 9})
    await c._run_backfill()
    assert handle.asked == [9, 8, 7]
    assert c.history.missing == set()
    assert c.history.outstanding(9, 9) == [7, 6, 5, 4, 3, 2, 1]


def test_a_session_unanswered_on_three_connects_is_given_up():
    h = _history()
    assert h.note_unanswered(140) is False
    assert h.note_unanswered(140) is False
    assert h.unanswered == {140: 2}
    assert h.note_unanswered(140) is True
    assert h.missing == {140}
    assert h.unanswered == {}
    assert h._data_to_save()["missing"] == [140]


def test_an_answer_clears_the_unanswered_count():
    h = _history()
    h.note_unanswered(140)
    h.add({"session_id": 140, "started_at": "2026-12-20T07:00:00+00:00",
           "timestamp": 1})
    assert h.unanswered == {}


def test_the_unanswered_count_is_saved():
    h = _history()
    h.note_unanswered(140)
    assert h._data_to_save()["unanswered"] == {"140": 1}


async def test_a_session_that_never_answers_is_skipped_after_three_connects(caplog):
    """Seen on an HX991X: one session timed out on every connect, and the
    backfill stopped at it each time, so nothing below it was ever fetched."""
    import logging

    handle = StoreHandle({sid: _date_record(sid, 1) for sid in range(1, 10)})
    handle.silent = {9}
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 3})
    caplog.set_level(logging.INFO,
                     logger="custom_components.philips_sonicare_ble.coordinator")
    for _connect in range(2):
        c._unanswered_on_link = set()
        await c._run_backfill()
        assert sorted(c.history.sessions) == []
    c._unanswered_on_link = set()
    await c._run_backfill()
    assert c.history.missing == {9}
    assert sorted(c.history.sessions) == [7, 8]
    assert "went unanswered on 3 connects in a row" in caplog.text


async def test_a_session_counts_once_per_link():
    handle = StoreHandle({})
    handle.silent = {9}
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 1})
    for _attempt in range(3):
        await c._run_backfill()
    assert c.history.unanswered == {9: 1}
    assert c.history.missing == set()


async def test_a_handle_gone_to_sleep_does_not_count_against_the_session():
    handle = StoreHandle({sid: _date_record(sid, 1) for sid in range(1, 10)},
                         sleep_after=0)
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 9})
    await c._run_backfill()
    assert c.history.unanswered == {}


async def test_a_link_that_dropped_and_came_back_does_not_count():
    """A bridge reconnects faster than a 30 s fetch: the link looks up again
    afterwards, but the silence came from the drop, not the session."""
    handle = StoreHandle({})
    handle.silent = {9}
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 1})
    c.transport.disconnect_count = 4
    orig = handle.fetch_stored_session

    async def fetch(sid, **kw):
        c.transport.disconnect_count += 1
        return await orig(sid, **kw)

    handle.fetch_stored_session = fetch
    await c._run_backfill()
    assert c.history.unanswered == {}


async def test_brushing_during_the_fetch_does_not_count():
    handle = StoreHandle({})
    handle.silent = {9}
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 1})
    orig = handle.fetch_stored_session

    async def fetch(sid, **kw):
        rec = await orig(sid, **kw)
        c.data = {**c.data, "brushing_state": "on"}
        return rec

    handle.fetch_stored_session = fetch
    await c._run_backfill()
    assert c.history.unanswered == {}


async def test_the_backfill_does_not_wait_again_for_a_session_unanswered_at_connect():
    handle = StoreHandle({8: _date_record(8, 1)})
    c = _coordinator(handle, {"latest_session_id": 9, "session_count": 2})
    c._unanswered_on_link = {9}
    await c._run_backfill()
    assert handle.asked == []


async def test_one_link_fetches_everything_kept():
    """As the manufacturer's app on its first sync: all of it on one link,
    not in parts that wake the handle again for each."""
    handle = StoreHandle({sid: _date_record(sid, 1) for sid in range(1, 450)})
    c = _coordinator(handle, {"latest_session_id": 449, "session_count": 449})
    await c._run_backfill()
    assert len(handle.asked) == 449
    assert c.history.outstanding(449, 449) == []


async def test_count_stamps_from_before_a_reset_are_kept_undated():
    """Session 11 on the current count, 10 on an older one that ran higher:
    10 is above 11 and cannot be placed, and neither can 9 below it - though
    9's stamp would fit under the clock."""
    clock = 50_000
    handle = StoreHandle({
        11: {"session_id": 11, "timestamp": 40_000, "duration": 120, "routine_length": 120},
        10: {"session_id": 10, "timestamp": 90_000, "duration": 120, "routine_length": 120},
        9: {"session_id": 9, "timestamp": 30_000, "duration": 120, "routine_length": 120},
    })
    orig = handle.fetch_stored_session

    async def fetch(sid, **kw):
        rec = await orig(sid, **kw)
        rec["handle_clock"] = clock
        return rec

    handle.fetch_stored_session = fetch
    c = _coordinator(handle, {"latest_session_id": 11, "session_count": 3})
    await c._run_backfill()
    assert c.history.sessions[11]["started_at"] is not None
    assert c.history.sessions[10]["started_at"] is None
    assert c.history.sessions[9]["started_at"] is None
    # Kept, so they are not asked for again; not listed, having no start.
    assert c.history.outstanding(11, 3) == []
    assert [s["session_id"] for s in c.history.recent()] == [11]


async def test_date_stamps_below_a_reset_are_still_placed():
    handle = StoreHandle({
        11: {"session_id": 11, "timestamp": 40_000, "duration": 120,
             "routine_length": 120, "handle_clock": 50_000},
        10: {"session_id": 10, "timestamp": 90_000, "duration": 120,
             "routine_length": 120, "handle_clock": 50_000},
        9: {**_date_record(9, 30), "handle_clock": 50_000},
    })
    c = _coordinator(handle, {"latest_session_id": 11, "session_count": 3})
    await c._run_backfill()
    assert c.history.sessions[9]["time_source"] == "handle_date"


# ── Dating afterwards ──────────────────────────────────────────────────────

async def test_sessions_held_without_a_start_are_dated_by_a_basis_added_later():
    """The clock was set by something else before the count was ever read
    here: 571..573 are held undated. A reading from elsewhere places them;
    a session from an older count above the reading stays undated, and a
    start already known is left alone."""
    now = int(time.time())
    handle = StoreHandle({})
    c = _coordinator(handle, {"latest_session_id": 573, "session_count": 4})
    c.async_set_updated_data = lambda d: setattr(c, "data", d)
    for sid, stamp in ((573, 2_640_000), (572, 2_630_000), (571, 2_700_000)):
        c.history.add({"session_id": sid, "timestamp": stamp, "duration": 120,
                       "started_at": None})
    c.history.add({"session_id": 570, "timestamp": 2_600_000, "duration": 120,
                   "started_at": "2026-11-01T07:00:00+00:00",
                   "time_source": "handle_clock"})
    read_at = now - 600
    placed = c.add_clock_basis(2_643_143, read_at, 573)
    assert placed == 2
    offset = read_at - 2_643_143
    got = datetime.fromisoformat(c.history.sessions[573]["started_at"]).timestamp()
    assert abs(got - (2_640_000 + offset)) < 1
    assert c.history.sessions[572]["time_source"] == "handle_clock"
    # Above the reading: ran on a count from before a reset.
    assert c.history.sessions[571]["started_at"] is None
    assert c.history.sessions[570]["started_at"] == "2026-11-01T07:00:00+00:00"


async def test_a_basis_ending_below_the_session_above_lifts_the_chain():
    """1039 ran on an old count up to a known reading; 1040 began a new one.
    1039's stamp lies far above 1040's - a reset, which the basis accounts
    for - so the basis places it."""
    now = int(time.time())
    c = _coordinator(StoreHandle({}), {"latest_session_id": 1040, "session_count": 2})
    c.async_set_updated_data = lambda d: setattr(c, "data", d)
    c.history.add({"session_id": 1040, "timestamp": 4_600, "duration": 120,
                   "started_at": datetime.fromtimestamp(now - 86400, timezone.utc).isoformat(),
                   "time_source": "handle_clock"})
    c.history.add({"session_id": 1039, "timestamp": 5_962_260, "duration": 120,
                   "started_at": None})
    read_at = now - 86400 - 3600
    assert c.add_clock_basis(6_000_000, read_at, 1039) == 1
    got = datetime.fromisoformat(c.history.sessions[1039]["started_at"]).timestamp()
    assert abs(got - (read_at - (6_000_000 - 5_962_260))) < 1


async def test_progress_is_shown_while_fetching_and_cleared_after():
    handle = StoreHandle({sid: _date_record(sid, 1) for sid in range(1, 6)})
    c = _coordinator(handle, {"latest_session_id": 5, "session_count": 5})
    seen = []
    orig = handle.fetch_stored_session

    async def fetch(sid, **kw):
        seen.append(dict(c.sync_progress))
        return await orig(sid, **kw)

    handle.fetch_stored_session = fetch
    await c._run_backfill()
    assert [p["done"] for p in seen] == [0, 1, 2, 3, 4]
    assert {p["total"] for p in seen} == {5}
    assert c.sync_progress is None


def _undated(sid, stamp, duration=120):
    return {"session_id": sid, "timestamp": stamp, "duration": duration,
            "routine_length": 120, "started_at": None, "time_source": None}


def _dated(sid, when, duration=120):
    return {"session_id": sid, "timestamp": int(when), "duration": duration,
            "routine_length": 120, "time_source": "handle_date",
            "started_at": datetime.fromtimestamp(when, timezone.utc).isoformat()}


def _estimating(sessions):
    c = _coordinator(StoreHandle({}), {"latest_session_id": max(sessions)})
    c.history.sessions = sessions
    c.history.save = MagicMock()
    return c


T0 = 1_790_000_000


def test_a_run_is_dated_from_its_estimated_start_and_marked():
    c = _estimating({1: _dated(1, T0), 2: _undated(2, 100), 3: _undated(3, 40_000),
                     4: _dated(4, T0 + 90_000)})
    result = c.estimate_run(2, 3, T0 + 3_600)
    assert result["status"] == "ok" and result["placed"] == 2
    s = c.history.sessions
    assert s[2]["time_source"] == s[3]["time_source"] == "estimated"
    assert datetime.fromisoformat(s[3]["started_at"]).timestamp() == T0 + 3_600 + 39_900
    c.history.save.assert_called_once()


def test_a_run_that_would_overlap_its_dated_neighbours_is_refused():
    c = _estimating({1: _dated(1, T0), 2: _undated(2, 100), 3: _undated(3, 40_000),
                     4: _dated(4, T0 + 20_000)})
    assert c.estimate_run(2, 3, T0 + 3_600)["status"] == "overlaps"
    assert c.estimate_run(2, 3, T0 + 60)["status"] == "overlaps"
    assert c.history.sessions[2]["started_at"] is None


def test_sessions_of_two_counts_are_not_one_run():
    c = _estimating({2: _undated(2, 50_000), 3: _undated(3, 10)})
    assert c.estimate_run(2, 3, T0)["status"] == "not_one_count"


def test_known_starts_in_a_run_are_kept():
    known = _dated(3, T0 + 500)
    c = _estimating({2: _undated(2, 100), 3: {**known, "timestamp": 400}})
    c.estimate_run(2, 3, T0)
    assert c.history.sessions[3]["time_source"] == "handle_date"
