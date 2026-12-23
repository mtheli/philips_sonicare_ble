"""Which brush head each stored session was brushed with, and whose it is."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble import (
    async_remove_entry,
    async_setup_entry,
)
from custom_components.philips_sonicare_ble.brushheads import (
    BRUSHHEADS_STORAGE_KEY,
    async_get_owners,
    normalize_serial,
)
from custom_components.philips_sonicare_ble.classic_protocol import (
    ClassicProtocol,
    StoredHead,
    decode_brushhead_record,
)
from custom_components.philips_sonicare_ble.config_flow import (
    PhilipsSonicareOptionsFlow,
)
from custom_components.philips_sonicare_ble.const import (
    CONDOR_PORT_BRUSHHEAD,
    CONF_ADDRESS,
    CONF_CONDOR_PORTS,
    CONF_DEVICE_NAME,
    CONF_SERVICES,
    CONF_SESSION_BRUSHHEADS,
    DOMAIN,
    SVC_BRUSHHEAD,
    SVC_CONDOR,
    SVC_SENSOR,
    SVC_STORAGE,
    keeps_brushhead_records,
)
from custom_components.philips_sonicare_ble.select import (
    SonicareBrushHeadPersonSelect,
)
from custom_components.philips_sonicare_ble.sensor import (
    SonicareSessionHistorySensor,
)

from .test_condor_stored_sessions import STORED, StorageLink
from .test_condor_stored_sessions import _protocol as _condor
from .test_get_sessions import _history as _held_history
from .test_session_history import StoreHandle, _coordinator, _date_record

# As sent by the handles, chunk byte first; the header beside each.
PRESTIGE_335 = "0000041a2b3c4d5e91cd3a020000000000"
HEADER_335 = "4f0110000000738a"
PRESTIGE_336_UNREAD = "000000000000000000cd3a020000000000"
HX992X = "0005042c3d4e5f6095e714140000000000"
EXPERTCLEAN_UNREAD = "0000000000000000000000000000000000"
CONDOR = "0000043f5a6b7c8d912408020000000000"

HEAD_A = "04:1A:2B:3C:4D:5E:91"
HEAD_B = "04:2C:3D:4E:5F:60:95"


# ── The record ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("record", "head"), [
    (PRESTIGE_335, (HEAD_A, 15053, "adaptive_clean")),
    (PRESTIGE_336_UNREAD, None),
    (HX992X, (HEAD_B, 5351, "sensitive")),
    (EXPERTCLEAN_UNREAD, None),
    (CONDOR, ("04:3F:5A:6B:7C:8D:91", 2084, "adaptive_clean")),
])
def test_real_records(record, head):
    assert decode_brushhead_record([bytes.fromhex(record)]) == head


@pytest.mark.parametrize("pieces", [
    [], [b""], [bytes.fromhex("0000045060")],
    [bytes.fromhex("01" + PRESTIGE_335[2:])],
    [bytes.fromhex(PRESTIGE_335), b"\x01"],
])
def test_anything_else_is_not_a_record(pieces):
    with pytest.raises(ValueError):
        decode_brushhead_record(pieces)


# ── Asking a Classic handle ─────────────────────────────────────────────────

class HeadHandle:
    """Answers the brush head kind: header, record, status."""

    def __init__(self, records, *, silent=(), wrong_header=False,
                 status_first=False, refuse_start=False):
        self.records, self.silent = records, silent
        self.wrong_header, self.status_first = wrong_header, status_first
        self.refuse_start = refuse_start
        self.sid = self.kind = 0
        self.writes, self._cbs, self.subs = [], {}, 0
        self.is_connected = True

    async def subscribe(self, uuid, cb):
        self.subs += 1
        self._cbs[uuid[-4:]] = cb

    async def unsubscribe(self, uuid):
        self._cbs.pop(uuid[-4:])

    async def write_char(self, uuid, data):
        suffix = uuid[-4:]
        self.writes.append((suffix, bytes(data)))
        if suffix == "40e0":
            self.sid = int.from_bytes(data, "little")
        elif suffix == "40d5":
            self.kind = data[0]
        elif suffix == "4110" and data[0] == 0:
            if self.refuse_start:
                raise RuntimeError("refused")
            if self.sid in self.silent:
                return
            record = self.records.get(self.sid)
            if record is None:
                self._cbs["4110"]("", b"\x01")
                return
            sid = self.sid + 1 if self.wrong_header else self.sid
            answers = [
                ("40e0", sid.to_bytes(2, "little") + bytes.fromhex("10000000738a")),
                ("4100", bytes.fromhex(record)),
            ]
            if self.status_first:
                self._cbs["4110"]("", b"\x00")
                for char, payload in answers:
                    asyncio.get_running_loop().call_later(
                        0.02, self._cbs[char], "", payload)
                return
            for char, payload in answers:
                self._cbs[char]("", payload)
            self._cbs["4110"]("", b"\x00")


async def test_several_sessions_on_one_set_of_subscriptions():
    handle = HeadHandle({335: PRESTIGE_335, 336: PRESTIGE_336_UNREAD})
    async with ClassicProtocol(handle).brushhead_records() as fetch:
        assert await fetch(335) == ("ok", (HEAD_A, 15053, "adaptive_clean"))
        assert await fetch(336) == ("ok", None)
        assert await fetch(337) == ("not_kept", None)
    assert handle.subs == 3
    assert handle._cbs == {}
    # The routine kind is selected again: the counters describe the kind.
    assert handle.writes[-1] == ("40d5", b"\x00")


async def test_a_status_ahead_of_the_record_is_waited_out():
    handle = HeadHandle({335: PRESTIGE_335}, status_first=True)
    async with ClassicProtocol(handle).brushhead_records() as fetch:
        assert await fetch(335) == ("ok", (HEAD_A, 15053, "adaptive_clean"))


async def test_a_header_of_another_session_is_not_taken():
    handle = HeadHandle({335: PRESTIGE_335}, wrong_header=True)
    async with ClassicProtocol(handle).brushhead_records() as fetch:
        assert await fetch(335) == ("undecodable", None)


async def test_no_answer_takes_the_transfer_back():
    handle = HeadHandle({}, silent=(335,))
    async with ClassicProtocol(handle).brushhead_records(timeout=0.02) as fetch:
        assert await fetch(335) == ("timeout", None)
    assert handle.writes[-2:] == [("4110", b"\x02"), ("40d5", b"\x00")]


async def test_a_refused_start_is_cleaned_up_after():
    handle = HeadHandle({335: PRESTIGE_335}, refuse_start=True)
    with pytest.raises(RuntimeError):
        async with ClassicProtocol(handle).brushhead_records() as fetch:
            await fetch(335)
    assert handle.writes[-2:] == [("4110", b"\x02"), ("40d5", b"\x00")]
    assert handle._cbs == {}


# ── Asking a Condor handle ──────────────────────────────────────────────────

async def test_condor_record_and_the_routine_type_back():
    sessions = {"101": {**STORED["101"], "4": {"version": 3, "hex": CONDOR}}}
    link = StorageLink(sessions)
    async with _condor(link).brushhead_records() as fetch:
        assert await fetch(101) == ("ok", ("04:3F:5A:6B:7C:8D:91", 2084, "adaptive_clean"))
    assert link.puts == [{"ID": 101}, {"Type": 4}, {"Control": 0}, {"Type": 0}]


async def test_condor_in_another_layout_version_is_not_decoded():
    sessions = {"101": {"4": {"version": 4, "hex": CONDOR}}}
    async with _condor(StorageLink(sessions)).brushhead_records() as fetch:
        assert await fetch(101) == ("undecodable", None)


# ── Which handles ───────────────────────────────────────────────────────────

PORTS = {"1": ["Sonicare", "SessionStorage", CONDOR_PORT_BRUSHHEAD]}


@pytest.mark.parametrize(("data", "keeps"), [
    ({CONF_SERVICES: [SVC_STORAGE, SVC_BRUSHHEAD], "model": "HX999X"}, True),
    ({CONF_SERVICES: [SVC_STORAGE], "model": "HX999X"}, False),
    ({CONF_SERVICES: [SVC_BRUSHHEAD], "model": "HX6340"}, False),
    ({CONF_SERVICES: [SVC_STORAGE, SVC_BRUSHHEAD], "model": "HX6340"}, False),
    ({CONF_SERVICES: [SVC_CONDOR], CONF_CONDOR_PORTS: PORTS}, True),
    ({CONF_SERVICES: [SVC_CONDOR]}, False),
    ({}, False),
])
def test_which_handles_are_asked(data, keeps):
    assert keeps_brushhead_records(data) is keeps


# ── The run ─────────────────────────────────────────────────────────────────

class HeadStore(StoreHandle):
    """A handle's sessions and the head of each."""

    def __init__(self, records, heads, *, fail=None):
        super().__init__(records)
        self.heads, self.fail = heads, fail or {}
        self.heads_asked: list[int] = []
        self.on_fetch = None
        self.lock = asyncio.Lock()
        self.locked: list[bool] = []

    def brushhead_records(self):
        store = self

        class _Records:
            async def __aenter__(self):
                store.locked.append(store.lock.locked())

                async def fetch(sid):
                    store.heads_asked.append(sid)
                    store.locked.append(store.lock.locked())
                    if store.on_fetch:
                        store.on_fetch(sid)
                    if sid in store.fail:
                        if isinstance(store.fail[sid], Exception):
                            raise store.fail[sid]
                        return store.fail[sid], None
                    serial = store.heads.get(sid)
                    return "ok", serial and StoredHead(serial, sid * 120, "adaptive_clean")
                return fetch

            async def __aexit__(self, *exc):
                store.locked.append(store.lock.locked())
                return False

        return _Records()


def _wanting(handle, data=None, **kw):
    c = _coordinator(handle, data or {"latest_session_id": 9, "session_count": 5}, **kw)
    handle.lock = c._link_lock
    c.entry.options = {CONF_SESSION_BRUSHHEADS: True}
    c.entry.data = {CONF_SERVICES: [SVC_SENSOR, SVC_STORAGE, SVC_BRUSHHEAD]}
    return c


def _store(**kw):
    records = {sid: _date_record(sid, 10 - sid) for sid in range(5, 10)}
    return HeadStore(records, {9: HEAD_A, 8: HEAD_B, 6: HEAD_A, 5: HEAD_A}, **kw)


async def test_off_by_default():
    handle = _store()
    c = _wanting(handle)
    c.entry.options = {}
    await c._run_backfill_and_heads()
    assert len(c.history.sessions) == 5
    assert handle.heads_asked == []
    assert all("brushhead_serial" not in s for s in c.history.sessions.values())


async def test_sessions_first_then_their_heads_newest_first():
    handle = _store()
    c = _wanting(handle)
    await c._run_backfill_and_heads()
    assert handle.asked == handle.heads_asked == [9, 8, 7, 6, 5]
    got = {sid: s["brushhead_serial"] for sid, s in c.history.sessions.items()}
    assert got == {9: HEAD_A, 8: HEAD_B, 7: None, 6: HEAD_A, 5: HEAD_A}


async def test_switched_on_later_only_the_heads_are_fetched():
    handle = _store()
    c = _wanting(handle)
    c.entry.options = {}
    await c._run_backfill_and_heads()
    before = {sid: dict(s) for sid, s in c.history.sessions.items()}
    handle.asked.clear()
    c.entry.options = {CONF_SESSION_BRUSHHEADS: True}
    await c._run_backfill_and_heads()
    assert handle.asked == []
    assert handle.heads_asked == [9, 8, 7, 6, 5]
    # Nothing else about them changes.
    for sid, session in c.history.sessions.items():
        assert {k: v for k, v in session.items() if not k.startswith("brushhead_")} == before[sid]


async def test_a_session_without_a_head_read_is_not_asked_for_again():
    handle = _store()
    c = _wanting(handle)
    await c._run_backfill_and_heads()
    handle.heads_asked.clear()
    await c._run_backfill_and_heads()
    assert handle.heads_asked == []


async def test_only_sessions_the_handle_still_keeps_are_asked_for():
    handle = _store()
    c = _wanting(handle)
    c.history.sessions[3] = {"session_id": 3, "started_at": None}
    await c._run_head_fetch()
    assert handle.heads_asked == []
    await c._run_backfill_and_heads()
    assert 3 not in handle.heads_asked


async def test_brushing_stops_it_and_the_next_connect_goes_on():
    handle = _store()
    c = _wanting(handle)
    await c._run_backfill()

    def brush(sid):
        if sid == 8:
            c.data = {**c.data, "brushing_state": "on"}

    handle.on_fetch = brush
    await c._run_head_fetch()
    assert handle.heads_asked == [9, 8]
    handle.on_fetch = None
    c.data = {**c.data, "brushing_state": "off"}
    await c._run_head_fetch()
    assert handle.heads_asked == [9, 8, 7, 6, 5]


async def test_progress_while_it_runs_and_what_is_left_after():
    handle = _store()
    c = _wanting(handle)
    seen = []
    handle.on_fetch = lambda sid: seen.append(dict(c.head_progress))
    await c._run_backfill_and_heads()
    assert seen == [{"done": n, "total": 5} for n in range(5)]
    assert c.head_progress is None
    assert c.history.heads_waiting == 0


async def test_what_is_left_is_known_while_the_brush_sleeps():
    handle = _store(fail={7: "timeout"})
    c = _wanting(handle)
    c.entry.options = {}
    await c._run_backfill_and_heads()
    c.entry.options = {CONF_SESSION_BRUSHHEADS: True}
    assert c.history.heads_waiting == 5
    await c._run_head_fetch()
    assert c.head_progress is None
    assert c.history.heads_waiting == 3
    # One the handle no longer keeps is not waited for, once that is known.
    c.data = {**c.data, "session_count": 3}
    await c._run_head_fetch()
    assert c.history.heads_waiting == 1
    assert c.history._data_to_save()["heads_from"] == 7


async def test_silence_ends_the_run_and_is_given_up_on_after_three():
    handle = _store(fail={8: "timeout"})
    c = _wanting(handle)
    await c._run_backfill()
    for _ in range(3):
        await c._run_head_fetch()
    assert handle.heads_asked == [9, 8, 8, 8]
    await c._run_head_fetch()
    assert handle.heads_asked[4:] == [7, 6, 5]
    assert "brushhead_serial" not in c.history.sessions[8]
    # Asked for again when told to.
    c.history.forget_skipped()
    assert c.history.heads_outstanding(9, 5) == [8]


async def test_a_session_that_raises_counts_and_does_not_block_the_older_ones():
    handle = _store(fail={9: RuntimeError("refused")})
    c = _wanting(handle)
    await c._run_backfill()
    for _ in range(4):
        await c._run_head_fetch()
    assert handle.heads_asked == [9, 9, 9, 8, 7, 6, 5]


async def test_setting_up_asking_and_taking_down_hold_the_link():
    handle = _store()
    c = _wanting(handle)
    await c._run_backfill_and_heads()
    assert handle.locked == [True] * 7
    assert not c._link_lock.locked()


async def test_brushing_that_starts_while_waiting_for_the_link_is_not_disturbed():
    handle = _store()
    c = _wanting(handle)
    await c._run_backfill()
    await c._link_lock.acquire()
    run = asyncio.create_task(c._run_head_fetch())
    await asyncio.sleep(0)
    c.data = {**c.data, "brushing_state": "on"}
    c._link_lock.release()
    await run
    assert handle.heads_asked == []


async def test_the_live_subscriptions_go_first():
    handle = _store()
    c = _wanting(handle)
    await c._run_backfill()
    c._live_setup_event = asyncio.Event()
    run = asyncio.create_task(c._run_head_fetch())
    await asyncio.sleep(0.01)
    assert handle.locked == []
    c._live_setup_event.set()
    await run
    assert handle.heads_asked == [9, 8, 7, 6, 5]


async def test_condor_counters_stay_live_meanwhile():
    """A Condor handle reports the same counters whatever kind is selected,
    and a session filed meanwhile must not go unnoticed."""
    from .test_condor_stored_sessions import _coordinator as condor_coordinator

    sessions = {sid: {**rec, "4": {"version": 3, "hex": CONDOR}}
                for sid, rec in STORED.items()}
    link = StorageLink(sessions)
    c = condor_coordinator(link, {"latest_session_id": 101, "session_count": 12},
                           entry_data={"model": "HX742X", CONF_SERVICES: [SVC_CONDOR],
                                       CONF_CONDOR_PORTS: {"1": [
                                           "Sonicare", "SessionStorage",
                                           "SessionStorage.b", "BrushHead"]}})
    c.entry.options = {CONF_SESSION_BRUSHHEADS: True}
    guarded = []
    noted = c.history.set_brushhead

    def note(sid, serial, watched=None):
        guarded.append(c._storage_counters_unreliable())
        noted(sid, serial, watched)

    c.history.set_brushhead = note
    await c._run_backfill_and_heads()
    assert guarded == [False] * 12
    c._reread_storage_counters.assert_not_awaited()
    assert {s["brushhead_serial"] for s in c.history.sessions.values()} == {
        "04:3F:5A:6B:7C:8D:91"}
    assert link.props["Type"] == 0


async def test_a_lost_link_does_not_count_against_the_session():
    handle = _store(fail={9: "timeout"})
    c = _wanting(handle)
    await c._run_backfill()
    handle.on_fetch = lambda sid: setattr(handle, "connected", False)
    await c._run_head_fetch()
    assert c.history.head_tries == {}


async def test_a_session_without_a_record_does_not_end_the_run():
    handle = _store(fail={8: "not_kept"})
    c = _wanting(handle)
    await c._run_backfill_and_heads()
    assert handle.heads_asked == [9, 8, 7, 6, 5]
    assert c.history.head_tries == {8: 1}


async def test_a_bridge_that_does_not_lift_its_limit_is_not_asked():
    handle = _store()
    c = _wanting(handle)
    await c._run_backfill()
    c._is_esp_bridge = True
    c.transport.set_notify_throttle = AsyncMock(return_value=False)
    await c._run_head_fetch()
    assert handle.heads_asked == []


async def test_the_counters_are_guarded_meanwhile_and_read_again_after():
    handle = _store()
    c = _wanting(handle)
    await c._run_backfill()
    c._reread_storage_counters.reset_mock()
    seen = []
    handle.on_fetch = lambda sid: seen.append(c._storage_counters_unreliable())
    await c._run_head_fetch()
    assert seen == [True] * 5
    c._reread_storage_counters.assert_awaited_once()


def test_a_later_record_keeps_the_head_and_a_failed_try_is_saved():
    from .test_session_history import _history
    h = _history()
    h.add({"session_id": 5, "duration": 120})
    h.set_brushhead(5, None)
    h.add({"session_id": 5, "duration": 121})
    assert h.sessions[5] == {**h.sessions[5], "brushhead_serial": None, "duration": 121}
    h.set_brushhead(5, StoredHead(HEAD_A, 900, "sensitive"))
    h.add({"session_id": 5, "duration": 122})
    assert [h.sessions[5][f"brushhead_{k}"] for k in ("serial", "usage", "type")] == [
        HEAD_A, 900, "sensitive"]
    h.note_head_failed(6)
    assert h._data_to_save()["head_tries"] == {"6": 1}


# ── Whose head it is ────────────────────────────────────────────────────────

def _entry(hass, address, **options):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ADDRESS: address, CONF_DEVICE_NAME: "Sonicare", "model": "HX999X",
              CONF_SERVICES: [SVC_SENSOR, SVC_STORAGE, SVC_BRUSHHEAD]},
        options=options)
    entry.add_to_hass(hass)
    return entry


async def _set_up(hass, entry):
    with patch("custom_components.philips_sonicare_ble.BleakTransport"), \
         patch("custom_components.philips_sonicare_ble.PhilipsSonicareCoordinator"
               ".async_start", AsyncMock()), \
         patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()):
        assert await async_setup_entry(hass, entry)
    return hass.data[DOMAIN][entry.entry_id]["coordinator"]


@pytest.fixture
def persons(hass):
    reg = er.async_get(hass)
    for pid, name in (("id-alex", "Alex"), ("id-sam", "Sam")):
        ent = reg.async_get_or_create(
            "person", "person", pid, suggested_object_id=name.lower())
        hass.states.async_set(ent.entity_id, "home", {"id": pid, "friendly_name": name})


@pytest.fixture
async def brush(hass, persons):
    coord = await _set_up(hass, _entry(
        hass, "AA:BB:CC:DD:EE:01", **{CONF_SESSION_BRUSHHEADS: True}))
    coord.history = _held_history()
    coord.history.head_tries = {}
    for sid, serial in ((1, HEAD_A), (3, HEAD_B), (5, None)):
        coord.history.sessions[sid]["brushhead_serial"] = serial
    with patch.object(type(coord), "keeps_history", True):
        yield coord


async def _call(hass, action, **data):
    return await hass.services.async_call(
        DOMAIN, action, data, blocking=True, return_response=True)


async def test_sessions_name_the_person_once_the_head_is_assigned(hass, brush):
    out = await _call(hass, "get_sessions")
    assert out["fetches_brushheads"] is True
    by_id = {s["session_id"]: s for s in out["sessions"]}
    assert by_id[1]["brushhead_serial"] == HEAD_A
    assert by_id[1]["person"] is None
    assert by_id[5]["brushhead_serial"] is None
    # Never asked for: neither key.
    assert "brushhead_serial" not in by_id[900] and "person" not in by_id[900]
    assert [h["serial"] for h in out["brushheads"]] == [HEAD_B, HEAD_A]

    res = await _call(hass, "assign_brushhead", serial=HEAD_A.lower(), person="person.alex")
    assert res == {"status": "ok", "serial": HEAD_A, "person": "person.alex",
                   "not_persons": []}
    out = await _call(hass, "get_sessions", start="2026-12-02T00:00:00+00:00")
    # Every head is listed, whatever range was asked for.
    assert {h["serial"]: h["person"] for h in out["brushheads"]} == {
        HEAD_A: "person.alex", HEAD_B: None}
    out = await _call(hass, "get_sessions")
    assert next(s for s in out["sessions"] if s["session_id"] == 1)["person"] == "person.alex"
    # The history holds the serial, not the person.
    assert "person" not in brush.history.sessions[1]


async def test_not_mine_then_assigned_then_forgotten(hass, brush):
    out = await _call(hass, "assign_brushhead", serial=HEAD_A, not_person="person.sam")
    assert (out["person"], out["not_persons"]) == (None, ["person.sam"])
    out = await _call(hass, "assign_brushhead", serial=HEAD_A, person="person.sam")
    assert (out["person"], out["not_persons"]) == ("person.sam", [])
    out = await _call(hass, "assign_brushhead", serial=HEAD_A, not_person="person.sam")
    assert (out["person"], out["not_persons"]) == (None, ["person.sam"])
    out = await _call(hass, "assign_brushhead", serial=HEAD_A)
    assert (out["person"], out["not_persons"]) == (None, [])


@pytest.mark.parametrize("data", [
    {"serial": "00:00:00:00:00:00:00"}, {"serial": "nonsense"},
    {"serial": HEAD_A, "person": "light.alex"},
    {"serial": HEAD_A, "person": "person.alex", "not_person": "person.sam"},
])
async def test_what_is_refused(hass, brush, data):
    with pytest.raises(vol.Invalid):
        await _call(hass, "assign_brushhead", **data)


async def test_an_unknown_person_is_refused(hass, brush):
    with pytest.raises(ServiceValidationError):
        await _call(hass, "assign_brushhead", serial=HEAD_A, person="person.nobody")


async def test_a_renamed_person_keeps_the_head_and_a_deleted_one_loses_it(hass, brush):
    await _call(hass, "assign_brushhead", serial=HEAD_A, person="person.alex")
    owners = await async_get_owners(hass)
    reg = er.async_get(hass)
    reg.async_update_entity("person.alex", new_entity_id="person.alexandra")
    assert owners.person(HEAD_A) == "person.alexandra"
    reg.async_remove("person.alexandra")
    hass.states.async_remove("person.alex")
    assert owners.person(HEAD_A) is None


async def test_one_list_for_all_brushes_kept_until_the_last_is_gone(
        hass, brush, hass_storage):
    second_entry = _entry(hass, "AA:BB:CC:DD:EE:02")
    second = await _set_up(hass, second_entry)
    assert second.head_owners is brush.head_owners
    await _call(hass, "assign_brushhead", serial=HEAD_A, person="person.alex")
    assert hass_storage[BRUSHHEADS_STORAGE_KEY]["data"]["heads"] == {
        HEAD_A: {"person": "id-alex", "not": []}}
    with patch("custom_components.philips_sonicare_ble._async_release_bond", AsyncMock()), \
         patch("custom_components.philips_sonicare_ble.async_rediscover_address"):
        await async_remove_entry(hass, second_entry)
        assert BRUSHHEADS_STORAGE_KEY in hass_storage
        with patch.object(hass.config_entries, "async_entries", return_value=[]):
            await async_remove_entry(hass, brush.entry)
    assert BRUSHHEADS_STORAGE_KEY not in hass_storage


async def test_wear_and_kind_of_a_head_from_its_sessions(
        hass, brush, hass_storage):
    brush.history.set_brushhead(1, StoredHead(HEAD_A, 5400, "sensitive"))
    brush.history.set_brushhead(3, StoredHead(HEAD_B, 30000, None))
    heads = {h["serial"]: h for h in (await _call(hass, "get_sessions"))["brushheads"]}
    assert (heads[HEAD_A]["usage"], heads[HEAD_A]["wear"], heads[HEAD_A]["type"]) == (
        5400, 25.0, "sensitive")
    assert (heads[HEAD_B]["wear"], heads[HEAD_B]["type"]) == (100.0, None)

    # Read on a handle: its own limit, and used on since.
    owners = brush.head_owners
    assert await owners.async_note({HEAD_A: 8100}, {HEAD_A: 10800})
    updated = owners.updated
    # Another handle, which last had it earlier, takes nothing away.
    assert not await owners.async_note({HEAD_A: 5000}, {HEAD_A: 0})
    assert owners.updated == updated
    await _call(hass, "assign_brushhead", serial=HEAD_A)
    head = next(h for h in (await _call(hass, "get_sessions"))["brushheads"]
                if h["serial"] == HEAD_A)
    assert (head["type"], head["usage"], head["wear"]) == ("sensitive", 8100, 75.0)
    assert hass_storage[BRUSHHEADS_STORAGE_KEY]["data"]["read"] == {
        HEAD_A: {"limit": 10800, "usage": 8100}}


async def test_a_head_without_a_known_usage_has_no_wear(hass, brush):
    heads = (await _call(hass, "get_sessions"))["brushheads"]
    assert [(h["usage"], h["wear"]) for h in heads] == [(None, None), (None, None)]


async def test_the_lifetime_is_noted_only_for_the_head_of_the_newest_session():
    handle = _store()
    c = _wanting(handle)
    note = AsyncMock(return_value=True)
    c.head_owners = MagicMock(async_note=note)
    c.data = {**c.data, "brushhead_serial": HEAD_B,
              "brushhead_lifetime_limit": 21600, "brushhead_lifetime_usage": 5000}
    # Swapped since the last session, 9, which was brushed with HEAD_A.
    await c._run_backfill_and_heads()
    note.assert_awaited_once_with({HEAD_A: 9 * 120, HEAD_B: 8 * 120}, {})
    c.data = {**c.data, "brushhead_serial": HEAD_A}
    await c._run_head_fetch()
    note.assert_awaited_with({HEAD_A: 5000, HEAD_B: 8 * 120}, {HEAD_A: 21600})
    c.entry.options = {}
    await c._run_head_fetch()
    assert note.await_count == 2


async def test_wear_on_one_brush_counts_on_the_other(hass, brush):
    brush.history.set_brushhead(1, StoredHead(HEAD_A, 5400, "adaptive_clean"))
    other = await _set_up(hass, _entry(
        hass, "AA:BB:CC:DD:EE:02", **{CONF_SESSION_BRUSHHEADS: True}))
    other.history.sessions = {7: {
        "session_id": 7, "brushhead_serial": HEAD_A, "brushhead_usage": 16200}}
    await other._note_heads()
    heads = {h["serial"]: h for h in brush.head_owners.describe(brush.history.between())}
    assert (heads[HEAD_A]["usage"], heads[HEAD_A]["wear"]) == (16200, 75.0)


def test_serials_are_written_one_way():
    assert normalize_serial(" 04-1a-2b-3c-4d-5e-91 ") == HEAD_A


# ── In Home Assistant ───────────────────────────────────────────────────────

async def test_the_select_shows_and_sets_whose_head_is_on(hass, brush):
    select = SonicareBrushHeadPersonSelect(brush, brush.entry)
    select.hass = hass
    brush.data = {**brush.data, "brushhead_serial": None}
    assert select.current_option is None
    with pytest.raises(HomeAssistantError):
        await select.async_select_option("Alex")
    brush.data = {**brush.data, "brushhead_serial": HEAD_A}
    assert select.options == ["unassigned", "Alex", "Sam"]
    assert select.current_option == "unassigned"
    await select.async_select_option("Alex")
    assert select.current_option == "Alex"
    assert select.extra_state_attributes == {
        "brushhead_serial": HEAD_A, "person": "person.alex", "not_persons": []}
    brush.data = {**brush.data, "brushhead_serial": HEAD_B}
    assert select.current_option == "unassigned"
    brush.data = {**brush.data, "brushhead_serial": HEAD_A}
    await select.async_select_option("unassigned")
    assert select.current_option == "unassigned"


async def test_two_persons_of_one_name_are_told_apart(hass, brush):
    hass.states.async_set("person.alex_2", "home", {"id": "x", "friendly_name": "Alex"})
    select = SonicareBrushHeadPersonSelect(brush, brush.entry)
    select.hass = hass
    assert select.options == [
        "unassigned", "Alex (person.alex)", "Alex (person.alex_2)", "Sam"]


async def test_the_history_sensor_says_when_to_ask_again(hass, brush):
    sensor = SonicareSessionHistorySensor(brush, brush.entry)
    attrs = sensor.extra_state_attributes
    assert (attrs["sessions_with_brushhead"], attrs["brushheads_updated"]) == (2, None)
    brush.async_update_listeners = MagicMock()
    await _call(hass, "assign_brushhead", serial=HEAD_A, person="person.alex")
    assert sensor.extra_state_attributes["brushheads_updated"]
    brush.async_update_listeners.assert_called_once()


async def test_the_select_comes_with_the_option(hass, persons):
    """The platform as Home Assistant loads it, with nothing patched in."""
    from datetime import datetime, timedelta, timezone
    import logging

    from homeassistant.helpers.entity_platform import EntityPlatform

    from custom_components.philips_sonicare_ble import select

    entry = _entry(hass, "AA:BB:CC:DD:EE:05", **{CONF_SESSION_BRUSHHEADS: True})
    old = er.async_get(hass).async_get_or_create(
        "select", DOMAIN, "AA:BB:CC:DD:EE:05_brushhead_person", config_entry=entry)
    coord = await _set_up(hass, entry)
    assert er.async_get(hass).async_get(old.entity_id) is not None
    coord.data = {**coord.data, "brushhead_serial": HEAD_A,
                  "last_seen": datetime.now(timezone.utc)}
    entry.mock_state(hass, ConfigEntryState.LOADED)
    platform = EntityPlatform(
        hass=hass, logger=logging.getLogger(__name__), domain="select",
        platform_name=DOMAIN, platform=select, scan_interval=timedelta(seconds=30),
        entity_namespace=None)
    platform.config_entry = entry
    with patch("custom_components.philips_sonicare_ble.entity.async_last_service_info",
               return_value=None):
        added = []
        await select.async_setup_entry(hass, entry, added.extend)
        await platform.async_add_entities(added)
        await hass.async_block_till_done()
        assert hass.states.get(old.entity_id).state == "unassigned"
        hass.states.async_set("person.kim", "home", {"id": "id-kim", "friendly_name": "Kim"})
        await hass.async_block_till_done()
        assert "Kim" in hass.states.get(old.entity_id).attributes["options"]
    await platform.async_reset()


async def test_the_select_goes_with_the_option(hass):
    entry = _entry(hass, "AA:BB:CC:DD:EE:03")
    ent = er.async_get(hass).async_get_or_create(
        "select", DOMAIN, "AA:BB:CC:DD:EE:03_brushhead_person", config_entry=entry)
    await _set_up(hass, entry)
    assert er.async_get(hass).async_get(ent.entity_id) is None


@pytest.mark.parametrize(("services", "offered"), [
    ([SVC_STORAGE, SVC_BRUSHHEAD], True), ([SVC_BRUSHHEAD], False)])
async def test_the_option_is_offered_where_the_handle_can(hass, services, offered):
    entry = MockConfigEntry(domain=DOMAIN, data={
        CONF_ADDRESS: "AA:BB:CC:DD:EE:04", CONF_SERVICES: services, "model": "HX999X"})
    entry.add_to_hass(hass)
    flow = PhilipsSonicareOptionsFlow()
    flow.hass, flow.handler = hass, entry.entry_id
    form = await flow.async_step_settings()
    keys = {str(k): k.default() for k in form["data_schema"].schema}
    assert (CONF_SESSION_BRUSHHEADS in keys) is offered
    if offered:
        assert keys[CONF_SESSION_BRUSHHEADS] is False
        done = await flow.async_step_settings({CONF_SESSION_BRUSHHEADS: True})
        assert done["data"][CONF_SESSION_BRUSHHEADS] is True
