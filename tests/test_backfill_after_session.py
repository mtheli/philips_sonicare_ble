"""Older sessions are caught up on after brushing, where it kept them waiting.

They are fetched on connect. With the brush running by then nothing is, and a
brush always switched on before it connects never got to them.
"""
from __future__ import annotations

import asyncio

import pytest

from custom_components.philips_sonicare_ble.const import CONF_SESSION_BRUSHHEADS

from .test_session_brushheads import _store, _wanting


def _connected_while_brushing(heads=True):
    handle = _store()
    c = _wanting(handle)
    c.entry.options = {CONF_SESSION_BRUSHHEADS: heads}
    c.data["brushing_state"] = "on"
    c.steps = []

    async def session_end(session_id, witnessed=True, ended_at=None):
        c.steps.append("record")
        c.history.add(dict(handle.records[9], session_id=9))

    async def refresh():
        if c._values_outdated:
            c._values_outdated = False
            c.steps.append(("values", list(handle.asked)))

    c._run_session_end = session_end
    c._refresh_after_session = refresh
    c._fetch_quietly = lambda fetching: None
    tasks = []

    def create(hass, coro, name):
        tasks.append(asyncio.ensure_future(coro))
        return tasks[-1]

    c.entry.async_create_background_task = create
    c._backfill_task = c._session_task = None
    return c, handle


async def _brushing_ends(c):
    c.data["brushing_state"] = "off"
    await c._run_session_end_and_catch_up(None, True, None)
    if c._backfill_task:
        await c._backfill_task


@pytest.mark.parametrize("heads", [True, False])
async def test_the_older_sessions_come_last_after_brushing(heads):
    c, handle = _connected_while_brushing(heads)
    await c._run_backfill_and_heads()
    assert handle.asked == [] and c._backfill_cut_short
    await _brushing_ends(c)
    # The session and the values first, none of the older ones by then.
    assert c.steps == ["record", ("values", [])]
    assert handle.asked == [8, 7, 6, 5]
    assert handle.heads_asked == ([9, 8, 7, 6, 5] if heads else [])
    assert not c._backfill_cut_short


async def test_brushing_again_keeps_the_rest_for_the_next_end():
    c, handle = _connected_while_brushing(False)
    await c._run_backfill_and_heads()
    fetch, handle_fetch = [], c._protocol.fetch_stored_session

    async def one_then_brushing(sid, **kw):
        fetch.append(sid)
        c.data["brushing_state"] = "on"
        return await handle_fetch(sid, **kw)

    c._protocol.fetch_stored_session = one_then_brushing
    await _brushing_ends(c)
    assert fetch == [8] and c._backfill_cut_short
    c._protocol.fetch_stored_session = handle_fetch
    c._backfill_task = None
    await _brushing_ends(c)
    assert sorted(c.history.sessions) == [5, 6, 7, 8, 9]


async def test_no_second_run_where_the_first_was_not_cut_short():
    """A low newest id seen twice reads as a reset; twice is two connects."""
    c, handle = _connected_while_brushing(False)
    c.data["brushing_state"] = "off"
    await c._run_backfill_and_heads()
    held = dict(c.history.sessions)
    c.data["latest_session_id"] = 3
    await c._run_backfill_and_heads()
    assert c.history._reset_suspected
    handle.asked.clear()
    await _brushing_ends(c)
    assert handle.asked == [] and c.history.sessions.keys() == held.keys()
