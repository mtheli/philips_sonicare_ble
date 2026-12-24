"""The handle's own record of a finished session.

A session is only fully described after it has ended, and the live values
say the least at exactly that moment: the handle wipes its timer as it
stops. The record it keeps instead is what these tests are about - decoding
it, asking for it at the right time, and not losing it over a restart.

The decoded values here come from a capture taken on a handle reporting
model HX999X, where the same recording also carried the live characteristics
of that session, so every field has a second source.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from custom_components.philips_sonicare_ble.classic_protocol import (
    decode_session_record,
)
from custom_components.philips_sonicare_ble.const import HANDLE_STATE_RUNNING

from .conftest import load_json_fixture

CAPTURE = load_json_fixture("classic_hx999x_stored_session.json")
RECORD = bytes.fromhex(CAPTURE["stored_session"]["routine_record"])


def _u16(hex_str: str) -> int:
    return int.from_bytes(bytes.fromhex(hex_str)[:2], "little")


def test_the_record_agrees_with_the_live_session_it_describes():
    """Every decoded field, against the same session as it was watched.

    The capture holds both halves: what the handle reported while brushing,
    and what it later said about that session when asked. Pinning the record
    against the live readings is what makes the layout a measurement rather
    than a reading of the bytes that happens to look sensible - a wrong
    offset produces a plausible number, not an error.
    """
    live = CAPTURE["live"]
    out = decode_session_record(RECORD, CAPTURE["model"], chunked=True)

    assert out["session_id"] == _u16(live["latest_session_id"])
    assert out["duration"] == live["brushing_time_peak_seconds"]
    assert out["routine_length"] == _u16(live["routine_length"])
    # A Prestige reports its selected routine as an id of its own; that is
    # the reading the record has to match, not the other mode characteristic.
    assert out["brushing_mode_value"] == int(live["available_routine_ids"], 16)
    assert out["intensity_value"] == int(live["intensity"], 16)


def test_the_transfer_header_announces_the_record():
    """The reply that precedes a record says how long it will be.

    Length plus the leading byte the decoder skips - which is why a record
    is one byte longer than announced, and why a short answer is refused
    rather than decoded.
    """
    header = bytes.fromhex(CAPTURE["stored_session"]["transfer_header"])
    announced = int.from_bytes(header[2:6], "little")
    assert int.from_bytes(header[0:2], "little") == _u16(
        CAPTURE["live"]["latest_session_id"])
    assert len(RECORD) == announced + 1


def test_decodes_the_captured_record():
    out = decode_session_record(RECORD, "HX999X", chunked=True)
    assert out["session_id"] == 335
    assert out["duration"] == 160
    assert out["routine_length"] == 160
    assert out["intensity"] == "low"


def test_mode_follows_the_model_not_the_offset():
    """Where the mode sits in the record differs per handle.

    The models that report their selected routine as an id read it from one
    byte, the rest read the mode index from another. Both are plausible
    numbers, so picking the wrong one is silently wrong rather than an
    error - which is why it is pinned here.
    """
    routine_id_model = decode_session_record(RECORD, "HX999X", chunked=True)
    index_model = decode_session_record(RECORD, "HX992X", chunked=True)
    assert routine_id_model["brushing_mode_value"] == 1
    assert index_model["brushing_mode_value"] == 0
    assert routine_id_model["brushing_mode"] != index_model["brushing_mode"]


@pytest.mark.parametrize("payload", [b"", RECORD[:12], bytes(12)])
def test_an_answer_too_short_is_not_a_record(payload):
    """Short answers are refused rather than decoded into zeroes.

    Every record reaches the intensity in byte 12, so anything shorter would
    read past the end or silently produce a session of zero seconds.
    """
    assert decode_session_record(payload, "HX999X", chunked=True) is None


# Reported from a handle identifying as HX991X that ran a 120 s routine to
# the end. The handle filed it as session 29, and the live readings of that
# same session said clean at high intensity. The record stops at the
# intensity - one byte shorter than a record carrying a routine id, and
# whole for a handle that has none to report.
SHORT_RECORD = bytes.fromhex("002f8c08001d00780078000002")


def test_a_record_that_ends_at_the_intensity_is_whole():
    """The shorter kind of record is a record, not a truncated one.

    Pinned field by field against the same session as the handle reported it
    live, because the point is not that the bytes decode - a wrong reading
    decodes too - but that they decode into what the handle said while
    brushing. Measured against the longer layout this was refused outright,
    and the session was left reading a second short off the watched
    fallback, which is all that remained of it.
    """
    out = decode_session_record(SHORT_RECORD, "HX991X", chunked=True)

    assert out is not None
    assert out["session_id"] == 29
    assert out["duration"] == 120
    assert out["routine_length"] == 120
    assert out["brushing_mode"] == "clean"
    assert out["intensity"] == "high"


def test_the_mode_is_an_index_where_no_routine_id_follows():
    """A handle that usually reads a routine id has none in a short record.

    The field simply is not there, and reading the byte before it as though
    it were would name a mode from the wrong table. So the record decides,
    not the model - the model only decides where there is a choice.
    """
    out = decode_session_record(SHORT_RECORD, "HX999X", chunked=True)

    assert out is not None
    assert out["duration"] == 120
    assert out["brushing_mode_value"] == SHORT_RECORD[11]


def test_timestamp_is_the_handles_own_count():
    """The record carries no wall clock, and stamps the start.

    The handle counts from its own start, so the value is only meaningful
    against another reading of the same counter. And it marks when the
    session began: the captured session ran 14:51:03 to 14:53:13, and the
    stamp plus the duration is what lands on the end.
    """
    out = decode_session_record(RECORD, "HX999X", chunked=True)
    assert out["timestamp"] == 453226
    assert out["timestamp"] + out["duration"] == 453386


# ── The exchange ────────────────────────────────────────────────────────────

class FakeTransport:
    """A handle that answers the select-then-transfer exchange.

    It answers the way a handle does: the record on the data characteristic,
    and then, separately, the status on the control point that says the
    transfer is over. A caller that mistakes the first for the second is
    talking over the handle, which is what this stands in for.
    """

    def __init__(self, record: bytes | None = RECORD, latest: int = 335,
                 status: int = 0):
        self.record = record
        self.status = status
        self.kind = 0
        self.latest = latest
        self.writes: list[tuple[str, bytes]] = []
        self.subscribed: set[str] = set()
        self._cbs: dict[str, object] = {}
        self.is_connected = True

    async def read_char(self, uuid):
        return self.latest.to_bytes(2, "little")

    async def subscribe(self, uuid, cb):
        self.subscribed.add(uuid)
        self._cbs[uuid[-4:]] = cb

    async def unsubscribe(self, uuid):
        self.subscribed.discard(uuid)
        self._cbs.pop(uuid[-4:], None)

    def _notify(self, suffix: str, data: bytes) -> None:
        cb = self._cbs.get(suffix)
        if cb:
            cb(f"477ea600-a260-11e4-ae37-0002a5d5{suffix}", data)

    async def write_char(self, uuid, data):
        self.writes.append((uuid[-4:], bytes(data)))
        if uuid.endswith("40d5"):
            self.kind = data[0]
        # The handle answers once the transfer is started, not before.
        if uuid.endswith("4110") and data[0] == 0 and self.record is not None:
            self._notify("4100", self.record)
            self._notify("4110", bytes([self.status]))


def _protocol(transport):
    from custom_components.philips_sonicare_ble.classic_protocol import ClassicProtocol
    proto = ClassicProtocol(transport)
    proto.model = "HX999X"
    return proto


async def test_fetch_selects_then_transfers():
    """Which session, which kind, then start - in that order."""
    transport = FakeTransport()
    out = await _protocol(transport).fetch_stored_session()
    assert out["session_id"] == 335
    assert [u for u, _ in transport.writes] == ["40e0", "40d5", "4110"]
    assert transport.writes[0][1] == (335).to_bytes(2, "little")
    assert transport.writes[1][1] == b"\x00"


async def test_the_data_and_the_control_point_are_both_listened_to():
    """A record is not complete until the handle says so.

    The data characteristic carries the record and the control point carries
    the status that ends the transfer, so a fetch that subscribes to only one
    of them either misses the record or never learns that it is whole.
    """
    class Watching(FakeTransport):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.log: list[str] = []

        async def subscribe(self, uuid, cb):
            self.log.append("subscribe")
            await super().subscribe(uuid, cb)

        async def unsubscribe(self, uuid):
            self.log.append("unsubscribe")
            await super().unsubscribe(uuid)

        async def write_char(self, uuid, data):
            if uuid.endswith("40d5"):
                self.log.append(f"select kind {data[0]}")
            await super().write_char(uuid, data)

    transport = Watching()
    await _protocol(transport).fetch_stored_session()
    assert transport.log == [
        "subscribe", "subscribe", "select kind 0", "unsubscribe", "unsubscribe",
    ]


async def test_an_answer_after_the_timeout_is_logged(caplog):
    """A handle slower than the timeout shows up in the log as such.

    Seen on an HX991X: a record piece came 5.4-5.8 s after the request,
    right after the fetch had given up and taken the transfer back.
    """
    import logging

    class Slow(FakeTransport):
        async def write_char(self, uuid, data):
            self.writes.append((uuid[-4:], bytes(data)))
            # Nothing within the timeout; the piece only once it is taken back.
            if uuid.endswith("4110") and data[0] == 2:
                self._notify("4100", self.record)

    caplog.set_level(logging.DEBUG,
                     logger="custom_components.philips_sonicare_ble.classic_protocol")
    assert await _protocol(Slow()).fetch_stored_session(timeout=0.05) is None
    assert "a record piece arrived" in caplog.text
    assert "after it was given up" in caplog.text


async def test_the_time_to_answer_is_logged(caplog):
    import logging

    caplog.set_level(logging.DEBUG,
                     logger="custom_components.philips_sonicare_ble.classic_protocol")
    await _protocol(FakeTransport()).fetch_stored_session()
    assert "answered after" in caplog.text


def test_the_timeout_outlasts_a_slow_handle():
    from custom_components.philips_sonicare_ble.classic_protocol import (
        STORED_SESSION_TIMEOUT_S,
    )
    assert STORED_SESSION_TIMEOUT_S >= 6


async def test_a_transfer_that_went_quiet_is_taken_back():
    """A handle left mid-transfer answers nothing afterwards.

    Silence is not the end of a request: as far as the handle is concerned
    the read is still running, and the next one - this connection or the
    next - goes unanswered until somebody ends it.
    """
    transport = FakeTransport(record=None)
    await _protocol(transport).fetch_stored_session(timeout=0.2)
    assert transport.writes[-1] == ("4110", b"\x02")


async def test_a_sequence_that_broke_off_is_taken_back_too():
    """A transfer is left open by more than a silent handle.

    A write refused halfway through the sequence leaves the handle exactly
    as a timeout does, and the cost is the same: nothing it is asked
    afterwards gets an answer.
    """
    class Refusing(FakeTransport):
        async def write_char(self, uuid, data):
            if uuid.endswith("4110") and data[0] == 0:
                self.writes.append((uuid[-4:], bytes(data)))
                raise RuntimeError("write refused")
            await super().write_char(uuid, data)

    transport = Refusing()
    assert await _protocol(transport).fetch_stored_session(timeout=0.2) is None
    assert transport.writes[-1] == ("4110", b"\x02")


async def test_a_short_record_the_handle_admits_to_is_still_an_answer():
    """The handle sends what it has and says the record is incomplete.

    That is a status, not a failure - waiting past it would cost the record
    that did arrive.
    """
    transport = FakeTransport(status=1)
    out = await _protocol(transport).fetch_stored_session(timeout=0.2)
    assert out["session_id"] == 335


async def test_fetch_leaves_no_subscription_behind():
    """The data characteristic stays quiet outside a transfer."""
    transport = FakeTransport()
    await _protocol(transport).fetch_stored_session()
    assert not transport.subscribed


async def test_a_silent_handle_yields_nothing():
    """No answer is not an error, and must not hang the caller."""
    transport = FakeTransport(record=None)
    out = await _protocol(transport).fetch_stored_session(timeout=0.05)
    assert out is None
    assert not transport.subscribed


async def test_a_short_answer_yields_nothing():
    transport = FakeTransport(record=b"\x00\x01")
    assert await _protocol(transport).fetch_stored_session(timeout=0.5) is None


# ── The entity ──────────────────────────────────────────────────────────────

def _last_session_sensor(record):
    from types import SimpleNamespace
    from custom_components.philips_sonicare_ble.sensor import (
        SonicareLastSessionSensor,
    )
    sensor = SonicareLastSessionSensor.__new__(SonicareLastSessionSensor)
    sensor.coordinator = SimpleNamespace(data={"last_session": record})
    return sensor


def test_entity_reports_when_the_session_began():
    """The state is a time, so "when did I last brush" has an answer.

    A duration could not be a timestamp device class, and the handle's own
    counter is not wall time. The start is what the handle stamps on the
    record; the end is that plus ``duration_seconds``, which is beside it.
    """
    sensor = _last_session_sensor(
        {**decode_session_record(RECORD, "HX999X", chunked=True),
         "started_at": "2026-08-16T12:53:14+00:00"}
    )
    value = sensor.native_value
    assert isinstance(value, datetime)
    assert value == datetime(2026, 8, 16, 12, 53, 14, tzinfo=timezone.utc)
    assert sensor.extra_state_attributes["duration_seconds"] == 160
    assert sensor.extra_state_attributes["target_duration_seconds"] == 160


def test_the_record_survives_being_stored_and_read_back():
    """The store keeps JSON, not objects.

    A datetime handed to it comes back as text, and a timestamp entity that
    returns text is broken in a way no mock notices - so the time is kept as
    text throughout and parsed on the way out.
    """
    import json
    record = {**decode_session_record(RECORD, "HX999X", chunked=True),
              "started_at": datetime(2026, 8, 16, 12, 53, 14,
                                   tzinfo=timezone.utc).isoformat()}
    round_tripped = json.loads(json.dumps({"last_session": record}))["last_session"]
    assert round_tripped == record
    assert isinstance(_last_session_sensor(round_tripped).native_value, datetime)


def test_no_record_leaves_the_entity_unknown():
    assert _last_session_sensor(None).native_value is None
    assert _last_session_sensor(None).extra_state_attributes is None


def test_the_handle_clock_places_a_session_found_later():
    """A session nobody watched end still gets a real time.

    Its record is stamped with the handle's own counter, which starts at
    zero and never learns the date. Reading that counter again at a known
    moment turns the stamp into a time: the difference is the age. Without
    it the entity could only report when it looked, which for a session run
    hours ago reads as "just now" - wrong rather than vague.
    """
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    coordinator = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    coordinator.address = "AA:BB:CC:DD:EE:FF"

    # The measured case: a session stamped at 453226 that ran 160 s, with
    # the counter reading 464479 when the record was fetched. Both readings
    # come off the same counter, so the stamp's age is 464479 - 453226 -
    # and that is when the session began.
    record = {**decode_session_record(RECORD, "HX999X", chunked=True), "handle_clock": 464479}
    started_at, source = coordinator._session_started_at(record, witnessed=False)
    assert source == "handle_clock"
    age = datetime.now(timezone.utc) - datetime.fromisoformat(started_at)
    assert 11250 < age.total_seconds() < 11260
    # Adding the duration puts the end where counting the end directly used
    # to: a session that ran 160 s finished 11093 s ago.
    assert 11090 < age.total_seconds() - 160 < 11100

    # Watched or not, the stamp places it: a session end seen on the link
    # need not be this record's.
    watched, source = coordinator._session_started_at(record, witnessed=True)
    assert source == "handle_clock"
    assert abs((datetime.fromisoformat(watched)
                - datetime.fromisoformat(started_at)).total_seconds()) < 2

    # Only a record the stamp cannot place is counted back from the end -
    # and the state is still the start, one session back from now.
    unplaced = {**record, "handle_clock": None}
    started_at, source = coordinator._session_started_at(unplaced, witnessed=True)
    assert source == "session_end"
    since = (datetime.now(timezone.utc)
             - datetime.fromisoformat(started_at)).total_seconds()
    assert 160 <= since < 165


@pytest.mark.parametrize("clock", [None, 453225, 453226 + 500 * 86400])
def test_an_implausible_clock_is_not_trusted(clock):
    """A counter behind the stamp, or absurdly ahead of it, proves nothing.

    Reporting a session in the future or centuries old would be worse than
    saying nothing, and so is the time of collection - it is the moment
    somebody looked, and reads as the moment somebody brushed.
    """
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    coordinator = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    coordinator.address = "AA:BB:CC:DD:EE:FF"
    record = {**decode_session_record(RECORD, "HX999X", chunked=True)}
    if clock is not None:
        record["handle_clock"] = clock
    started, source = coordinator._session_started_at(record, witnessed=False)
    assert (started, source) == (None, None), "an unplaceable session has no time"


def test_the_entity_says_where_its_time_came_from():
    base = decode_session_record(RECORD, "HX999X", chunked=True)
    for source in ("session_end", "handle_clock"):
        sensor = _last_session_sensor(
            {**base, "started_at": "2026-08-16T12:53:14+00:00", "time_source": source}
        )
        assert sensor.extra_state_attributes["time_source"] == source
        assert sensor.extra_state_attributes["duration_seconds"] == 160


# ── When a fetch is triggered ───────────────────────────────────────────────

def _coordinator_with(record):
    from types import SimpleNamespace
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c.address = "AA:BB:CC:DD:EE:FF"
    c._use_condor = False
    c.asked = []
    c._start_session_end_task = lambda session_id=None, witnessed=True, ended_at=None: (
        c.asked.append((session_id, witnessed))
    )
    c._place_attempts = {}
    data = {"latest_session_id": 335}
    if record is not None:
        data["last_session"] = record
    return c, data


def test_a_session_we_do_not_have_is_fetched():
    c, data = _coordinator_with(None)
    c._update_stored_session({}, data, {"latest_session_id": 335})
    assert c.asked == [(335, False)]


def test_a_session_already_placed_in_time_is_left_alone():
    """Nothing to gain from asking again, on every single connect."""
    for source in ("session_end", "handle_clock"):
        c, data = _coordinator_with({"session_id": 335, "time_source": source})
        c._update_stored_session({}, data, {"latest_session_id": 335})
        assert c.asked == [], f"held a {source} record and asked anyway"


def test_a_session_whose_time_could_not_be_placed_is_fetched_again():
    """The handle was asked and could not date it, so nothing was filed.

    Which leaves the same gap as never having asked: the newest id the handle
    reports is one no record accounts for, and the reading that places it
    fails a moment at a time - the next connect is a fresh chance at it.
    """
    c, data = _coordinator_with(None)
    c._place_attempts = {335: 1}
    c._update_stored_session({}, data, {"latest_session_id": 335})
    assert c.asked == [(335, False)]


def test_a_record_written_before_records_carried_a_time_is_replaced():
    """Restored from an older version of this integration."""
    c, data = _coordinator_with({"session_id": 334})
    c._update_stored_session({}, data, {"latest_session_id": 335})
    assert c.asked == [(335, False)]


def test_nothing_happens_without_a_fresh_latest_id():
    """Only a reading that just arrived says anything new."""
    c, data = _coordinator_with(None)
    c._update_stored_session({}, data, {})
    assert c.asked == []


def test_a_reset_handle_is_not_asked_for_session_65535():
    """Right after a reset the handle reports 0xFFFF and keeps nothing."""
    c, data = _coordinator_with({"session_id": 140, "time_source": "handle_clock"})
    data.update(latest_session_id=0xFFFF, session_count=0)
    c._update_stored_session({}, data, {"latest_session_id": 0xFFFF})
    assert c.asked == []


def test_a_session_unanswered_on_this_link_is_not_asked_again():
    c, data = _coordinator_with(None)
    c._unanswered_on_link = {335}
    c._update_stored_session({}, data, {"latest_session_id": 335})
    assert c.asked == []


def test_a_count_of_zero_alone_does_not_stop_the_fetch():
    """Only 0xFFFF says the handle filed nothing: a count read as 0 can be
    stale while the newest id moves on."""
    c, data = _coordinator_with(None)
    data["session_count"] = 0
    c._update_stored_session({}, data, {"latest_session_id": 335})
    assert c.asked == [(335, False)]


def test_a_session_given_up_on_is_not_asked_for_at_connect():
    from unittest.mock import MagicMock as _Mock
    c, data = _coordinator_with(None)
    c.history = _Mock()
    c.history.given_up = {335}
    c._update_stored_session({}, data, {"latest_session_id": 335})
    assert c.asked == []


def test_an_unknown_session_count_still_fetches():
    """A Kids handle has no counter at all."""
    c, data = _coordinator_with(None)
    data["session_count"] = None
    c._update_stored_session({}, data, {"latest_session_id": 335})
    assert c.asked == [(335, False)]


# ── A session the handle has not filed yet ──────────────────────────────────

def test_a_record_the_handle_has_outrun_is_marked():
    """Some handles file a session only as they switch off.

    Between the motor stopping and that moment - a minute or more on a Kids
    handle - the record still describes the session *before* the one that
    was just brushed. Anything showing it as "the last session" would be
    showing the wrong one, so it is marked instead.
    """
    sensor = _last_session_sensor(
        {**decode_session_record(RECORD, "HX999X", chunked=True),
         "started_at": "2026-08-16T12:53:14+00:00", "superseded": True}
    )
    assert sensor.extra_state_attributes["superseded"] is True
    # The session it does describe is still worth having.
    assert sensor.extra_state_attributes["duration_seconds"] == 160


def test_a_current_record_is_not_marked():
    sensor = _last_session_sensor(
        {**decode_session_record(RECORD, "HX999X", chunked=True),
         "started_at": "2026-08-16T12:53:14+00:00"}
    )
    assert sensor.extra_state_attributes["superseded"] is False


def test_an_outrun_record_keeps_its_own_time():
    """It must not be dated to the session that has just been brushed.

    Watching a session end normally means "the record is from now". Not
    here: the record is the older one, and the moment being timed belongs
    to the session the handle has yet to write down.
    """
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    coordinator = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    coordinator.address = "AA:BB:CC:DD:EE:FF"
    record = {**decode_session_record(RECORD, "HX999X", chunked=True), "handle_clock": 464479}

    # witnessed, but superseded → dated from the handle's counter, not now.
    _, source = coordinator._session_started_at(record, witnessed=False)
    assert source == "handle_clock"
    _, live_source = coordinator._session_started_at(record, witnessed=True)
    assert live_source == "handle_clock", "the stamp wins over a seen end"


# ── The Kids handle ─────────────────────────────────────────────────────────
# It keeps the same records without a storage service to put them in: the
# characteristics sit in the brushing service, there is nothing to select a
# kind with, and the data is read rather than notified. A read record has no
# chunk byte in front of it, so its fields sit one byte earlier.

# Captured from a Sonicare for Kids (HX6340, firmware 4.2.2) after a 19 s
# run of a 60 s routine. The brushing timer was observed reaching 19, the
# routine was set to 60, and the handle reported this session as its newest.
KIDS_RECORD = bytes.fromhex("6cda92017a0113003c00020000000000")


def test_a_read_record_is_decoded_without_the_chunk_byte():
    out = decode_session_record(KIDS_RECORD, "HX6340")
    assert out["session_id"] == 378
    assert out["duration"] == 19
    assert out["routine_length"] == 60
    assert out["brushing_mode_value"] == 2
    assert out["intensity_value"] == 0


@pytest.mark.parametrize("payload", [
    KIDS_RECORD[:15], KIDS_RECORD + b"\x00", KIDS_RECORD[:12], b"",
])
def test_a_read_record_is_a_fixed_width_answer(payload):
    """Read the wrong length and it is not this record at all.

    The characteristic a record is read from is of fixed width, so the
    handle pads it out to the same size every time. Anything else came from
    somewhere else - a truncated read, or whatever the handle had in the
    buffer - and measuring it as a floor would let the longer of those
    decode into a plausible session.
    """
    assert decode_session_record(payload, "HX6340") is None


def test_the_two_shapes_do_not_decode_each_other():
    """The one byte of framing is the whole difference, and it matters.

    Reading a notified record as a read one, or the other way round, shifts
    every field by a byte - which yields numbers rather than an error, so
    nothing would look wrong until somebody compared them to reality.
    """
    # Refused outright rather than decoded into different numbers: a shifted
    # layout produces values no session can have, and that is what gives it
    # away. Believing them would be worse than having nothing.
    assert decode_session_record(KIDS_RECORD, "HX6340", chunked=True) is None
    assert decode_session_record(RECORD, "HX999X") is None


def test_a_kids_handle_is_known_to_keep_sessions():
    """Asking about the storage service would answer no for a Kids handle."""
    from custom_components.philips_sonicare_ble.const import (
        SVC_STORAGE,
        supports_stored_sessions,
        uses_direct_session_read,
    )
    assert supports_stored_sessions("HX6340", set()) is True
    assert uses_direct_session_read("HX6340") is True
    assert supports_stored_sessions("HX999X", {SVC_STORAGE.lower()}) is True
    assert uses_direct_session_read("HX999X") is False
    # A handle with neither is not asked at all.
    assert supports_stored_sessions("HX742X", set()) is False


async def test_the_short_exchange_selects_then_reads():
    """One write, one read - no kind, no control point."""
    class KidsTransport(FakeTransport):
        def __init__(self):
            super().__init__(record=KIDS_RECORD)
            self.reads: list[str] = []

        async def read_char(self, uuid):
            self.reads.append(uuid[-4:])
            if uuid.endswith("40d0"):
                return (378).to_bytes(2, "little")
            if uuid.endswith("4100"):
                return self.record
            return None

    transport = KidsTransport()
    proto = _protocol(transport)
    proto.model = "HX6340"
    proto.direct_session_read = True
    out = await proto.fetch_stored_session()
    assert out["session_id"] == 378
    assert out["duration"] == 19
    assert [u for u, _ in transport.writes] == ["40e0"], transport.writes
    assert "4100" in transport.reads
    assert not transport.subscribed, "nothing to subscribe to on this path"


def test_a_kids_handle_is_addressed_through_its_own_service():
    """The bridge names a service on every operation, so it has to be right.

    A Kids handle keeps the session characteristics in a service of its own
    and has no storage service at all. Addressing the usual one would not
    raise anything - the read would simply come back empty, and the feature
    would look unsupported rather than misconfigured.
    """
    from custom_components.philips_sonicare_ble.const import (
        CHAR_SESSION_DATA,
        KIDS_CHAR_SERVICE_OVERRIDE,
        SVC_KIDS_SESSION,
        SVC_STORAGE,
    )
    from custom_components.philips_sonicare_ble.transport import EspBridgeTransport

    transport = EspBridgeTransport.__new__(EspBridgeTransport)
    # Without the override, every handle is addressed the usual way.
    assert transport._get_service_uuid(CHAR_SESSION_DATA) == SVC_STORAGE
    transport.char_service_overrides = dict(KIDS_CHAR_SERVICE_OVERRIDE)
    assert transport._get_service_uuid(CHAR_SESSION_DATA) == SVC_KIDS_SESSION
    # Characteristics the Kids handle keeps in the usual place are untouched.
    from custom_components.philips_sonicare_ble.const import CHAR_HANDLE_STATE, SVC_SONICARE
    assert transport._get_service_uuid(CHAR_HANDLE_STATE) == SVC_SONICARE


# ── Keeping the sensor stream out of it ─────────────────────────────────────
# Fetching a stored record and tearing down the live sensor stream both
# happen when a session ends, and both need the link - but they are separate
# concerns, and tying them together broke the teardown in three ways at once.

def _coordinator_for_session_end(condor=False, subscribed=True, busy=False):
    import asyncio
    from types import SimpleNamespace
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c._use_condor = condor
    c._sensor_subscribed = subscribed
    c.torn_down = 0
    c.fetches = 0
    c._session_task = SimpleNamespace(done=lambda: not busy) if busy else None
    c.hass = SimpleNamespace(async_create_task=lambda coro: (coro.close(),
                                                            c.__dict__.__setitem__(
                                                                "torn_down",
                                                                c.torn_down + 1)))
    c._unsubscribe_sensor_data = lambda: asyncio.sleep(0)
    c._start_session_end_task = lambda **kw: (
        None if condor or busy else c.__dict__.__setitem__("fetches", c.fetches + 1)
    )
    return c


def _end_of_session(c):
    """What _apply_parsed does when brushing_state leaves "on"."""
    if c._sensor_subscribed:
        c.hass.async_create_task(c._unsubscribe_sensor_data())
    c._start_session_end_task()


def test_a_handle_that_keeps_no_records_still_releases_the_stream():
    """Condor keeps no stored sessions, but it does stream sensor data.

    Routing the teardown through the fetch would have left its stream
    subscribed for the rest of the connection - and with the flag still set,
    the next session would not re-subscribe either.
    """
    c = _coordinator_for_session_end(condor=True)
    _end_of_session(c)
    assert c.torn_down == 1
    assert c.fetches == 0, "nothing to fetch on this protocol"


def test_a_fetch_already_in_flight_does_not_swallow_the_teardown():
    """The dedupe guards the fetch, and only the fetch.

    A record request from connect time can still be waiting when somebody
    finishes brushing; that must not cost this session its teardown.
    """
    c = _coordinator_for_session_end(busy=True)
    _end_of_session(c)
    assert c.torn_down == 1


def test_nothing_is_torn_down_when_nothing_is_subscribed():
    c = _coordinator_for_session_end(subscribed=False)
    _end_of_session(c)
    assert c.torn_down == 0


def test_a_session_in_progress_is_not_interrupted_by_a_backfill():
    """Connecting mid-brush must not go looking for older records.

    The initial read reports the running session and the newest stored id in
    one go. Fetching then would take the link mid-session for a record that
    describes the session *before* this one.
    """
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c.address = "AA:BB"
    c._use_condor = False
    c.asked = []
    c._place_attempts = {}
    c._start_session_end_task = lambda session_id=None, witnessed=True, ended_at=None: (
        c.asked.append(session_id))
    parsed = {"latest_session_id": 335}

    running = {"latest_session_id": 335, "brushing_state": "on"}
    c._update_stored_session({}, running, parsed)
    assert c.asked == [], "left the running session alone"

    idle = {"latest_session_id": 335}
    c._update_stored_session({}, idle, parsed)
    assert c.asked == [335]


def test_a_record_whose_time_cannot_be_placed_is_not_chased_forever():
    """Retrying is fine; retrying on every connect for good is not."""
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c.address = "AA:BB"
    c._use_condor = False
    c.asked = []
    c._place_attempts = {}
    c._start_session_end_task = lambda session_id=None, witnessed=True, ended_at=None: (
        c.asked.append(session_id))
    parsed = {"latest_session_id": 335}

    data = {"latest_session_id": 335}
    for attempts, expected in ((0, 1), (1, 2), (2, 2), (5, 2)):
        c._place_attempts = {335: attempts}
        c._update_stored_session({}, data, parsed)
        assert len(c.asked) == expected, f"after {attempts} attempts"


async def test_a_selection_that_did_not_take_is_not_mistaken_for_an_answer():
    """Reading straight after selecting confirms nothing by itself.

    A handle asked for a session it does not have answers with whatever is
    still in its buffer, and reports no error - so a failed selection looks
    exactly like a successful one. The record names its own session, and
    that is what settles it.
    """
    class StubbornTransport(FakeTransport):
        """Always answers with session 378, whatever was asked for."""

        async def read_char(self, uuid):
            if uuid.endswith("40d0"):
                return (378).to_bytes(2, "little")
            if uuid.endswith("4100"):
                return KIDS_RECORD
            return None

    proto = _protocol(StubbornTransport())
    proto.model = "HX6340"
    proto.direct_session_read = True

    assert (await proto.fetch_stored_session())["session_id"] == 378
    assert await proto.fetch_stored_session(379) is None, (
        "the previous record must not pass as session 379")


async def test_a_late_record_of_another_session_is_not_taken_for_this_one():
    """After giving up on a slow session, its record can still arrive while
    the next one is asked for. It names its own session and is refused."""
    proto = _protocol(FakeTransport())   # answers with session 335
    assert await proto.fetch_stored_session(334) is None
    assert (await proto.fetch_stored_session(335))["session_id"] == 335


def test_a_record_in_an_unrecognised_format_is_refused():
    """A future format would decode, not fail — so it is bounded instead.

    The handle reports its record version in a descriptor, which not every
    transport here can read. What every transport can do is notice that a
    session of 40000 seconds, or one of a routine that is zero seconds long,
    is not a session at all.
    """
    good = decode_session_record(KIDS_RECORD, "HX6340")
    assert good["duration"] == 19

    def altered(offset, value):
        r = bytearray(KIDS_RECORD)
        r[offset:offset + 2] = value.to_bytes(2, "little")
        return bytes(r)

    assert decode_session_record(altered(8, 0), "HX6340") is None, "no routine"
    assert decode_session_record(altered(8, 40000), "HX6340") is None, "absurd routine"
    assert decode_session_record(altered(6, 9999), "HX6340") is None, "absurd duration"
    # A session that ran a little past its target is still a session.
    assert decode_session_record(altered(6, 70), "HX6340")["duration"] == 70


# ── The session this integration watched, written down itself ───────────────
#
# The handle keeps the better record, but not always in time: one files it
# only as it switches off, and a Sonicare for Kids not until something
# connects to it again. Until then the reading would still describe the
# session before the one somebody just brushed. So the session is written
# down from what was watched, and the handle's own record takes over when it
# arrives.

def _bare_coordinator():
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c.address = "AA:BB:CC:DD:EE:FF"
    c._use_condor = False
    c._listeners = {}
    c._session_peak = 0
    c._place_attempts = {}
    c.data = {}
    return c


def _brush(c, seconds, *, kids=False):
    """Run a session through the tracker, second by second, and end it."""
    key = "handle_state_value" if kids else "brushing_state"
    running = HANDLE_STATE_RUNNING if kids else "on"
    idle = 1 if kids else "off"
    old = {key: idle, "brushing_time": 0}
    for elapsed in range(1, seconds + 1):
        new = {key: running, "brushing_time": elapsed}
        c._track_session(old, new)
        old = new
    # The handle wipes the timer in the same instant it reports the stop.
    ended = {key: idle, "brushing_time": 0}
    c._track_session(old, ended)
    return ended


def test_the_duration_survives_the_wipe():
    """The timer reads zero by the time the session is noticed to be over."""
    c = _bare_coordinator()
    ended = _brush(c, 137)
    c._file_observed_session(ended)
    assert ended["last_session"]["duration"] == 137


def test_a_kids_session_is_watched_through_handle_state():
    """No brushing state at all on those - the handle state is the signal."""
    c = _bare_coordinator()
    ended = _brush(c, 92, kids=True)
    c._file_observed_session(ended)
    assert ended["last_session"]["duration"] == 92


def test_a_partial_update_does_not_reset_the_peak():
    """Most updates carry only what changed.

    A reading of the timer on its own says nothing about a session starting,
    and treating it as a start would throw away everything counted so far -
    leaving the duration at whatever the last delta happened to hold.
    """
    c = _bare_coordinator()
    old = {"brushing_state": "off", "brushing_time": 0}
    for elapsed in (1, 2, 3):
        new = {"brushing_state": "on", "brushing_time": elapsed}
        c._track_session(old, new)
        old = new
    # Only the timer moved: brushing_state is carried forward by the merge.
    c._track_session(old, {"brushing_state": "on", "brushing_time": 4})
    assert c._session_peak == 4

    c._track_session({"brushing_state": "on", "brushing_time": 4},
                     {"brushing_state": "off", "brushing_time": 0})
    ended = {"brushing_state": "off", "brushing_time": 0}
    c._file_observed_session(ended)
    assert ended["last_session"]["duration"] == 4


async def test_the_first_session_ever_is_not_mistaken_for_a_stale_answer():
    """No handle record has been filed yet, so there is no previous number.

    Absent on both sides must not read as "the same session", or the very
    first record the handle offers would be refused.
    """
    c = _bare_coordinator()
    ended = _brush(c, 160)
    c._file_observed_session(ended)
    assert ended["last_session"]["previous_id"] is None
    c.data = ended
    _ready_to_fetch(c, {"session_id": 1, "duration": 158,
                        "routine_length": 160, "timestamp": 453226,
                        "handle_clock": 453400})

    await c._run_session_end(None, witnessed=True)

    assert c.published[-1]["last_session"]["session_id"] == 1


def test_a_second_session_does_not_inherit_the_first_one_s_duration():
    """Two runs a second apart is a real capture, not a hypothetical."""
    c = _bare_coordinator()
    _brush(c, 160)
    ended = _brush(c, 22)
    c._file_observed_session(ended)
    assert ended["last_session"]["duration"] == 22


def test_a_touch_up_does_not_take_the_timer_left_standing():
    """Captured on a Prestige: the timer kept 160 after the session, and the
    touch-up six seconds later still read it until the handle reset it to 1
    two seconds in. Filed as 160, the touch-up passed for the session before.
    """
    c = _bare_coordinator()
    old = {"brushing_state": "off", "brushing_time": 0}
    for elapsed in range(1, 161):
        new = {"brushing_state": "on", "brushing_time": elapsed}
        c._track_session(old, new)
        old = new
    ended = {"brushing_state": "off", "brushing_time": 160}
    c._track_session(old, ended)
    c._file_observed_session(ended)
    assert ended["last_session"]["duration"] == 160
    # The touch-up: on, the timer still 160, then 1..12, then off.
    old = ended
    new = {"brushing_state": "on", "brushing_time": 160}
    c._track_session(old, new)
    old = new
    for elapsed in range(1, 13):
        new = {"brushing_state": "on", "brushing_time": elapsed}
        c._track_session(old, new)
        old = new
    touch = {"brushing_state": "off", "brushing_time": 12}
    c._track_session(old, touch)
    c._file_observed_session(touch)
    assert touch["last_session"]["duration"] == 12


def test_nothing_watched_means_nothing_written():
    """Connecting mid-session, or readings that never arrived.

    An empty record would claim a session of no length; the handle is being
    asked for its own either way.
    """
    c = _bare_coordinator()
    ended = {"brushing_state": "off", "brushing_time": 0}
    c._file_observed_session(ended)
    assert "last_session" not in ended


def test_the_observed_record_claims_no_session_number():
    """The handle reports one a moment after the end, so any number on hand
    here belongs to an earlier session - and inventing one by counting up
    would collide with what the handle later assigns."""
    c = _bare_coordinator()
    c.data = {"last_session": {"session_id": 335,
                                       "source": "retained_session"}}
    ended = _brush(c, 160)
    ended["last_session"] = c.data["last_session"]
    c._file_observed_session(ended)
    record = ended["last_session"]
    assert record["session_id"] is None
    assert record["previous_id"] == 335, "but it remembers the last filed one"
    assert record["source"] == "observed"
    assert record["time_source"] == "session_end"


def test_the_observed_record_dates_itself_from_the_end():
    c = _bare_coordinator()
    ended = _brush(c, 120)
    c._file_observed_session(ended)
    started = datetime.fromisoformat(ended["last_session"]["started_at"])
    age = (datetime.now(timezone.utc) - started).total_seconds()
    assert 119 <= age <= 125


def test_it_carries_the_settings_the_session_ran_with():
    c = _bare_coordinator()
    ended = _brush(c, 160)
    ended.update({"routine_length": 180, "brushing_mode": "white_plus",
                  "intensity": "low"})
    c._file_observed_session(ended)
    record = ended["last_session"]
    assert (record["routine_length"], record["brushing_mode"],
            record["intensity"]) == (180, "white_plus", "low")


def test_a_kids_session_end_is_noticed_through_handle_state():
    """The only signal that handle gives, against the data dict as it is.

    Every field a handle might report is seeded into that dict at setup, so
    `brushing_state` is present from the first update whether or not anything
    ever fills it. A check for the key rather than the value therefore never
    fires - which is how the Kids handle came to look like a device that only
    files its record on the next connect, when in truth it was never asked at
    the end of a session at all.
    """
    c = _bare_coordinator()
    c.asked = []
    c._start_session_end_task = lambda session_id=None, witnessed=True, ended_at=None: (
        c.asked.append((session_id, witnessed)))
    seeded = {"brushing_state": None, "brushing_state_value": None}
    old = {**seeded, "handle_state_value": HANDLE_STATE_RUNNING}
    new = {**seeded, "handle_state_value": 1}
    c._session_peak = 118

    c._update_stored_session(old, new, {"handle_state_value": 1})

    assert c.asked == [(None, True)], "the handle was asked for its record"
    assert new["last_session"]["duration"] == 118, "and the session was written down"


# ── Handing over to the handle's own record ─────────────────────────────────

class _Handle:
    """A handle that answers a fetch with whatever record it has filed."""

    def __init__(self, record):
        self.record = record
        self.asked = 0

    async def fetch_stored_session(self, session_id=None, with_pressure=False, abort=None):
        self.asked += 1
        return dict(self.record) if self.record else None


def _ready_to_fetch(c, record):
    from types import SimpleNamespace
    c.transport = SimpleNamespace(is_connected=True)
    c._link_lock = asyncio.Lock()
    c._unanswered_on_link = set()
    c._protocol = _Handle(record)
    c.published = []
    c.async_set_updated_data = c.published.append
    return c


async def test_the_handle_s_own_record_takes_over():
    """It describes the same session better - it has the number, and it is
    what the device concluded rather than what was counted from outside."""
    c = _bare_coordinator()
    ended = _brush(c, 160)
    c._file_observed_session(ended)
    c.data = ended
    _ready_to_fetch(c, {"session_id": 336, "duration": 158,
                        "routine_length": 160, "timestamp": 453226,
                        "handle_clock": 453400})

    await c._run_session_end(None, witnessed=True)

    filed = c.published[-1]["last_session"]
    assert filed["source"] == "retained_session", "the name oralb_live uses"
    assert filed["session_id"] == 336
    assert filed["duration"] == 158


async def test_a_handle_still_holding_the_previous_session_does_not_win():
    """The one case the observed record exists for.

    Asked right after the motor stops, some handles answer with the record
    they filed last time. Written over the observed one, that would replace
    the session somebody just brushed with the one before it.
    """
    c = _bare_coordinator()
    c.data = {"last_session": {"session_id": 335,
                                       "source": "retained_session"}}
    ended = _brush(c, 160)
    ended["last_session"] = c.data["last_session"]
    c._file_observed_session(ended)
    c.data = ended
    _ready_to_fetch(c, {"session_id": 335, "duration": 42,
                        "routine_length": 160, "timestamp": 453226,
                        "handle_clock": 453400})

    await c._run_session_end(None, witnessed=True)

    assert c.published == [], "nothing was filed over the observed record"
    assert c.data["last_session"]["source"] == "observed"
    assert c.data["last_session"]["duration"] == 160


async def test_without_an_observed_record_the_old_one_is_still_marked():
    """Nothing was watched - a restart mid-session, say. Then the outrun
    record is all there is, and it says so rather than being dropped."""
    c = _bare_coordinator()
    c.data = {"last_session": {"session_id": 335,
                                       "source": "retained_session"}}
    _ready_to_fetch(c, {"session_id": 335, "duration": 42,
                        "routine_length": 160, "timestamp": 453226,
                        "handle_clock": 453400})

    await c._run_session_end(None, witnessed=True)

    filed = c.published[-1]["last_session"]
    assert filed["superseded"] is True
    assert filed["session_id"] == 335
