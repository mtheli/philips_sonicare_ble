"""The Kids handle's past sessions: read one by one, 32 of them, with a
clock found an hour behind (the UTC offset) put right."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.philips_sonicare_ble.const import KIDS_SESSIONS_KEPT

from .test_handle_clock import ClockHandle, _coordinator as _clock_coordinator
from .test_session_history import StoreHandle, _coordinator, _date_record


def _kids(c):
    c.entry = SimpleNamespace(entry_id="e1", options={},
                              data={"model": "HX6340", "services": []})
    return c


# ── The history ─────────────────────────────────────────────────────────────

async def test_a_kids_handle_keeps_a_history_of_32_sessions():
    """No session counter: as many as it is known to hand out."""
    handle = StoreHandle({sid: _date_record(sid, (700 - sid) / 4) for sid in range(600, 701)})
    handle.direct_session_read = True
    c = _kids(_coordinator(handle, {"latest_session_id": 700}))
    assert c.keeps_history
    await c._run_backfill()
    assert handle.asked == list(range(700, 700 - KIDS_SESSIONS_KEPT, -1))
    assert len(c.history.sessions) == KIDS_SESSIONS_KEPT


async def test_a_session_the_kids_handle_no_longer_has_is_not_asked_again():
    records = {sid: _date_record(sid, (700 - sid) / 4) for sid in range(669, 701)}
    del records[690]
    handle = StoreHandle(records)
    handle.direct_session_read = True
    c = _kids(_coordinator(handle, {"latest_session_id": 700}))
    await c._run_backfill()
    assert 690 in c.history.missing
    handle.asked.clear()
    await c._run_backfill()
    assert handle.asked == []


# ── What the direct read answers ────────────────────────────────────────────

def _record(sid, duration=120):
    return ((1_797_000_000).to_bytes(4, "little") + sid.to_bytes(2, "little")
            + duration.to_bytes(2, "little") + (120).to_bytes(2, "little")
            + bytes([0, 1])).ljust(16, b"\x00")


class KidsReads:
    """Select by writing 40e0, read 4100 - answering from a script."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.writes = []

    async def write_char(self, uuid, data):
        self.writes.append(uuid[-4:])

    async def read_char(self, uuid):
        if uuid.endswith("4100"):
            return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return None


def _proto(answers):
    from custom_components.philips_sonicare_ble.classic_protocol import ClassicProtocol
    proto = ClassicProtocol(KidsReads(answers))
    proto.model = "HX6340"
    proto.direct_session_read = True
    proto.DIRECT_REREAD_S = 0
    return proto


@pytest.mark.parametrize("answer", [bytes(16), b""], ids=["zeros", "nothing"])
async def test_zeros_or_nothing_is_no_session_under_that_id(answer):
    proto = _proto([answer])
    assert await proto.fetch_stored_session(640) is None
    assert proto.last_fetch_outcome == ("not_kept" if answer else "error")


async def test_another_session_twice_is_the_handle_holding_on_to_it():
    proto = _proto([_record(641), _record(641)])
    assert await proto.fetch_stored_session(640) is None
    assert proto.last_fetch_outcome == "not_kept"
    assert proto._transport.writes == ["40e0", "40e0"]


async def test_another_session_then_the_one_asked_for_is_a_slow_selection():
    proto = _proto([_record(641), _record(640)])
    out = await proto.fetch_stored_session(640)
    assert out["session_id"] == 640
    assert proto.last_fetch_outcome == "ok"


# ── A clock set behind by the UTC offset ───────────────────────────────────

CET = timezone(timedelta(hours=1))


@pytest.fixture
def cet(monkeypatch):
    from homeassistant.util import dt as dt_util
    monkeypatch.setattr(dt_util, "now", lambda *a: datetime.now(CET))


async def test_a_clock_an_hour_behind_in_cet_dates_the_sessions_filed_on_it(cet):
    """UTC wall time taken for local time: sessions filed since the clock
    was last seen right carry stamps an hour behind."""
    now = int(time.time())
    handle = ClockHandle(now - 3600, latest=652, state=1)
    c = _kids(_clock_coordinator(handle, {"clock_ok_id": 640}))
    await c._set_handle_clock()
    assert c.data["date_skews"] == [{"offset": 3600, "from_id": 640, "to_id": 652}]
    assert len(handle.writes) == 1, "and the clock is set right"
    assert c.data["clock_ok_id"] == 652

    brushed = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=5)
    stamp = int(brushed.timestamp()) - 3600
    on_it = {"session_id": 650, "timestamp": stamp, "duration": 120}
    assert c._session_started_at(on_it, witnessed=False) == (brushed.isoformat(), "handle_date")
    before = {"session_id": 640, "timestamp": int(brushed.timestamp()), "duration": 120}
    assert c._session_started_at(before, witnessed=False)[0] == brushed.isoformat()


@pytest.mark.parametrize("model,behind", [("HX6340", 1800), ("HX999X", 3600)],
                         ids=["another offset", "not a Kids"])
async def test_only_the_utc_offset_on_a_kids_is_taken_for_it(cet, model, behind):
    handle = ClockHandle(int(time.time()) - behind, latest=652, state=1)
    c = _clock_coordinator(handle, {})
    c.entry = SimpleNamespace(entry_id="e1", options={}, data={"model": model})
    await c._set_handle_clock()
    assert "date_skews" not in c.data
