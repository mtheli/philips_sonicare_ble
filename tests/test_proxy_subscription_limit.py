"""A stock ESPHome Bluetooth proxy allows 12 subscriptions at a time.

The live readings and a stored session have to get by with that: the session
count is read rather than subscribed, and a session is fetched only once the
live subscriptions are set up.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble.const import (
    CHAR_ACTIVE_SESSION_ID,
    CHAR_BATTERY_LEVEL,
    CHAR_BRUSHHEAD_SERIAL,
    CHAR_BRUSHING_STATE,
    CHAR_HANDLE_STATE,
    CHAR_LATEST_SESSION_ID,
    CHAR_SESSION_COUNT,
    CONF_ADDRESS,
    CONF_SERVICES,
    DOMAIN,
    NOTIFICATION_CHARS,
    SVC_BATTERY,
    SVC_BRUSHHEAD,
    SVC_ROUTINE,
    SVC_SENSOR,
    SVC_SONICARE,
    SVC_STORAGE,
)
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)

from .test_stored_pressure import StoringHandle

LIMIT = 12
SID = 337
SERIAL = bytes.fromhex("04A15C32F08011")


class ProxiedHandle(StoringHandle):
    """The handle of the pressure tests behind a proxy with 12 places."""

    disconnect_count = 0

    def __init__(self) -> None:
        super().__init__(SID)
        self.values = {
            CHAR_HANDLE_STATE: bytes([1]),
            CHAR_BRUSHING_STATE: bytes([0]),
            CHAR_BRUSHHEAD_SERIAL: SERIAL,
            CHAR_SESSION_COUNT: (300).to_bytes(2, "little"),
        }
        self.most = 0
        self.refused: list[str] = []
        self.reads: list[str] = []
        # Holds the battery read, the first after the subscriptions.
        self.gate: asyncio.Event | None = None

    async def read_char(self, uuid):
        self.reads.append(uuid)
        await asyncio.sleep(0)
        if uuid == CHAR_BATTERY_LEVEL and self.gate is not None:
            await self.gate.wait()
        if uuid in self.values:
            return self.values[uuid]
        return await super().read_char(uuid)

    async def subscribe(self, uuid, cb):
        await asyncio.sleep(0.001)
        if len(self.subscribed) >= LIMIT:
            self.refused.append(uuid)
            raise RuntimeError("error=128")
        await super().subscribe(uuid, cb)
        self.most = max(self.most, len(self.subscribed))

    async def unsubscribe_all(self):
        self.subscribed.clear()


@pytest.fixture
def link(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={
        CONF_ADDRESS: "AA:BB:CC:DD:EE:FF",
        CONF_SERVICES: [SVC_SONICARE, SVC_ROUTINE, SVC_STORAGE, SVC_SENSOR,
                        SVC_BRUSHHEAD, SVC_BATTERY],
        "model": "HX992X",
    })
    entry.add_to_hass(hass)
    handle = ProxiedHandle()
    c = PhilipsSonicareCoordinator(hass, entry, handle)
    c.async_set_updated_data = MagicMock(
        side_effect=lambda data: setattr(c, "data", data))
    c._scanner_needs_eager_smp = lambda: False
    c._set_handle_clock = AsyncMock()
    c._start_backfill = MagicMock()
    c._after_connect_serial_read = MagicMock()
    c._full_read_done = True
    yield c, handle
    c._cancel_counterfeit_timer()


async def _until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


async def test_a_session_due_on_connect_leaves_the_live_readings_their_places(link):
    c, handle = link

    assert await c._setup_classic_session() == len(NOTIFICATION_CHARS)
    await _until(lambda: c._session_task and c._session_task.done())

    assert handle.refused == []
    assert handle.subscribed == set(NOTIFICATION_CHARS)
    assert handle.most == LIMIT
    record = c.data["last_session"]
    assert record["session_id"] == SID
    # The header had its place too: the pressure is vouched for twice.
    assert record["pressure"] == {"too_high_seconds": 19.7}


async def test_the_header_is_the_one_to_go_when_a_place_is_missing(link, monkeypatch):
    c, handle = link
    monkeypatch.setattr(f"{__name__}.LIMIT", LIMIT - 1)

    assert await c._setup_classic_session() == len(NOTIFICATION_CHARS)
    await _until(lambda: c._session_task and c._session_task.done())

    assert handle.refused == [CHAR_ACTIVE_SESSION_ID]
    assert c.data["last_session"]["session_id"] == SID


async def test_a_link_lost_during_setup_ends_the_wait(link):
    c, handle = link
    handle.gate = asyncio.Event()
    setup = asyncio.create_task(c._setup_classic_session())
    await _until(lambda: CHAR_BATTERY_LEVEL in handle.reads)
    _report_newest(c, SID)
    assert c._session_task is not None
    await asyncio.sleep(0.02)
    assert not c._session_task.done()
    assert not any(char == "40e0" for char, _ in handle.writes)

    handle.is_connected = False
    setup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await setup
    await _until(lambda: c._session_task.done())

    assert not any(char == "40e0" for char, _ in handle.writes)
    assert c.data.get("last_session") is None


async def test_brushing_started_during_setup_calls_the_fetch_off(link):
    c, handle = link
    handle.gate = asyncio.Event()
    setup = asyncio.create_task(c._setup_classic_session())
    await _until(lambda: CHAR_BATTERY_LEVEL in handle.reads)
    _report_newest(c, SID)
    assert c._session_task is not None
    c._subscribe_sensor_data = AsyncMock()
    c._arm_stall_watch = MagicMock()
    c.data = {**c.data, "brushing_state": "on"}
    handle.gate.set()
    await setup
    await _until(lambda: c._session_task.done())

    assert not any(char == "40e0" for char, _ in handle.writes)


async def test_a_wait_carries_over_to_a_link_set_up_meanwhile(link):
    c, _ = link
    c._live_setup_event = first = asyncio.Event()
    waiting = asyncio.create_task(c._live_notifications_set_up())
    await asyncio.sleep(0)
    first.set()
    c._live_setup_event = second = asyncio.Event()
    await asyncio.sleep(0.01)
    assert not waiting.done()
    second.set()
    await waiting


async def _connected(c, handle):
    """Set up, with the newest session already held."""
    c.data["last_session"] = {
        "session_id": SID, "started_at": "2026-12-01T07:00:00+00:00",
        "pressure": {"too_high_seconds": 19.7},
    }
    await c._setup_classic_session()
    assert c.data["session_count"] == 300
    handle.reads.clear()
    c._start_session_end_task = MagicMock()


def _report_newest(c, sid):
    c._live_cb(CHAR_LATEST_SESSION_ID, sid.to_bytes(2, "little"))


async def test_a_new_session_has_the_count_read(link):
    c, handle = link
    await _connected(c, handle)
    handle.values[CHAR_SESSION_COUNT] = (301).to_bytes(2, "little")

    _report_newest(c, SID + 1)
    await _until(lambda: c.data["session_count"] == 301)
    assert handle.reads == [CHAR_SESSION_COUNT]

    # The same id again is no new session.
    _report_newest(c, SID + 1)
    await asyncio.sleep(0.02)
    assert handle.reads == [CHAR_SESSION_COUNT]


async def test_the_count_waits_for_a_fetch_and_is_left_to_it(link):
    """Mid-fetch it counts another kind of record."""
    c, handle = link
    await _connected(c, handle)

    async with c._link_lock:
        _report_newest(c, SID + 1)
        await asyncio.sleep(0.02)
        assert handle.reads == []
        c._storage_fetch_active = True
    await asyncio.sleep(0.02)

    assert handle.reads == []
    assert c.data["session_count"] == 300
    assert c._count_read_pending is False
