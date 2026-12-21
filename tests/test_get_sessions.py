"""All sessions the history holds, for a chart over more than a few days."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble import async_setup_entry
from custom_components.philips_sonicare_ble.const import (
    CONF_ADDRESS,
    CONF_DEVICE_NAME,
    CONF_SERVICES,
    DOMAIN,
    SVC_SENSOR,
    SVC_STORAGE,
)
from custom_components.philips_sonicare_ble.session_history import SessionHistory


def _session(sid, started_at):
    return {"session_id": sid, "started_at": started_at, "time_source": "handle_date",
            "duration": 120, "routine_length": 120, "brushing_mode": "clean",
            "intensity": "low", "timestamp": 1_796_000_000 + sid}


def _history():
    h = SessionHistory.__new__(SessionHistory)
    h._store = MagicMock()
    h.sessions = {
        3: _session(3, "2026-12-03T07:00:00+00:00"),
        1: _session(1, "2026-12-01T07:00:00+00:00"),
        2: _session(2, None),
        5: _session(5, "2026-12-05T19:30:00+00:00"),
    }
    h.missing, h.known_up_to, h._reset_suspected = set(), None, False
    h.unanswered, h.given_up = {}, set()
    # Kept from before the handle started its numbers over.
    h.archived = [_session(900, "2026-11-20T07:00:00+00:00")]
    return h


def test_all_sessions_with_a_start_oldest_first():
    out = _history().between()
    assert [s["session_id"] for s in out] == [900, 1, 3, 5]
    assert "timestamp" not in out[0]


def test_a_range_includes_its_start_and_excludes_its_end():
    h = _history()
    out = h.between(datetime(2026, 12, 3, 7, tzinfo=timezone.utc),
                    datetime(2026, 12, 5, 19, 30, tzinfo=timezone.utc))
    assert [s["session_id"] for s in out] == [3]


def test_a_range_open_at_one_end():
    h = _history()
    since = h.between(start=datetime(2026, 12, 2, tzinfo=timezone.utc))
    assert [s["session_id"] for s in since] == [3, 5]
    until = h.between(end=datetime(2026, 12, 2, tzinfo=timezone.utc))
    assert [s["session_id"] for s in until] == [900, 1]


def _entry(hass, address):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ADDRESS: address, CONF_DEVICE_NAME: "Sonicare",
              CONF_SERVICES: [SVC_SENSOR, SVC_STORAGE], "model": "HX999X"},
    )
    entry.add_to_hass(hass)
    return entry


async def _set_up(hass, entry):
    with patch("custom_components.philips_sonicare_ble.BleakTransport"), \
         patch("custom_components.philips_sonicare_ble.PhilipsSonicareCoordinator"
               ".async_start", AsyncMock()), \
         patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()):
        assert await async_setup_entry(hass, entry)
    return hass.data[DOMAIN][entry.entry_id]["coordinator"]


async def _call(hass, **data):
    return await hass.services.async_call(
        DOMAIN, "get_sessions", data, blocking=True, return_response=True
    )


async def test_the_service_returns_the_sessions_of_the_entry_asked_for(hass):
    first = await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:01"))
    second = await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:02"))
    first.history = SessionHistory(hass, first.entry.entry_id)
    second.history = _history()
    with patch.object(type(second), "keeps_history", True):
        out = await _call(hass, entry_id=second.entry.entry_id,
                          start="2026-12-02T00:00:00+00:00")
    assert out["status"] == "ok"
    assert out["address"] == "AA:BB:CC:DD:EE:02"
    assert [s["session_id"] for s in out["sessions"]] == [3, 5]


async def test_an_unknown_entry_is_not_answered_with_another_brush(hass):
    await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:01"))
    out = await _call(hass, entry_id="nope")
    assert out == {"status": "no_device", "sessions": []}


async def test_an_entity_of_the_brush_picks_its_entry(hass):
    await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:01"))
    second = await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:02"))
    second.history = _history()
    ent = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "AA:BB:CC:DD:EE:02_session_history",
        config_entry=second.entry)
    with patch.object(type(second), "keeps_history", True):
        out = await _call(hass, entity_id=ent.entity_id)
    assert out["entry_id"] == second.entry.entry_id
    assert [s["session_id"] for s in out["sessions"]] == [900, 1, 3, 5]


async def test_an_entity_of_another_integration_is_no_brush(hass):
    await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:01"))
    other = er.async_get(hass).async_get_or_create("sensor", "demo", "x1")
    assert await _call(hass, entity_id=other.entity_id) == {
        "status": "no_device", "sessions": []}
    assert await _call(hass, entity_id="sensor.not_there") == {
        "status": "no_device", "sessions": []}


async def test_entity_and_entry_together_are_refused(hass):
    first = await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:01"))
    with pytest.raises(vol.Invalid):
        await _call(hass, entity_id="sensor.x", entry_id=first.entry.entry_id)


async def test_more_than_one_brush_and_none_named_is_no_answer(hass):
    await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:01"))
    await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:02"))
    assert await _call(hass) == {"status": "ambiguous", "sessions": []}


async def test_one_brush_needs_no_name(hass):
    coord = await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:01"))
    coord.history = _history()
    with patch.object(type(coord), "keeps_history", True):
        out = await _call(hass)
    assert out["status"] == "ok"
    assert [s["session_id"] for s in out["sessions"]] == [900, 1, 3, 5]


async def test_a_brush_without_a_history_says_so(hass):
    coord = await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:01"))
    with patch.object(type(coord), "keeps_history", False):
        out = await _call(hass, entry_id=coord.entry.entry_id)
    assert out["status"] == "no_history"
    assert out["sessions"] == []


# ── Asking again for skipped sessions ────────────────────────────────────


def test_skipped_sessions_are_taken_back():
    h = _history()
    h.missing = {7, 9}
    h.unanswered = {8: 2}
    assert h.forget_skipped() == [9, 8, 7]
    assert h.missing == set()
    assert h.unanswered == {}
    assert h.outstanding(9, 9) == [9, 8, 7, 6, 4]


async def _retry(hass, **data):
    return await hass.services.async_call(
        DOMAIN, "retry_sessions", data, blocking=True, return_response=True
    )


async def test_the_retry_action_fetches_now_on_a_live_link(hass):
    coord = await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:01"))
    coord.history = _history()
    coord.history.missing = {9}
    coord._unanswered_on_link = {9}
    coord.transport = MagicMock(is_connected=True)
    coord._start_backfill = MagicMock()
    with patch.object(type(coord), "keeps_history", True):
        out = await _retry(hass)
    assert out["status"] == "ok"
    assert out["sessions"] == [9]
    assert out["fetching_now"] is True
    coord._start_backfill.assert_called_once()
    assert coord.history.missing == set()
    assert coord._unanswered_on_link == set()


async def test_the_retry_action_waits_for_the_next_connect(hass):
    coord = await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:01"))
    coord.history = _history()
    coord.history.missing = {9}
    coord.transport = MagicMock(is_connected=False)
    coord._start_backfill = MagicMock()
    with patch.object(type(coord), "keeps_history", True):
        out = await _retry(hass)
    assert out["fetching_now"] is False
    coord._start_backfill.assert_not_called()
    assert coord.history.missing == set()


async def test_the_retry_action_names_the_brush_like_get_sessions(hass):
    await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:01"))
    await _set_up(hass, _entry(hass, "AA:BB:CC:DD:EE:02"))
    assert await _retry(hass) == {"status": "ambiguous", "sessions": []}
