"""How long a handle says each of its sessions was brushed too hard.

Beside the routine record, a handle with a pressure sensor files how long
the session spent at each of three levels of pressure. These tests pin the
decoding against records taken from a real handle, the exchange that fetches
one, and what the integration makes of it.

The records come from a handle reporting model HX999X. The time too hard
was also counted from the same sessions' pressure recordings, which gives
the reading a second source.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.philips_sonicare_ble.classic_protocol import (
    ClassicProtocol,
    decode_pressure_summary,
)
from custom_components.philips_sonicare_ble.const import (
    CONF_SERVICES,
    HANDLE_STATE_RUNNING,
    SVC_SENSOR,
    SVC_STORAGE,
)

from .conftest import load_json_fixture

CAPTURE = load_json_fixture("classic_hx999x_pressure_summaries.json")


def _summary(sid: int) -> tuple[list[bytes], list[bytes]]:
    rec = CAPTURE["sessions"][str(sid)]
    return ([bytes.fromhex(rec["summary_record"])],
            [bytes.fromhex(rec["summary_header"])])


def _duration(sid: int) -> int:
    routine = bytes.fromhex(CAPTURE["sessions"][str(sid)]["routine_record"])
    return int.from_bytes(routine[7:9], "little")


@pytest.mark.parametrize("sid", ["336", "337", "338"])
def test_the_summary_agrees_with_the_recording(sid):
    """Two sources for one number: the summary's first level and the
    samples the pressure recording flags as too hard."""
    out = decode_pressure_summary(*_summary(int(sid)), int(sid), _duration(int(sid)))
    assert out == {"too_high_seconds": CAPTURE["sessions"][sid]["too_high_seconds"]}


def test_a_hard_session_reads_higher_than_a_light_one():
    hard = decode_pressure_summary(*_summary(337), 337, 120)
    light = decode_pressure_summary(*_summary(338), 338, 120)
    assert hard["too_high_seconds"] > light["too_high_seconds"]


def test_a_summary_of_another_length_of_session_is_not_this_one():
    """The record does not name its session. One left over from another
    session gives itself away by not adding up to this one's length."""
    assert decode_pressure_summary(*_summary(337), 337, 160) is None
    assert decode_pressure_summary(*_summary(336), 336, 120) is None


def test_a_header_for_another_session_disowns_the_summary():
    pieces, _ = _summary(337)
    _, other = _summary(338)
    assert decode_pressure_summary(pieces, other, 337, 120) is None


def test_without_a_header_the_length_still_vouches():
    pieces, _ = _summary(337)
    assert decode_pressure_summary(pieces, [], 337, 120) == {"too_high_seconds": 19.7}


@pytest.mark.parametrize("pieces", [
    [],
    [b"\x00"],
    [bytes.fromhex("0000b107f30d")],
    [bytes.fromhex("0100b107f30d2b19a200")],
    [bytes.fromhex("0000b107f30d2b19a200"), bytes.fromhex("01")],
])
def test_a_short_or_odd_summary_is_no_reading(pieces):
    assert decode_pressure_summary(pieces, [], 337, 120) is None


class StoringHandle:
    """A handle that answers both kinds of record for one session.

    The routine record on the data characteristic, then the status on the
    control point; the pressure summary led by its transfer header. A kind
    it has nothing of for the session is answered with a status alone.
    """

    def __init__(self, sid: int, *, keeps_summary=True, summary_status=0,
                 status_first=False, silent_on_summary=False):
        rec = CAPTURE["sessions"][str(sid)]
        self.sid = sid
        self.routine = bytes.fromhex(rec["routine_record"])
        self.pieces, self.header = _summary(sid)
        self.keeps_summary = keeps_summary
        self.summary_status = summary_status
        self.status_first = status_first
        self.silent_on_summary = silent_on_summary
        self.kind = 0
        self.writes: list[tuple[str, bytes]] = []
        self.subscribed: set[str] = set()
        self._cbs: dict[str, object] = {}
        self.is_connected = True

    async def read_char(self, uuid):
        if uuid.endswith("40d0"):
            return self.sid.to_bytes(2, "little")
        if uuid.endswith("4050"):
            return (2611367).to_bytes(4, "little")
        return None

    async def subscribe(self, uuid, cb):
        self.subscribed.add(uuid)
        self._cbs[uuid[-4:]] = cb

    async def unsubscribe(self, uuid):
        self.subscribed.discard(uuid)
        self._cbs.pop(uuid[-4:], None)

    def _notify(self, suffix, data):
        cb = self._cbs.get(suffix)
        if cb:
            cb(f"477ea600-a260-11e4-ae37-0002a5d5{suffix}", data)

    async def write_char(self, uuid, data):
        self.writes.append((uuid[-4:], bytes(data)))
        if uuid.endswith("40d5"):
            self.kind = data[0]
        if not (uuid.endswith("4110") and data[0] == 0):
            return
        if self.kind == 0:
            self._notify("4100", self.routine)
            self._notify("4110", b"\x00")
            return
        if self.silent_on_summary:
            return
        if not self.keeps_summary:
            self._notify("4110", b"\x01")
            return
        for h in self.header:
            self._notify("40e0", h)
        if self.status_first:
            # A relayed link can deliver the status ahead of the piece.
            self._notify("4110", bytes([self.summary_status]))
            loop = asyncio.get_running_loop()
            for piece in self.pieces:
                loop.call_later(0.02, self._notify, "4100", piece)
            return
        for piece in self.pieces:
            self._notify("4100", piece)
        self._notify("4110", bytes([self.summary_status]))


def _protocol(transport):
    proto = ClassicProtocol(transport)
    proto.model = "HX999X"
    return proto


async def test_pressure_is_asked_for_after_the_routine_record():
    """Which session once, then each kind in turn - and the routine kind back.

    The handle counts its records per selected kind and reports the count as
    the selection changes, so a fetch that left the other kind selected
    would leave the session counter describing something else.
    """
    handle = StoringHandle(337)
    out = await _protocol(handle).fetch_stored_session(337, with_pressure=True)

    assert out["session_id"] == 337
    assert out["pressure"] == {"too_high_seconds": 19.7}
    assert handle.writes == [
        ("40e0", (337).to_bytes(2, "little")),
        ("40d5", b"\x00"), ("4110", b"\x00"),
        ("40d5", b"\x05"), ("4110", b"\x00"),
        ("40d5", b"\x00"),
    ]
    assert not handle.subscribed


async def test_without_pressure_the_exchange_is_unchanged():
    handle = StoringHandle(337)
    out = await _protocol(handle).fetch_stored_session(337)

    assert "pressure" not in out
    assert [u for u, _ in handle.writes] == ["40e0", "40d5", "4110"]
    assert not handle.subscribed


async def test_a_handle_with_nothing_filed_says_so():
    """Answered with status 1 and no data."""
    handle = StoringHandle(337, keeps_summary=False)
    out = await _protocol(handle).fetch_stored_session(337, with_pressure=True)

    assert out["session_id"] == 337
    assert out["pressure"] == {"status": "not_kept"}
    assert handle.writes[-1] == ("40d5", b"\x00")


async def test_a_summary_that_never_comes_costs_only_itself():
    """The routine record arrived; losing it over the summary would be the
    wrong way round. The open transfer is taken back."""
    handle = StoringHandle(337, silent_on_summary=True)
    out = await _protocol(handle).fetch_stored_session(
        337, timeout=0.1, with_pressure=True)

    assert out["session_id"] == 337
    assert "pressure" not in out
    assert ("4110", b"\x02") in handle.writes
    assert handle.writes[-1] == ("40d5", b"\x00")
    assert not handle.subscribed


async def test_a_status_ahead_of_the_piece_is_waited_out():
    handle = StoringHandle(337, status_first=True)
    out = await _protocol(handle).fetch_stored_session(337, with_pressure=True)
    assert out["pressure"]["too_high_seconds"] == 19.7


# ── The coordinator ─────────────────────────────────────────────────────────

def _coordinator(services=(SVC_STORAGE, SVC_SENSOR), *, bridge=False):
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c._backfill_task = None
    c._live_chars = []
    c.address = "AA:BB:CC:DD:EE:FF"
    c._use_condor = False
    c._is_esp_bridge = bridge
    c._listeners = {}
    c._session_peak = 0
    c._place_attempts = {}
    c._pressure_attempts = {}
    c._pressure_tried_on_link = set()
    c._storage_fetch_active = False
    c.data = {}
    c.entry = SimpleNamespace(data={CONF_SERVICES: list(services)}, options={})
    c._protocol = SimpleNamespace(direct_session_read=False)
    return c


def test_only_a_handle_with_a_pressure_sensor_is_asked():
    assert _coordinator()._keeps_pressure_records
    assert not _coordinator(services=(SVC_STORAGE,))._keeps_pressure_records
    kids = _coordinator()
    kids._protocol.direct_session_read = True
    assert not kids._keeps_pressure_records


def test_the_counters_mid_fetch_are_not_readings():
    """Selecting the pressure kind makes the handle report sixteen."""
    c = _coordinator()
    c.data = {"session_count": 446, "latest_session_id": 573}
    # Only the bookkeeping this test is about.
    c._update_counterfeit = lambda old, new: None
    c._update_stored_session = lambda old, new, parsed: None
    c._storage_fetch_active = True
    out = c._apply_parsed({"session_count": 16, "latest_session_id": 573,
                           "battery": 80})
    assert out["session_count"] == 446
    assert out["battery"] == 80


def test_a_known_recording_is_not_replaced_with_nothing():
    c = _coordinator()
    known = {"too_high_seconds": 49.6}
    c.data = {"last_session": {"session_id": 573, "pressure": known}}
    record = {"session_id": 573}
    c._settle_pressure(record)
    assert record["pressure"] == known


def test_a_missing_recording_is_asked_for_again_but_not_forever():
    c = _coordinator()
    held = {"session_id": 573}
    for _ in range(c.MAX_PRESSURE_ATTEMPTS):
        assert c._pressure_outstanding(held)
        c._settle_pressure({**held, "pressure_asked": True})
        # Not again on the same link - the next connect asks.
        assert not c._pressure_outstanding(held)
        c._pressure_tried_on_link.clear()
    assert not c._pressure_outstanding(held)


async def test_a_bridge_passes_every_piece_while_the_recording_arrives():
    """A bridge forwards one notification per characteristic per interval,
    and the summary follows the routine record within a fraction of a
    second on the same characteristics. The limit is lifted for the fetch
    and put back to the configured one."""
    c = _coordinator(bridge=True)
    calls = []

    async def throttle(ms):
        calls.append(ms)
        return True

    async def fetch(session_id, with_pressure=False, abort=None):
        calls.append(("fetch", with_pressure, c._storage_fetch_active))
        return None

    c.transport = SimpleNamespace(set_notify_throttle=throttle, is_connected=False)
    c._protocol.fetch_stored_session = fetch
    c.STORAGE_COUNTER_GRACE_S = 0.05
    await c._fetch_stored_session(573)
    assert calls == [0, ("fetch", True, True), 500]
    assert c._storage_fetch_active is False
    # Closed a moment longer, for a counter still on its way through a relay.
    assert c._storage_counters_unreliable()
    await asyncio.sleep(0.1)
    assert not c._storage_counters_unreliable()


# ── The entity ──────────────────────────────────────────────────────────────

def _sensor(record):
    from custom_components.philips_sonicare_ble.sensor import (
        SonicareLastSessionHighPressureSensor,
    )
    sensor = SonicareLastSessionHighPressureSensor.__new__(
        SonicareLastSessionHighPressureSensor)
    sensor.coordinator = SimpleNamespace(data={"last_session": record})
    return sensor


def test_the_sensor_reports_the_time_brushed_too_hard():
    pressure = {"too_high_seconds": 19.7}
    sensor = _sensor({"session_id": 337, "started_at": "2026-08-16T21:19:00+00:00",
                      "pressure": pressure})

    assert sensor.native_value == 19.7
    attrs = sensor.extra_state_attributes
    assert attrs == {"session_id": 337,
                     "started_at": "2026-08-16T21:19:00+00:00"}


def _filing_coordinator(held, fetched):
    c = _coordinator()
    c.data = {"last_session": held}
    c.transport = SimpleNamespace(is_connected=True)
    c._link_lock = asyncio.Lock()
    c._unanswered_on_link = set()
    c.STORAGE_COUNTER_GRACE_S = 0

    async def fetch(session_id, with_pressure=False, abort=None):
        return dict(fetched)

    c._protocol.fetch_stored_session = fetch
    c.published = []
    c.async_set_updated_data = c.published.append
    return c


WATCHED = {"session_id": 573, "duration": 120, "routine_length": 120,
           "started_at": "2026-12-08T07:01:00+00:00",
           "time_source": "session_end", "source": "retained_session"}


async def test_a_later_recording_does_not_move_a_filed_session():
    """Asking again for the recording must not place the session again.

    A watched session is placed to the second. Placed a second time from
    the handle's counter it would land a minute off - a new state, which
    an automation on the last session reads as somebody brushing again.
    """
    pressure = {"too_high_seconds": 49.6}
    c = _filing_coordinator(dict(WATCHED), {
        "session_id": 573, "duration": 120, "routine_length": 120,
        "timestamp": 100, "handle_clock": 400, "pressure": pressure})

    await c._run_session_end(573, witnessed=False)

    filed = c.published[-1]["last_session"]
    assert filed["started_at"] == WATCHED["started_at"]
    assert filed["time_source"] == "session_end"
    assert filed["pressure"]["too_high_seconds"] == 49.6


async def test_a_fetch_that_brings_nothing_new_files_nothing():
    c = _filing_coordinator(dict(WATCHED), {
        "session_id": 573, "duration": 120, "routine_length": 120,
        "timestamp": 100, "handle_clock": 400})
    await c._run_session_end(573, witnessed=False)
    assert c.published == []


def test_a_recording_held_outlives_the_handle_forgetting_it():
    c = _coordinator()
    known = {"too_high_seconds": 49.6}
    c.data = {"last_session": {"session_id": 573, "pressure": known}}
    record = {"session_id": 573, "pressure": {"status": "not_kept"}}
    c._settle_pressure(record)
    assert record["pressure"] == known


async def test_a_refused_header_leaves_the_length_to_vouch():
    class NoHeader(StoringHandle):
        async def subscribe(self, uuid, cb):
            if uuid.endswith("40e0"):
                raise RuntimeError("not permitted")
            await super().subscribe(uuid, cb)

    handle = NoHeader(337)
    out = await _protocol(handle).fetch_stored_session(337, with_pressure=True)
    assert out["session_id"] == 337
    assert out["pressure"] == {"too_high_seconds": 19.7}
    assert not handle.subscribed


@pytest.mark.parametrize("record", [
    {"session_id": 500, "pressure": {"status": "not_kept"}},
    {"session_id": 500},
])
def test_no_recording_is_no_reading_rather_than_zero(record):
    sensor = _sensor(record)
    assert sensor.native_value is None
    assert sensor.extra_state_attributes is None


# ── Asking at the right moment, and again where it pays ────────────────────

def test_a_session_said_to_have_none_is_asked_again():
    """Right after a session the handle may not have filed its summary yet.
    "None" is a try that did not work out - not a reading that is gone."""
    c = _coordinator()
    c.data = {"latest_session_id": 573}
    record = {"session_id": 573, "pressure": {"status": "not_kept"},
              "pressure_asked": True}
    c._settle_pressure(record)
    assert "pressure" not in record
    assert c._pressure_attempts[573] == 1
    # Asked again on the next link, not this one.
    assert not c._pressure_outstanding({"session_id": 573})
    c._pressure_tried_on_link.clear()
    assert c._pressure_outstanding({"session_id": 573})


async def test_a_throttle_that_stays_on_skips_the_recording():
    """Limited, the summary or its status could be held back behind the
    routine record's."""
    c = _coordinator(bridge=True)
    seen = []

    async def throttle(ms):
        return False

    async def fetch(session_id, with_pressure=False, abort=None):
        seen.append(with_pressure)

    c.transport = SimpleNamespace(set_notify_throttle=throttle)
    c._protocol.fetch_stored_session = fetch
    c.STORAGE_COUNTER_GRACE_S = 0
    await c._fetch_stored_session(573)
    assert seen == [False]


class FlakyHandle(StoringHandle):
    """Leaves the first request for one kind unanswered, then answers -
    and answers the abandoned one late, after it was taken back."""

    def __init__(self, sid, *, flaky_kind, late_status=None, **kw):
        super().__init__(sid, **kw)
        self.flaky_kind = flaky_kind
        self.late_status = late_status
        self.dropped = False

    async def write_char(self, uuid, data):
        if (uuid.endswith("4110") and data[0] == 0
                and self.kind == self.flaky_kind and not self.dropped):
            self.dropped = True
            self.writes.append((uuid[-4:], bytes(data)))
            return
        if uuid.endswith("4110") and data[0] == 2 and self.late_status is not None:
            self.writes.append((uuid[-4:], bytes(data)))
            self._notify("4110", bytes([self.late_status]))
            return
        await super().write_char(uuid, data)


@pytest.mark.parametrize("kind", [0, 5])
async def test_a_transfer_left_unanswered_is_asked_for_again(kind):
    handle = FlakyHandle(337, flaky_kind=kind)
    out = await _protocol(handle).fetch_stored_session(
        337, timeout=0.1, with_pressure=True)
    assert out["session_id"] == 337
    assert out["pressure"]["too_high_seconds"] == 19.7
    # The session is selected once; only the kind is asked for again.
    assert [u for u, _ in handle.writes].count("40e0") == 1
    assert ("4110", b"\x02") in handle.writes


async def test_an_answer_to_the_take_back_is_not_the_next_request():
    """The status the handle sends as it drops a transfer must not end the
    request that follows. (One arriving after that request went out would;
    the recording then counts as a try and is asked for on the next
    connect.)"""
    handle = FlakyHandle(337, flaky_kind=5, late_status=1)
    out = await _protocol(handle).fetch_stored_session(
        337, timeout=0.1, with_pressure=True)
    assert out["pressure"]["too_high_seconds"] == 19.7


def _waiting_coordinator(handle_state, brushing_state):
    c = _coordinator()
    c.SESSION_END_POLL_S = 0.01
    c.SESSION_END_SETTLE_S = 0.01
    c.SESSION_END_MAX_WAIT_S = 0.2
    c.data = {"handle_state_value": handle_state, "brushing_state": brushing_state}
    return c


def _later(c, delay, **changes):
    async def change():
        await asyncio.sleep(delay)
        c.data = {**c.data, **changes}
    return asyncio.ensure_future(change())


async def test_the_record_is_asked_for_once_the_handle_has_settled():
    c = _waiting_coordinator(2, "off")
    _later(c, 0.05, handle_state_value=1)
    loop = asyncio.get_running_loop()
    start = loop.time()
    assert await c._await_handle_at_rest()
    assert 0.05 <= loop.time() - start < c.SESSION_END_MAX_WAIT_S


async def test_brushing_again_calls_the_fetch_off():
    c = _waiting_coordinator(2, "pause")
    _later(c, 0.05, brushing_state="on")
    assert not await c._await_handle_at_rest()


async def test_the_update_that_ends_the_session_is_not_read_as_brushing_on():
    """The wait starts at once, inside the update that reports the end and
    before that update is published - so the data it first sees still
    says brushing."""
    c = _waiting_coordinator(2, "on")
    task = asyncio.Task(c._await_handle_at_rest(),
                        loop=asyncio.get_running_loop(), eager_start=True)
    c.data = {"handle_state_value": 1, "brushing_state": "off"}
    assert await task


async def test_a_handle_that_keeps_running_is_asked_anyway():
    """Stopped early, a handle stays in the running state for a while in
    case brushing resumes - longer than it stays awake afterwards."""
    c = _waiting_coordinator(2, "pause")
    loop = asyncio.get_running_loop()
    start = loop.time()
    assert await c._await_handle_at_rest()
    assert loop.time() - start >= c.SESSION_END_MAX_WAIT_S - 0.02


async def test_a_watched_session_is_dated_from_its_end_not_the_fetch():
    """Without a stamp to place it, a watched session is counted back from
    its end. The record is fetched a few seconds after the session ended;
    those seconds are not part of the session."""
    from datetime import datetime, timedelta, timezone

    c = _filing_coordinator({"session_id": 572, "started_at": "x"}, {
        "session_id": 573, "duration": 120, "routine_length": 120})
    ended = datetime.now(timezone.utc) - timedelta(seconds=17)
    await c._run_session_end(None, witnessed=True, ended_at=ended)

    filed = c.published[-1]["last_session"]
    assert filed["time_source"] == "session_end"
    assert filed["started_at"] == (ended - timedelta(seconds=120)).isoformat()


async def test_a_reconnect_selects_session_records_first():
    c = _coordinator()
    writes = []

    async def write_char(uuid, data):
        writes.append((uuid[-4:], bytes(data)))

    c.transport = SimpleNamespace(write_char=write_char)
    await c._select_routine_records()
    assert writes == [("40d5", b"\x00")]

    plain = _coordinator(services=(SVC_STORAGE,))
    plain.transport = c.transport
    await plain._select_routine_records()
    assert writes == [("40d5", b"\x00")]


# ── What the card reads ─────────────────────────────────────────────────────

def _last_session_attrs(record):
    from custom_components.philips_sonicare_ble.sensor import (
        SonicareLastSessionSensor,
    )
    sensor = SonicareLastSessionSensor.__new__(SonicareLastSessionSensor)
    sensor.coordinator = SimpleNamespace(data={"last_session": record})
    sensor._model = "HX999X"
    return sensor.extra_state_attributes


def test_the_last_session_carries_the_time_brushed_too_hard():
    pressure = {"too_high_seconds": 19.7}
    attrs = _last_session_attrs({"session_id": 337, "duration": 120,
                                 "routine_length": 120, "pressure": pressure})
    assert attrs["pressure_seconds"] == 19.7


@pytest.mark.parametrize("pressure", [None, {"status": "not_kept"}])
def test_no_reading_leaves_the_attribute_out_rather_than_zero(pressure):
    """Read as a number, a missing value is zero - a session brushed gently
    throughout. So there is no value rather than an empty one."""
    record = {"session_id": 500, "duration": 120, "routine_length": 120}
    if pressure is not None:
        record["pressure"] = pressure
    assert "pressure_seconds" not in _last_session_attrs(record)


# ── Review follow-ups ───────────────────────────────────────────────────────

class OvertakingHandle(StoringHandle):
    """Sends the status of a pressure transfer first, the header and the
    pieces after it - as a relayed link can deliver them."""

    def __init__(self, sid, *, status=0, **kw):
        super().__init__(sid, **kw)
        self.status = status

    async def write_char(self, uuid, data):
        if uuid.endswith("4110") and data[0] == 0 and self.kind == 5:
            self.writes.append((uuid[-4:], bytes(data)))
            self._notify("4110", bytes([self.status]))
            loop = asyncio.get_running_loop()
            loop.call_later(0.05, lambda: [self._notify("40e0", h) for h in self.header])
            for i, piece in enumerate(self.pieces):
                loop.call_later(0.06 + 0.001 * i, self._notify, "4100", piece)
            return
        await super().write_char(uuid, data)


@pytest.mark.parametrize("status", [0, 1])
async def test_a_header_overtaken_by_the_status_still_counts(status):
    handle = OvertakingHandle(337, status=status)
    out = await _protocol(handle).fetch_stored_session(337, with_pressure=True)
    assert out["pressure"]["too_high_seconds"] == 19.7
    assert out["pressure_asked"]


async def test_complete_with_nothing_received_is_not_none_kept():
    """Ended as complete and nothing came: lost on the way, which is worth
    asking again - unlike the handle saying it keeps none."""
    class Empty(StoringHandle):
        async def write_char(self, uuid, data):
            if uuid.endswith("4110") and data[0] == 0 and self.kind == 5:
                self.writes.append((uuid[-4:], bytes(data)))
                self._notify("4110", b"\x00")
                return
            await super().write_char(uuid, data)

    out = await _protocol(Empty(337)).fetch_stored_session(337, with_pressure=True)
    assert "pressure" not in out
    assert out["pressure_asked"]


async def test_brushing_again_calls_the_recording_off():
    handle = StoringHandle(337)
    out = await _protocol(handle).fetch_stored_session(
        337, with_pressure=True, abort=lambda: True)
    assert out["session_id"] == 337
    assert "pressure" not in out and "pressure_asked" not in out
    assert ("40d5", b"\x05") not in handle.writes


def test_a_recording_never_asked_for_is_not_a_try():
    """A bridge that kept its limit, or brushing that started again: the
    handle was not asked, so it did not fail to answer."""
    c = _coordinator()
    c.data = {"latest_session_id": 573}
    c._settle_pressure({"session_id": 573})
    assert 573 not in c._pressure_attempts
    assert c._pressure_outstanding({"session_id": 573})


async def test_a_fetch_without_pressure_leaves_the_counters_believed():
    """Only selecting another kind changes what the counters describe."""
    c = _coordinator(services=(SVC_STORAGE,))
    seen = []

    async def fetch(session_id, with_pressure=False, abort=None):
        seen.append(c._storage_counters_unreliable())

    c._protocol.fetch_stored_session = fetch
    c.transport = SimpleNamespace(is_connected=True)
    await c._fetch_stored_session(573)
    assert seen == [False]
    assert not c._storage_counters_unreliable()


async def test_the_counters_are_read_again_once_sessions_are_selected():
    """What the handle reported while the pressure kind was selected was set
    aside - including the session that just ended being filed."""
    from custom_components.philips_sonicare_ble.classic_protocol import (
        ClassicProtocol,
    )
    c = _coordinator()
    c.data = {"latest_session_id": 573, "session_count": 445}
    c.STORAGE_COUNTER_GRACE_S = 5
    reads = []

    async def fetch(session_id, with_pressure=False, abort=None):
        return None

    async def read_chars(uuids):
        reads.append([u[-4:] for u in uuids])
        return {uuids[0]: (574).to_bytes(2, "little"),
                uuids[1]: (446).to_bytes(2, "little")}

    c._protocol.fetch_stored_session = fetch
    c._protocol.read_chars = read_chars
    c._protocol.parse_results = ClassicProtocol(None).parse_results
    c.transport = SimpleNamespace(is_connected=True)
    published = []
    c._apply_parsed = lambda parsed, counters_checked=False: (
        published.append((parsed, counters_checked)) or {**c.data, **parsed})
    c.async_set_updated_data = lambda data: None
    await c._fetch_stored_session(573)
    assert reads == [["40d0", "40d2"]]
    parsed, checked = published[-1]
    assert checked
    assert parsed["latest_session_id"] == 574 and parsed["session_count"] == 446
    # Notifications are still set aside for the grace period.
    assert c._storage_counters_unreliable()


async def test_a_session_filed_during_the_fetch_is_fetched_next():
    """It could not start a fetch of its own - there was one running."""
    c = _filing_coordinator({"session_id": 572, "started_at": "x"}, {})
    calls = []

    async def run(session_id, witnessed=True, ended_at=None):
        calls.append(session_id)
        if len(calls) == 1:
            c.data = {"latest_session_id": 574,
                      "last_session": {"session_id": 573, "started_at": "y"}}

    c._run_session_end = run
    await c._run_session_end_and_catch_up(None, True, None)
    assert calls == [None, 574]


async def test_no_catch_up_when_the_newest_is_held():
    c = _filing_coordinator({"session_id": 573, "started_at": "x"}, {})
    c.data = {**c.data, "latest_session_id": 573}
    calls = []

    async def run(session_id, witnessed=True, ended_at=None):
        calls.append(session_id)

    c._run_session_end = run
    await c._run_session_end_and_catch_up(None, True, None)
    assert calls == [None]


# ── Two sessions back to back ───────────────────────────────────────────────
# Seen in the field: 597 ran 120 s, 598 started two seconds after it and ran
# 105 s. The record fetched after 598 ended was 597's - 598 is filed only as
# the handle switches off. Counted back from the end just seen, 597 landed on
# top of 598. The handle stamped 597 itself, and that stamp is what places it.

def _observed(previous_id, duration):
    """What watching a session end files before the handle has."""
    return {"session_id": None, "previous_id": previous_id,
            "duration": duration, "source": "observed",
            "time_source": "session_end"}


@pytest.mark.parametrize("second", [105, 120, 10])
async def test_the_record_of_the_first_of_two_sessions_keeps_its_own_start(second):
    """Whatever the second one ran - shorter, the same, a 10 s re-brush."""
    import time
    from datetime import datetime, timedelta, timezone

    now = int(time.time())
    first_start = now - 2 - second - 2 - 120   # its end, a gap, the second, settle
    # The second session's end was seen; its watch inherited the id before
    # the first, so the first's record does not read as "not filed yet".
    c = _filing_coordinator(_observed(596, second), {
        "session_id": 597, "duration": 120, "routine_length": 120,
        "timestamp": first_start})
    ended = datetime.now(timezone.utc) - timedelta(seconds=2)
    await c._run_session_end(None, witnessed=True, ended_at=ended)

    filed = c.published[-1]["last_session"]
    assert filed["session_id"] == 597
    assert filed["time_source"] == "handle_date"
    assert filed["started_at"] == datetime.fromtimestamp(
        first_start, timezone.utc).isoformat()


async def test_a_watched_session_is_placed_by_its_stamp():
    import time
    from datetime import datetime, timedelta, timezone

    stamp = int(time.time()) - 125
    c = _filing_coordinator(_observed(572, 120), {
        "session_id": 573, "duration": 120, "routine_length": 120,
        "timestamp": stamp})
    ended = datetime.now(timezone.utc) - timedelta(seconds=4)
    await c._run_session_end(None, witnessed=True, ended_at=ended)

    filed = c.published[-1]["last_session"]
    assert filed["time_source"] == "handle_date"
    assert filed["started_at"] == datetime.fromtimestamp(
        stamp, timezone.utc).isoformat()


async def test_a_stamp_ending_in_the_future_falls_back_to_the_seen_end():
    """A clock running a little ahead, within what is left unset, puts the
    end of a session just finished after now. Watched, its end is known."""
    import time
    from datetime import datetime, timedelta, timezone

    c = _filing_coordinator(_observed(572, 120), {
        "session_id": 573, "duration": 120, "routine_length": 120,
        "timestamp": int(time.time()) - 118})
    ended = datetime.now(timezone.utc) - timedelta(seconds=1)
    await c._run_session_end(None, witnessed=True, ended_at=ended)

    filed = c.published[-1]["last_session"]
    assert filed["time_source"] == "session_end"
    assert filed["started_at"] == (ended - timedelta(seconds=120)).isoformat()


async def test_an_unwatched_record_without_a_usable_stamp_is_not_filed():
    import time

    c = _filing_coordinator({"session_id": 572, "started_at": "x"}, {
        "session_id": 573, "duration": 120, "routine_length": 120,
        "timestamp": int(time.time()) - 118})
    await c._run_session_end(None, witnessed=False)
    assert not any(p.get("last_session", {}).get("session_id") == 573
                   for p in c.published)


# ── Timer watch: changes that fall between the connect read and the subscribe ─
# Seen in the field: connected 18:11:31, brushing from 18:11:34. The timer
# counted up live, the handle stayed "standby" for the whole session: the
# read came too early, the subscribe too late. The timer reports every second
# while the motor runs, so its first step after a rest and its stall in a
# running session each have the state read once.

STALL = 0.05
_STATES = {b"\x00": "off", b"\x01": "on", b"\x02": "pause"}


def _watching_coordinator(data, answer, *, live_chars=None, subscribed=3):
    from custom_components.philips_sonicare_ble.const import (
        CHAR_BRUSHING_STATE, LIVE_READ_CHARS,
    )

    c = _coordinator()
    c.data = dict(data)
    c.hass = None
    c.entry.async_create_background_task = (
        lambda hass, coro, name: asyncio.get_running_loop().create_task(coro))
    c.TIMER_STALL_SECONDS = STALL
    c.transport = SimpleNamespace(is_connected=True)
    c._live_chars = list(LIVE_READ_CHARS if live_chars is None else live_chars)
    c._notify_chars = []
    c.asked = []
    c.sensor_subscribes = 0

    async def subscribe_notifications(chars, cb):
        return subscribed

    async def read_chars(chars):
        c.asked.append(list(chars))
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    def process(results):
        state = results.get(CHAR_BRUSHING_STATE)
        return {**c.data, **({"brushing_state": _STATES[state]} if state else {})}

    async def subscribe_sensor_data():
        c.sensor_subscribes += 1

    c._protocol = SimpleNamespace(direct_session_read=False,
                                  subscribe_notifications=subscribe_notifications,
                                  read_chars=read_chars)
    c._process_results = process
    c._subscribe_sensor_data = subscribe_sensor_data
    c._make_live_callback = lambda: (lambda *a: None)
    c.async_set_updated_data = lambda data: setattr(c, "data", data)
    return c


def _step(c, value):
    from custom_components.philips_sonicare_ble.const import CHAR_BRUSHING_TIME

    old = dict(c.data)
    c.data = {**old, "brushing_time": value}
    c._watch_timer(CHAR_BRUSHING_TIME, old, c.data)


async def _settle(seconds=0.0):
    await asyncio.sleep(seconds)
    for _ in range(5):
        await asyncio.sleep(0)


async def test_nothing_is_read_on_subscribing_to_a_handle_at_rest():
    c = _watching_coordinator({"brushing_state": "off"}, {})
    assert await c._start_state_notifications() == 3
    await _settle(3 * STALL)
    assert c.asked == []


async def test_a_session_started_before_the_subscribe_is_seen():
    from custom_components.philips_sonicare_ble.const import (
        CHAR_BRUSHING_STATE, CHAR_HANDLE_STATE, CHAR_LATEST_SESSION_ID,
        CHAR_SESSION_ID,
    )
    c = _watching_coordinator({"brushing_state": "off", "brushing_time": 120},
                              {CHAR_BRUSHING_STATE: b"\x01"})
    await c._start_state_notifications()
    _step(c, 1)
    await _settle()
    assert c.asked == [[CHAR_HANDLE_STATE, CHAR_BRUSHING_STATE,
                        CHAR_SESSION_ID, CHAR_LATEST_SESSION_ID]]
    assert c.data["brushing_state"] == "on"
    c._cancel_stall_watch()


async def test_a_timer_counting_on_is_read_only_at_its_first_step():
    from custom_components.philips_sonicare_ble.const import CHAR_BRUSHING_STATE
    c = _watching_coordinator({"brushing_state": "off"},
                              {CHAR_BRUSHING_STATE: b"\x01"})
    await c._start_state_notifications()
    for value in range(1, 8):
        _step(c, value)
        await _settle(STALL / 4)
    assert len(c.asked) == 1
    c._cancel_stall_watch()


async def test_a_repeated_timer_value_is_no_step():
    c = _watching_coordinator({"brushing_state": "off", "brushing_time": 5}, {})
    await c._start_state_notifications()
    _step(c, 5)
    await _settle(2 * STALL)
    assert c.asked == []


async def test_a_pause_is_not_read_and_the_next_step_reads_again():
    from custom_components.philips_sonicare_ble.const import CHAR_BRUSHING_STATE
    c = _watching_coordinator({"brushing_state": "off"},
                              {CHAR_BRUSHING_STATE: b"\x02"})
    await c._start_state_notifications()
    _step(c, 30)
    await _settle(3 * STALL)
    assert c.data["brushing_state"] == "pause"
    assert len(c.asked) == 1
    _step(c, 31)
    await _settle()
    assert len(c.asked) == 2
    c._cancel_stall_watch()


async def test_a_session_ended_before_the_subscribe_is_seen():
    from custom_components.philips_sonicare_ble.const import CHAR_BRUSHING_STATE
    c = _watching_coordinator({"brushing_state": "on", "brushing_time": 118},
                              {CHAR_BRUSHING_STATE: b"\x00"})
    await c._start_state_notifications()
    await _settle()
    assert c.asked == []
    await _settle(2 * STALL)
    assert len(c.asked) == 1
    assert c.data["brushing_state"] == "off"


async def test_a_kids_session_ended_before_the_subscribe_is_seen():
    """A Kids handle has no brushing state: the handle's own state says it."""
    from custom_components.philips_sonicare_ble.const import (
        CHAR_BRUSHING_STATE, HANDLE_STATE_RUNNING, LIVE_READ_CHARS,
    )
    kids = [ch for ch in LIVE_READ_CHARS if ch != CHAR_BRUSHING_STATE]
    c = _watching_coordinator({"handle_state_value": HANDLE_STATE_RUNNING},
                              {}, live_chars=kids)
    await c._start_state_notifications()
    await _settle(2 * STALL)
    assert len(c.asked) == 1
    assert CHAR_BRUSHING_STATE not in c.asked[0]


async def test_a_stall_is_read_once():
    from custom_components.philips_sonicare_ble.const import CHAR_BRUSHING_STATE
    c = _watching_coordinator({"brushing_state": "on"},
                              {CHAR_BRUSHING_STATE: b"\x01"})
    await c._start_state_notifications()
    await _settle(5 * STALL)
    assert len(c.asked) == 1


async def test_a_running_timer_is_no_stall():
    from custom_components.philips_sonicare_ble.const import CHAR_BRUSHING_STATE
    c = _watching_coordinator({"brushing_state": "on"},
                              {CHAR_BRUSHING_STATE: b"\x01"})
    await c._start_state_notifications()
    for value in range(40, 52):
        _step(c, value)
        await _settle(STALL / 3)
    assert c.asked == []  # running as read, and its timer says so too
    c._cancel_stall_watch()


async def test_a_failed_read_leaves_the_state_standing():
    c = _watching_coordinator({"brushing_state": "off"}, RuntimeError("gone"))
    await c._start_state_notifications()
    _step(c, 1)
    await _settle()
    assert c.asked and c.data["brushing_state"] == "off"
    assert not c._state_read_pending
    c._cancel_stall_watch()


async def test_a_condor_handle_is_not_watched():
    c = _watching_coordinator({"brushing_state": "off"}, {})
    c._use_condor = True
    _step(c, 1)
    await _settle(2 * STALL)
    assert c.asked == []


async def test_a_session_running_at_the_subscribe_gets_its_sensor_stream():
    c = _watching_coordinator({"brushing_state": "on"}, {})
    await c._start_state_notifications()
    assert c.sensor_subscribes == 1
    c._cancel_stall_watch()


# ── Saying that something is on its way ─────────────────────────────────────
# A card shows it beside the session just finished, whose record is still to
# replace what was watched.

def _watch_fetching(c):
    said = []
    c.async_update_listeners = lambda: said.append(c.fetching_quietly)
    return said


@pytest.mark.parametrize("ending", ["record", "nothing", "error"])
async def test_the_fetch_after_a_session_is_announced_and_called_off(ending):
    c = _filing_coordinator({"session_id": 572, "started_at": "x"}, {})
    c.SESSION_END_SETTLE_S = c.SESSION_END_POLL_S = 0
    said = _watch_fetching(c)
    during = []

    async def fetch(_sid):
        during.append(c.fetching_quietly)
        if ending == "error":
            raise RuntimeError("link gone")
        return None if ending == "nothing" else {
            "session_id": 572, "duration": 120, "routine_length": 120}

    c._fetch_stored_session = fetch
    c._start_after_session = lambda: None
    await c._run_session_end_and_catch_up(None, True, None)
    assert during == [True]
    # Once on, once off: no flicker between the wait and the fetch.
    assert said == [True, False]


async def test_a_handle_still_running_after_the_stop_is_not_being_read():
    """Up to sixteen seconds after an early stop, and brushing may go on."""
    c = _filing_coordinator({"session_id": 572, "started_at": "x"}, {})
    c.SESSION_END_POLL_S = 0
    c.data = {**c.data, "handle_state_value": HANDLE_STATE_RUNNING}
    said = _watch_fetching(c)
    c._start_after_session = lambda: None
    task = asyncio.ensure_future(c._run_session_end_and_catch_up(None, True, None))
    for _ in range(5):
        await asyncio.sleep(0)
    assert said == []
    c.data = {**c.data, "brushing_state": "on"}
    await task
    assert said == []
