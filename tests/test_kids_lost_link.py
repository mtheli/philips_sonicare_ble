"""A Kids session whose end nobody saw is not dated to the reconnect.

A Sonicare for Kids reports no brushing state: its session end is the handle
state leaving "running". That state is kept over a lost link, for the
charging sensor, so a session that ended while nobody was connected looked
like one ending at the reconnect, and was written down with that time.
"""
from __future__ import annotations

import asyncio

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble.const import (
    CONF_ADDRESS,
    CONF_ESP_DEVICE_NAME,
    CONF_SERVICES,
    CONF_TRANSPORT_TYPE,
    DOMAIN,
    HANDLE_STATE_RUNNING,
    SVC_ROUTINE,
    SVC_SONICARE,
    SVC_STORAGE,
    TRANSPORT_ESP_BRIDGE,
)
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)

from .test_condor_session_reset import ADDRESS, FailingBridgeTransport

HANDLE_STATE_STANDBY = 1
HANDLE_STATE_CHARGING = 3
HELD = {"session_id": 699, "duration": 120, "source": "retained_session"}


class KidsTransport(FailingBridgeTransport):
    async def unsubscribe_all(self) -> None:
        return None


@pytest.fixture
async def link(hass):
    """A coordinator in its live loop: the real disconnect handling runs."""
    entry = MockConfigEntry(domain=DOMAIN, data={
        CONF_ADDRESS: ADDRESS,
        CONF_TRANSPORT_TYPE: TRANSPORT_ESP_BRIDGE,
        CONF_ESP_DEVICE_NAME: "sonicare-bridge",
        CONF_SERVICES: [SVC_SONICARE, SVC_ROUTINE, SVC_STORAGE],
        "model": "HX6340",
    })
    entry.add_to_hass(hass)
    transport = KidsTransport()
    c = PhilipsSonicareCoordinator(hass, entry, transport)
    c._is_esp_bridge = False
    c.data.update(latest_session_id=699, last_session=dict(HELD))
    c.fetches = []
    c._start_session_end_task = lambda session_id=None, witnessed=True, ended_at=None: (
        c.fetches.append((session_id, witnessed, ended_at)))

    async def _setup() -> int:
        return 1

    c._setup_classic_session = _setup
    task = hass.async_create_task(c._start_live_monitoring())
    for _ in range(50):
        await asyncio.sleep(0)
        if c._live_setup_done:
            break
    assert c._live_setup_done
    yield c
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _report(c, **values):
    c.data = c._apply_parsed(values)


def _drop(c):
    c.transport.is_connected = False
    c.transport._cb()


def _reconnect(c):
    c.transport.is_connected = True
    c.transport._cb()


def _brush(c, seconds):
    _report(c, handle_state_value=HANDLE_STATE_STANDBY, brushing_time=0)
    _report(c, handle_state_value=HANDLE_STATE_RUNNING, brushing_time=1)
    _report(c, brushing_time=seconds)


async def test_an_end_seen_on_the_link_is_still_written_down(link):
    _brush(link, 118)
    _report(link, handle_state_value=HANDLE_STATE_STANDBY, brushing_time=0)

    assert link.data["last_session"]["source"] == "observed"
    assert link.data["last_session"]["duration"] == 118
    (session_id, witnessed, ended_at), = link.fetches
    assert session_id is None and witnessed and ended_at is not None


@pytest.mark.parametrize("state", [HANDLE_STATE_STANDBY, HANDLE_STATE_CHARGING])
@pytest.mark.parametrize("timer", [0, 60, 118])
async def test_an_end_during_a_lost_link_is_left_to_the_handle(link, state, timer):
    """Whatever the timer still reads. Only the stored record is asked for,
    and not as one whose end was seen."""
    _brush(link, 60)
    _drop(link)
    _reconnect(link)
    _report(link, handle_state_value=state, brushing_time=timer,
            latest_session_id=700)

    assert link.data["last_session"] == HELD
    assert link.fetches == [(700, False, None)]


async def test_the_state_may_come_ahead_of_the_session_id(link):
    _brush(link, 60)
    _drop(link)
    _reconnect(link)
    _report(link, handle_state_value=HANDLE_STATE_STANDBY)
    assert link.fetches == []
    _report(link, latest_session_id=700)

    assert link.data["last_session"] == HELD
    assert link.fetches == [(700, False, None)]


async def test_a_short_drop_within_the_session_keeps_its_end(link):
    """Still running on the new link: the end is seen after all."""
    _brush(link, 60)
    _drop(link)
    _reconnect(link)
    _report(link, handle_state_value=HANDLE_STATE_RUNNING, brushing_time=65)
    _report(link, brushing_time=120)
    _report(link, handle_state_value=HANDLE_STATE_STANDBY, brushing_time=0)

    assert link.data["last_session"]["source"] == "observed"
    assert link.data["last_session"]["duration"] == 120
    assert link.fetches[0][1] is True


async def test_another_session_running_at_the_reconnect_keeps_its_own_time(link):
    """The first one ended, and a shorter one began, during the drop."""
    _brush(link, 100)
    _drop(link)
    _reconnect(link)
    _report(link, handle_state_value=HANDLE_STATE_RUNNING, brushing_time=10)
    _report(link, brushing_time=30)
    _report(link, handle_state_value=HANDLE_STATE_STANDBY, brushing_time=0)

    assert link.data["last_session"]["duration"] == 30


async def test_the_old_time_does_not_count_when_the_state_comes_first(link):
    _brush(link, 100)
    _drop(link)
    _reconnect(link)
    _report(link, handle_state_value=HANDLE_STATE_RUNNING)
    _report(link, battery=50)
    _report(link, brushing_time=30)
    _report(link, handle_state_value=HANDLE_STATE_STANDBY, brushing_time=0)

    assert link.data["last_session"]["duration"] == 30


async def test_the_next_session_after_a_missed_end_is_watched_again(link):
    _brush(link, 60)
    _drop(link)
    _reconnect(link)
    _report(link, handle_state_value=HANDLE_STATE_STANDBY, brushing_time=0)
    _brush(link, 42)
    _report(link, handle_state_value=HANDLE_STATE_STANDBY, brushing_time=0)

    assert link.data["last_session"]["duration"] == 42


async def test_the_charging_state_is_still_kept_over_a_drop(link):
    _report(link, handle_state_value=HANDLE_STATE_CHARGING)
    _drop(link)
    assert link.data["handle_state_value"] == HANDLE_STATE_CHARGING
