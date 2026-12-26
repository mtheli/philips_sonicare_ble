"""What a session changes is read again, as the last thing after it.

A Classic handle never reports its battery level, the wear of the brush head
or its motor runtime. Read on connect alone, they were the ones from before
the session and stood until the next connect.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.philips_sonicare_ble.classic_protocol import ClassicProtocol
from custom_components.philips_sonicare_ble.const import (
    CHAR_AVAILABLE_ROUTINE_IDS,
    CHAR_BATTERY_LEVEL,
    CHAR_BRUSHHEAD_LIFETIME_LIMIT,
    CHAR_BRUSHHEAD_LIFETIME_USAGE,
    CHAR_MOTOR_RUNTIME,
    SVC_BATTERY,
    SVC_BRUSHHEAD,
    SVC_SONICARE,
)

from .test_brushhead_connect_probe import SERIAL_VALID, make_coordinator, with_head

ANSWERS = {
    CHAR_BATTERY_LEVEL: bytes([38]),
    CHAR_MOTOR_RUNTIME: (90_120).to_bytes(4, "little"),
    CHAR_BRUSHHEAD_LIFETIME_LIMIT: (21_600).to_bytes(2, "little"),
    CHAR_BRUSHHEAD_LIFETIME_USAGE: (7_371).to_bytes(2, "little"),
}


def _coordinator(hass, *, head=SERIAL_VALID, answers=ANSWERS, connected=True,
                 meanwhile=None, model="HX992X"):
    c = make_coordinator(hass, (SVC_BRUSHHEAD, SVC_BATTERY, SVC_SONICARE))
    if head:
        with_head(c, head)
        c._note_head_on_link(head)
    c.data.update(battery=42, motor_runtime=90_000, brushing_state="off",
                  routine_length=120)
    c.steps = []

    async def session_end(session_id, witnessed=True, ended_at=None):
        c.steps.append("record")

    async def read_chars(uuids):
        assert c._link_lock.locked()
        c.steps.append(list(uuids))
        if answers is None:
            raise RuntimeError("link gone")
        if meanwhile:
            meanwhile(c)
        return {u: answers.get(u) for u in uuids}

    c._run_session_end = session_end
    c._fetch_quietly = lambda fetching: None
    protocol = ClassicProtocol(None)
    protocol.model = model
    c._protocol = SimpleNamespace(
        read_chars=read_chars, model=model,
        parse_results=protocol.parse_results)
    c.transport = SimpleNamespace(
        is_connected=connected, has_characteristic=lambda uuid: True)
    return c


async def test_battery_head_and_runtime_are_read_after_the_record(hass):
    c = _coordinator(hass)
    await c._run_session_end_and_catch_up(None, True, None)
    assert c.steps == ["record", list(ANSWERS)]
    assert c.data["battery"] == 38
    assert c.data["motor_runtime"] == 90_120
    assert c.data["brushhead_lifetime_usage"] == 7_371
    assert c.data["brushhead_wear_pct"] == 34.1
    assert c.data["brushhead_sessions_left"] == 118
    assert c._usage_on_link == 7_371


async def test_without_a_head_only_the_handle_is_asked(hass):
    c = _coordinator(hass, head=None)
    await c._run_session_end_and_catch_up(None, True, None)
    assert c.steps[1] == [CHAR_BATTERY_LEVEL, CHAR_MOTOR_RUNTIME]
    assert c.data["battery"] == 38


async def test_a_head_taken_off_meanwhile_gets_no_wear(hass):
    def off(c):
        c._head_changes += 1
        c._note_head_on_link(None)

    c = _coordinator(hass, meanwhile=off)
    await c._run_session_end_and_catch_up(None, True, None)
    assert c.data["battery"] == 38
    assert c.data["brushhead_lifetime_usage"] == 7_251
    assert c._usage_on_link is None


@pytest.mark.parametrize("case", ["no link", "brushing", "condor"])
async def test_not_read_without_a_link_while_brushing_or_on_condor(hass, case):
    c = _coordinator(hass, connected=case != "no link")
    if case == "brushing":
        c.data["brushing_state"] = "on"
    c._use_condor = case == "condor"
    await c._run_session_end_and_catch_up(None, True, None)
    assert c.steps == ["record"]
    assert c.data["battery"] == 42


async def test_the_mode_is_read_where_the_handle_does_not_report_it(hass):
    c = _coordinator(hass, model="HX999X", head=None,
                     answers={**ANSWERS, CHAR_AVAILABLE_ROUTINE_IDS: bytes([1])})
    c._live_chars.append(CHAR_AVAILABLE_ROUTINE_IDS)
    await c._run_session_end_and_catch_up(None, True, None)
    assert CHAR_AVAILABLE_ROUTINE_IDS in c.steps[1]
    assert c.data["brushing_mode_value"] == 1


async def test_read_after_the_brush_heads_and_before_their_wear_is_noted(hass):
    c = _coordinator(hass)
    wear = []

    async def heads():
        await c._session_task
        c.steps.append("heads")

    async def note():
        wear.append(c.data["brushhead_lifetime_usage"])

    c._fetch_heads, c._note_heads = heads, note

    def start():
        c._backfill_task = asyncio.ensure_future(c._run_after_session())

    c._start_after_session = start
    c._session_task = asyncio.ensure_future(
        c._run_session_end_and_catch_up(None, True, None))
    await c._session_task
    await c._backfill_task
    assert c.steps == ["record", "heads", list(ANSWERS)]
    assert wear == [7_371]


async def test_read_again_after_a_session_filed_late(hass):
    """Stopped early, a session is filed half a minute after its end."""
    c = _coordinator(hass)
    await c._run_session_end_and_catch_up(None, True, None)
    await c._run_session_end_and_catch_up(573, False, None)
    assert c.steps == ["record", list(ANSWERS)] * 2


async def test_a_connect_without_a_session_to_fetch_reads_nothing_more(hass):
    c = _coordinator(hass)
    c._fetch_heads = c._note_heads = c._run_backfill = AsyncMock()
    await c._run_backfill_and_heads()
    assert c.steps == []


async def test_a_failed_read_keeps_the_values_and_the_rest_goes_on(hass):
    c = _coordinator(hass, answers=None)
    await c._run_session_end_and_catch_up(None, True, None)
    assert c._values_outdated
    assert c.data["battery"] == 42
    assert c.data["brushhead_lifetime_usage"] == 7_251
