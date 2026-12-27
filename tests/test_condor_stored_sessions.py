"""Stored sessions on a Condor handle, fetched from the SessionStorage port.

``fixtures/condor_hx742x_stored_sessions.json`` holds the records a real
HX742X (firmware 1.8.20.0) sent for sessions 90 to 101 - the routine record
and the pressure summary of each, as they came on ``SessionStorage.b``. The
fake link below answers the way that handle did: a put of ``ID`` or ``Type``
is answered with the port's properties, a put of ``Control`` 0 sends the
selected record on the data port and then reports ``Control`` 128 on the
JSON port. No change is echoed for the puts themselves.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from custom_components.philips_sonicare_ble.condor_protocol import (
    STATUS_OK,
    CondorProtocol,
)

FIXTURE = Path(__file__).parent / "fixtures" / "condor_hx742x_stored_sessions.json"
STORED = json.loads(FIXTURE.read_text())["sessions"]


class StorageLink:
    """The SessionStorage port of a handle, as far as a fetch sees it."""

    def __init__(self, sessions=STORED, *, end=True, echo=False, versions=None,
                 answer_for=None):
        self.sessions = sessions
        self.end = end
        self.echo = echo
        self.versions = versions or {}
        # Which stored session the handle actually sends when asked for one.
        self.answer_for = answer_for or {}
        self.props = {"LatestID": 101, "Count": 102, "Type": 0,
                      "MinSessions": 384, "Version": 2, "ID": 89, "Control": 131}
        self.puts: list[dict] = []
        self.subscribed: list[tuple[str, str]] = []
        self.handler = None

    is_open = True
    link_up = True

    def set_change_handler(self, handler) -> None:
        self.handler = handler

    def invalidate(self) -> None:
        pass

    async def subscribe(self, product, port):
        self.subscribed.append((product, port))
        return STATUS_OK, {}

    async def get_props(self, product, port, timeout=None):
        if port == "Sonicare":
            return STATUS_OK, {"HandleTime": 1_796_765_777}
        return STATUS_OK, dict(self.props)

    def _record(self):
        sid = str(self.answer_for.get(self.props["ID"], self.props["ID"]))
        return self.sessions.get(sid, {}).get(str(self.props["Type"]))

    async def put_props(self, product, port, props):
        self.puts.append(dict(props))
        self.props.update(props)
        record = self._record()
        if record is not None:
            self.props["Version"] = self.versions.get(
                self.props["Type"], record["version"])
        if self.echo:
            self._change(port, dict(props))
        if props.get("Control") == 0 and record is not None:
            loop = asyncio.get_running_loop()
            loop.call_soon(self._change, "SessionStorage.b",
                           bytes.fromhex(record["hex"]))
            if self.end:
                loop.call_soon(self._change, "SessionStorage",
                               {"Version": self.props["Version"],
                                "Control": 128})
        return STATUS_OK, dict(self.props)

    def _change(self, port, props):
        if self.handler is not None:
            self.handler("1", port, props)


def _protocol(link, *, pressure=True, live=None):
    proto = CondorProtocol(object(), link=link)
    proto.model = "HX742X"
    proto.pressure_records = pressure
    proto._subscribed_ports = [("1", "SessionStorage")]
    if live is not None:
        proto._set_live_callback(live)
    return proto


# ── The real records ────────────────────────────────────────────────────────

DURATIONS = [120, 39, 120, 120, 120, 120, 126, 92, 40, 74, 160, 160]
TOO_HIGH = [5.0, 2.8, 0.0, 0.0, 0.0, 0.0, 32.0, 19.4, 14.3, 33.7, 3.5, 20.7]


async def test_every_real_record_is_read_with_its_pressure():
    link = StorageLink()
    proto = _protocol(link)
    got = [await proto.fetch_stored_session(sid) for sid in range(90, 102)]
    assert [r["session_id"] for r in got] == list(range(90, 102))
    assert [r["duration"] for r in got] == DURATIONS
    assert [r["pressure"]["too_high_seconds"] for r in got] == TOO_HIGH
    # Stamped with the date: the handle's clock had been set.
    assert got[-1]["timestamp"] == 0x6B18770E
    assert all("handle_clock" not in r for r in got)
    assert proto.last_fetch_outcome == "ok"


async def test_requests_follow_the_measured_order():
    link = StorageLink()
    proto = _protocol(link)
    await proto.fetch_stored_session(96)
    assert link.puts == [{"ID": 96}, {"Type": 0}, {"Control": 0},
                         {"Type": 5}, {"Control": 0}, {"Type": 0}]


async def test_the_data_port_is_subscribed_once_and_let_go_with_the_rest():
    link = StorageLink()
    proto = _protocol(link)
    await proto.fetch_stored_session(100)
    await proto.fetch_stored_session(101)
    assert link.subscribed == [("1", "SessionStorage.b")]
    assert ("1", "SessionStorage.b") in proto._subscribed_ports


async def test_without_a_pressure_sensor_only_the_routine_record_is_asked():
    link = StorageLink()
    proto = _protocol(link, pressure=False)
    record = await proto.fetch_stored_session(97)
    assert record["duration"] == 92 and "pressure" not in record
    assert link.puts == [{"ID": 97}, {"Type": 0}, {"Control": 0}]


async def test_brushing_again_skips_the_pressure_summary():
    link = StorageLink()
    proto = _protocol(link)
    record = await proto.fetch_stored_session(97, abort=lambda: True)
    assert record["session_id"] == 97 and "pressure" not in record
    assert {"Type": 5} not in link.puts


async def test_the_newest_session_when_none_is_named():
    proto = _protocol(StorageLink())
    assert (await proto.fetch_stored_session(None))["session_id"] == 101


async def test_an_echo_of_each_put_changes_nothing():
    proto = _protocol(StorageLink(echo=True))
    assert (await proto.fetch_stored_session(99))["duration"] == 74


# ── What is not taken ───────────────────────────────────────────────────────

async def test_a_record_that_never_completes_is_a_timeout_not_a_missing_session():
    proto = _protocol(StorageLink(end=False))
    assert await proto.fetch_stored_session(95, timeout=0.05) is None
    assert proto.last_fetch_outcome == "timeout"


async def test_an_id_the_handle_does_not_answer_for_is_never_marked_missing():
    proto = _protocol(StorageLink())
    assert await proto.fetch_stored_session(12, timeout=0.05) is None
    assert proto.last_fetch_outcome != "not_kept"


async def test_a_layout_version_not_measured_is_not_decoded():
    proto = _protocol(StorageLink(versions={0: 3}))
    assert await proto.fetch_stored_session(95) is None
    assert proto.last_fetch_outcome == "undecodable"


async def test_another_sessions_record_is_not_this_one():
    proto = _protocol(StorageLink(answer_for={95: 94}))
    assert await proto.fetch_stored_session(95) is None
    assert proto.last_fetch_outcome == "other_session"


async def test_a_pressure_summary_of_another_kind_leaves_the_record_standing():
    proto = _protocol(StorageLink(versions={5: 2}))
    record = await proto.fetch_stored_session(96)
    assert record["duration"] == 126 and "pressure" not in record
    assert proto.last_fetch_outcome == "ok"


async def test_nothing_is_asked_without_the_storage_port_subscribed():
    link = StorageLink()
    proto = _protocol(link)
    proto._subscribed_ports = []
    assert await proto.fetch_stored_session(95) is None
    assert link.puts == []


async def test_a_handle_without_the_data_port_is_not_asked():
    link = StorageLink()
    proto = _protocol(link)
    proto.enumerated_ports = {"1": ["Sonicare", "SessionStorage"]}
    assert await proto.fetch_stored_session(95) is None
    assert link.puts == [] and link.subscribed == []


# ── Beside the live updates ─────────────────────────────────────────────────

async def test_record_bytes_never_reach_the_live_updates():
    seen: list[dict] = []
    link = StorageLink()
    proto = _protocol(link, live=seen.append)
    await proto.fetch_stored_session(100)
    assert seen == []
    link.handler("1", "Battery", {"BatteryPercent": 40})
    assert len(seen) == 1 and 40 in seen[0].values()


async def test_works_with_no_live_updates_running_and_leaves_none_behind():
    link = StorageLink()
    proto = _protocol(link)
    assert (await proto.fetch_stored_session(100))["duration"] == 160
    assert link.handler is None


@pytest.mark.parametrize("sid", [91, 98])
async def test_short_sessions_keep_their_own_length(sid):
    record = await _protocol(StorageLink()).fetch_stored_session(sid)
    assert record["duration"] < record["routine_length"]


# ── In the coordinator ──────────────────────────────────────────────────────

from datetime import datetime, timezone  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest.mock import AsyncMock, MagicMock  # noqa: E402

from custom_components.philips_sonicare_ble.const import (  # noqa: E402
    CONF_CONDOR_PORTS,
    CONF_TRANSPORT_TYPE,
    TRANSPORT_MQTT_GATEWAY,
)

from .test_session_history import _history  # noqa: E402

PORTS = {"1": ["Sonicare", "SessionStorage", "SessionStorage.b", "SensorData"]}


class _Transport:
    is_connected = True

    async def set_notify_throttle(self, value):
        return True


def _coordinator(link, data, *, entry_data=None):
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c.address = "AA:BB:CC:DD:EE:FF"
    c.data = dict(data)
    c.history = _history()
    c._protocol = _protocol(link)
    c._protocol.record_timeout = 0.05
    c.transport = _Transport()
    c._session_task = None
    c._backfill_task = None
    c._link_lock = asyncio.Lock()
    c._unanswered_on_link = set()
    c._storage_fetch_active = False
    c.entry = SimpleNamespace(
        entry_id="e1", options={},
        data=entry_data if entry_data is not None else {
            "model": "HX742X", CONF_CONDOR_PORTS: PORTS},
        async_create_background_task=lambda hass, coro, name: asyncio.ensure_future(coro),
    )
    c.hass = SimpleNamespace(bus=SimpleNamespace(async_fire=MagicMock()),
                             async_create_task=asyncio.ensure_future)
    c.async_update_listeners = MagicMock()
    c._reread_storage_counters = AsyncMock()
    c._is_esp_bridge = False
    c._use_condor = True
    c._sensor_subscribed = False
    c.CONDOR_SETTLE_S = 0
    # What the handle reports goes into the data as it is; the mapping
    # around it is not what these tests are about.
    c._apply_parsed = lambda delta: {**c.data, **delta}
    c.published = []

    def publish(new):
        c.data = new
        c.published.append(new)

    c.async_set_updated_data = publish
    return c


def test_a_condor_handle_serving_session_storage_keeps_a_history():
    assert _coordinator(StorageLink(), {}).keeps_history


@pytest.mark.parametrize("entry_data", [
    {"model": "HX742X"},
    {"model": "HX742X", CONF_CONDOR_PORTS: {"1": ["Sonicare"]}},
    {"model": "HX742X", CONF_CONDOR_PORTS: PORTS,
     CONF_TRANSPORT_TYPE: TRANSPORT_MQTT_GATEWAY},
])
def test_no_history_unknown_ports_without_storage_or_through_a_gateway(entry_data):
    assert not _coordinator(StorageLink(), {}, entry_data=entry_data).keeps_history


async def test_the_backfill_fetches_what_the_handle_keeps_and_stops_where_it_stops():
    link = StorageLink()
    c = _coordinator(link, {"latest_session_id": 101, "session_count": 102})
    await c._run_backfill()
    assert sorted(c.history.sessions) == list(range(90, 102))
    # 89 was not answered: asked once, not marked as missing.
    assert link.puts.count({"ID": 89}) == 1
    assert 89 not in c.history.missing
    s101 = c.history.sessions[101]
    assert s101["time_source"] == "handle_date"
    assert s101["started_at"] == datetime.fromtimestamp(
        0x6B18770E, timezone.utc).isoformat()
    assert s101["pressure_seconds"] == 20.7


async def test_the_newest_session_becomes_the_last_session():
    c = _coordinator(StorageLink(), {"latest_session_id": 101, "session_count": 102})
    await c._run_backfill()
    last = c.data["last_session"]
    assert last["session_id"] == 101 and last["duration"] == 160
    assert last["pressure"] == {"too_high_seconds": 20.7}
    assert last["source"] == "retained_session"


async def test_a_session_filed_later_is_fetched_and_becomes_the_last():
    sessions = {k: v for k, v in STORED.items() if k != "101"}
    link = StorageLink(sessions)
    c = _coordinator(link, {"latest_session_id": 100, "session_count": 101})
    await c._run_backfill()
    assert c.data["last_session"]["session_id"] == 100
    link.sessions = STORED
    c._on_condor_delta({"latest_session_id": 101, "session_count": 102})
    await c._backfill_task
    assert c.data["last_session"]["session_id"] == 101


# ── The clock ───────────────────────────────────────────────────────────────

class ClockLink(StorageLink):
    def __init__(self):
        super().__init__()
        self.clock_puts: list[dict] = []

    async def put_props(self, product, port, props):
        if port == "Sonicare":
            self.clock_puts.append(dict(props))
            return STATUS_OK, {}
        return await super().put_props(product, port, props)


async def test_a_condor_clock_that_is_off_is_set_to_the_date():
    link = ClockLink()
    c = _coordinator(link, {"handle_time": 1_796_765_792, "latest_session_id": 101})
    await c._set_handle_clock()
    [put] = link.clock_puts
    assert abs(put["HandleTime"] - int(datetime.now(timezone.utc).timestamp())) <= 2
    assert c.data["handle_time"] == put["HandleTime"]


async def test_a_condor_delta_while_the_clock_is_set_is_kept():
    """A delta that lands while the clock is put is not undone by it."""
    class Notifying(ClockLink):
        async def put_props(self, product, port, props):
            result = await super().put_props(product, port, props)
            if port == "Sonicare":
                c.data = {**c.data, "brushing_time": 0}
            return result

    link = Notifying()
    c = _coordinator(link, {"handle_time": 1_796_765_792, "latest_session_id": 101,
                            "brushing_time": 120})
    await c._set_handle_clock()
    [put] = link.clock_puts
    assert c.data["brushing_time"] == 0
    assert c.data["handle_time"] == put["HandleTime"]


async def test_a_condor_clock_on_time_is_left_alone():
    link = ClockLink()
    now = int(datetime.now(timezone.utc).timestamp())
    c = _coordinator(link, {"handle_time": now, "latest_session_id": 101})
    await c._set_handle_clock()
    assert link.clock_puts == []


async def test_a_condor_clock_is_not_set_while_brushing_but_once_it_stops():
    link = ClockLink()
    c = _coordinator(link, {"handle_time": 1_796_765_792, "latest_session_id": 101,
                            "brushing_state": "on"})
    await c._set_handle_clock()
    assert link.clock_puts == [] and c._clock_deferred
    c.data = {**c.data, "session_count": 102}
    c._on_condor_delta({"brushing_state": "off"})
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(link.clock_puts) == 1
    # The motor stopping also fetches what was filed meanwhile.
    for _ in range(5):
        await asyncio.sleep(0)
    await c._backfill_task


async def test_a_session_filed_while_still_brushing_is_fetched_once_the_motor_stops():
    sessions = {k: v for k, v in STORED.items() if k != "101"}
    link = StorageLink(sessions)
    c = _coordinator(link, {"latest_session_id": 100, "session_count": 101})
    await c._run_backfill()
    link.sessions = STORED
    # The handle files the session before it reports the motor stopped.
    c._on_condor_delta({"brushing_state": "on"})
    c._on_condor_delta({"latest_session_id": 101, "session_count": 102})
    await c._backfill_task
    assert c.data["last_session"]["session_id"] == 100
    c._on_condor_delta({"brushing_state": "off"})
    for _ in range(5):
        await asyncio.sleep(0)
    await c._backfill_task
    assert c.data["last_session"]["session_id"] == 101


async def test_a_completion_without_a_version_keeps_the_one_the_selection_named():
    """Seen on the handle: the end frame is sometimes ``{"Control":128}`` alone."""
    link = StorageLink()
    real_change = link._change

    def bare_end(port, props):
        if port == "SessionStorage" and isinstance(props, dict):
            props = {"Control": 128}
        real_change(port, props)

    link._change = bare_end
    record = await _protocol(link).fetch_stored_session(96)
    assert record["duration"] == 126
    assert record["pressure"] == {"too_high_seconds": 32.0}


async def test_a_session_filed_while_connected_is_announced_as_just_brushed():
    sessions = {k: v for k, v in STORED.items() if k != "101"}
    link = StorageLink(sessions)
    c = _coordinator(link, {"latest_session_id": 100, "session_count": 101})
    c.history.known_up_to = 95
    c._connected_latest_id = 100
    await c._run_backfill()
    link.sessions = STORED
    c._on_condor_delta({"latest_session_id": 101, "session_count": 102})
    await c._backfill_task
    events = {e.args[1]["session_id"]: e.args[1]["backfill"]
              for e in c.hass.bus.async_fire.call_args_list}
    assert events == {100: True, 99: True, 98: True, 97: True, 96: True, 101: False}


async def test_an_unanswered_pressure_request_keeps_the_record():
    """Measured just after a session ended on the handle."""
    from custom_components.philips_sonicare_ble.exceptions import TransportError

    class Busy(StorageLink):
        async def put_props(self, product, port, props):
            if props == {"Type": 5}:
                raise TransportError("Condor response timeout for message type 3")
            return await super().put_props(product, port, props)

    record = await _protocol(Busy()).fetch_stored_session(102 - 1)
    assert record["session_id"] == 101 and "pressure" not in record


async def test_a_session_watched_to_its_end_stands_until_the_handle_files_it():
    """The handle files its record only as it switches off."""
    sessions = {k: v for k, v in STORED.items() if k != "101"}
    link = StorageLink(sessions)
    c = _coordinator(link, {"latest_session_id": 100, "session_count": 101})
    c._session_peak = 0
    c._stale_elapsed = None
    await c._run_backfill()
    c.data = {**c.data, "brushing_state": "on", "brushing_time": 0}
    c._session_peak = 30
    new = dict(c.data, brushing_state="off")
    c._file_observed_session(new)
    c.data = new
    observed = c.data["last_session"]
    assert observed["source"] == "observed" and observed["duration"] == 30
    assert observed["previous_id"] == 100
    # Fetching after the motor stops finds only what was there before.
    await c._run_backfill()
    assert c.data["last_session"] is observed
    # Then the handle files it.
    link.sessions = STORED
    c._on_condor_delta({"latest_session_id": 101, "session_count": 102})
    await c._backfill_task
    assert c.data["last_session"]["session_id"] == 101
    assert c.data["last_session"]["source"] == "retained_session"


async def test_the_session_just_filed_is_fetched_without_showing_a_sync():
    sessions = {k: v for k, v in STORED.items() if k != "101"}
    link = StorageLink(sessions)
    c = _coordinator(link, {"latest_session_id": 100, "session_count": 11})
    c._connected_latest_id = 100
    shown = []
    c.async_update_listeners = lambda: shown.append(c.sync_progress)
    await c._run_backfill()
    assert any(shown)  # catching up on what came before the link: shown
    shown.clear()
    link.sessions = STORED
    quiet = []
    c.async_update_listeners = lambda: (shown.append(c.sync_progress),
                                        quiet.append(c.fetching_quietly))
    c._on_condor_delta({"latest_session_id": 101, "session_count": 12})
    await c._backfill_task
    assert c.data["last_session"]["session_id"] == 101
    assert not any(shown)
    # Something is going on all the same, and over when it is done.
    assert quiet[0] is True and quiet[-1] is False


async def test_the_mode_is_the_routine_the_record_names_not_its_slot():
    proto = _protocol(StorageLink())
    modes = {sid: (await proto.fetch_stored_session(sid))["brushing_mode"]
             for sid in (90, 96, 100)}
    # RoutineIDs [0, 5, 1, 2, 0]: slot 0 Clean, slot 3 Gum Health (200 s),
    # slot 2 White+ (160 s).
    assert modes == {90: "clean", 96: "gum_health", 100: "white_plus"}


async def test_a_kids_record_is_named_with_the_kids_modes():
    proto = _protocol(StorageLink(versions={0: 0}))
    proto.model = "HX6600"
    modes = {sid: (await proto.fetch_stored_session(sid))["brushing_mode"]
             for sid in (90, 100)}
    # Routine ids 0 and 1 in the records.
    assert modes == {90: "gentle", 100: "extra_gentle"}
