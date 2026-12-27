"""A Condor handle's clock is set once the session is filed, not as the motor
stops (#73)."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)


def _coordinator(deferred=True):
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c.address = "24:E5:AA:00:00:73"
    c.data = {"brushing_state": "on", "latest_session_id": 40}
    c.hass = MagicMock()
    c.entry = MagicMock()
    c.started = []

    def create(_hass, coro, name):
        coro.close()
        c.started.append(name)
    c.entry.async_create_background_task = create
    c._clock_deferred, c._clock_deferred_id = deferred, 40
    c._apply_parsed = lambda delta: {**c.data, **delta}
    c.async_set_updated_data = lambda data: setattr(c, "data", data)
    c._start_backfill = MagicMock()
    c._use_condor = True
    return c


def _clock_set(c):
    return c.started.count("philips_sonicare_clock")


@pytest.fixture(autouse=True)
def _keeps_history(monkeypatch):
    monkeypatch.setattr(PhilipsSonicareCoordinator, "keeps_history", True)


def test_a_pause_leaves_the_clock_alone():
    c = _coordinator()
    for state in ("off", "on", "off"):
        c._on_condor_delta({"brushing_state": state})
    assert _clock_set(c) == 0


def test_set_as_the_session_is_filed_after_the_stop():
    c = _coordinator()
    c._on_condor_delta({"brushing_state": "off"})
    c._on_condor_delta({"latest_session_id": 41})
    assert _clock_set(c) == 1


def test_set_at_the_stop_when_the_session_was_filed_before():
    c = _coordinator()
    c._on_condor_delta({"latest_session_id": 41})
    assert _clock_set(c) == 0
    c._on_condor_delta({"brushing_state": "off"})
    assert _clock_set(c) == 1


def test_a_clock_not_put_off_is_not_touched():
    c = _coordinator(deferred=False)
    c._on_condor_delta({"brushing_state": "off", "latest_session_id": 41})
    assert _clock_set(c) == 0


async def test_brushing_again_before_the_write_puts_it_off_again():
    c = _coordinator()
    c.CONDOR_SETTLE_S = 0
    c.transport = MagicMock(is_connected=True)
    c._link_lock = asyncio.Lock()
    c._protocol = MagicMock(get_props=AsyncMock(return_value={"HandleTime": 1_798_000_000}))
    c._write_handle_clock = AsyncMock()
    c.redate_history = MagicMock()
    c.data = {"brushing_state": "on", "latest_session_id": 41}
    await c._set_deferred_clock()
    c._write_handle_clock.assert_not_awaited()
    assert c._clock_deferred and c._clock_deferred_id == 41
