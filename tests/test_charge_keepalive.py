"""The keepalive that holds a charging handle awake.

A handle on its charger sleeps about a minute after the last request. The
Sonicare app reads the handle clock every 20 s while the handle reports
charging; the coordinator does the same over direct Bluetooth and the ESP
bridge, not over the MQTT gateway.
"""

import asyncio
import time
from types import SimpleNamespace

import pytest

from custom_components.philips_sonicare_ble.const import CHAR_HANDLE_TIME
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)


class _Entry:
    def __init__(self):
        self.started = []

    def async_create_background_task(self, hass, coro, name):
        self.started.append(name)
        coro.close()
        return SimpleNamespace(done=lambda: False, cancel=lambda: None)


def _coordinator(*, state=3, connected=True, live=True, bridge=True, mqtt=False):
    coord = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    coord.hass = None
    coord.address = "AA:BB:CC:DD:EE:FF"
    coord.entry = _Entry()
    coord.transport = SimpleNamespace(is_connected=connected)
    coord._live_setup_done = live
    coord._is_esp_bridge = bridge
    coord._is_mqtt_gateway = mqtt
    coord._is_gateway = bridge or mqtt
    coord.data = {"handle_state_value": state}
    return coord


@pytest.mark.parametrize("bridge", [True, False])
def test_charging_starts_the_keepalive(bridge) -> None:
    coord = _coordinator(bridge=bridge)
    coord._check_charge_keepalive()
    assert coord.entry.started == ["philips_sonicare_charge_keepalive"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"state": 1},
        {"state": 2},
        {"connected": False},
        {"live": False},
        {"bridge": False, "mqtt": True},
    ],
)
def test_no_keepalive_otherwise(kwargs) -> None:
    async def run():
        coord = _coordinator(**kwargs)
        coord._check_charge_keepalive()
        assert coord.entry.started == []

    asyncio.run(run())


def test_started_once_per_charging_spell() -> None:
    async def run():
        coord = _coordinator()
        coord._check_charge_keepalive()
        coord._check_charge_keepalive()
        assert len(coord.entry.started) == 1
        # Off the charger and back on: a new spell.
        coord.data = {"handle_state_value": 1}
        coord._check_charge_keepalive()
        coord.data = {"handle_state_value": 3}
        coord._check_charge_keepalive()
        assert len(coord.entry.started) == 2

    asyncio.run(run())


def _clock_io(coord, condor, clock):
    calls = []

    async def read_char(uuid):
        calls.append(("read", uuid))
        return int(clock).to_bytes(4, "little")

    async def write_char(uuid, value):
        calls.append(("write", uuid, int.from_bytes(value, "little")))

    async def get_props(product, port):
        calls.append(("get", product, port))
        return {"HandleTime": clock}

    async def put_props(product, port, props):
        calls.append(("put", product, port, props["HandleTime"]))
        return True

    coord._use_condor = condor
    coord.transport.read_char = read_char
    coord.transport.write_char = write_char
    coord._protocol = SimpleNamespace(get_props=get_props, put_props=put_props)
    return calls


@pytest.mark.parametrize("condor", [False, True])
def test_keepalive_reads_and_sets_a_dated_clock(condor) -> None:
    coord = _coordinator()
    now = int(time.time())
    calls = _clock_io(coord, condor, now - 3)
    asyncio.run(coord._read_handle_time())
    assert len(calls) == 2
    if condor:
        assert calls[0] == ("get", "1", "Sonicare")
        assert calls[1][:3] == ("put", "1", "Sonicare")
    else:
        assert calls[0] == ("read", CHAR_HANDLE_TIME)
        assert calls[1][:2] == ("write", CHAR_HANDLE_TIME)
    assert abs(calls[1][-1] - now) <= 2


@pytest.mark.parametrize("condor", [False, True])
@pytest.mark.parametrize("clock", ["count", "off"])
def test_keepalive_leaves_other_clocks_alone(condor, clock) -> None:
    """A clock still counting, or set wrong, is left to the next connect."""
    coord = _coordinator()
    value = 12345 if clock == "count" else int(time.time()) - 86400
    calls = _clock_io(coord, condor, value)
    asyncio.run(coord._read_handle_time())
    assert len(calls) == 1


def test_keepalive_loop_stops_when_charging_ends(monkeypatch) -> None:
    coord = _coordinator()
    coord._use_condor = False
    coord._link_lock = asyncio.Lock()
    coord.CHARGE_KEEPALIVE_INTERVAL = 0
    reads = []

    async def read_char(uuid):
        if uuid != CHAR_HANDLE_TIME:
            return b"\x46"
        reads.append(uuid)
        if len(reads) == 3:
            coord.data = {"handle_state_value": 1}
        return b"\x00\x00\x00\x00"

    coord.transport.read_char = read_char
    asyncio.run(coord._charge_keepalive())
    assert len(reads) == 3


def test_keepalive_loop_honours_a_limit() -> None:
    coord = _coordinator()
    coord._use_condor = False
    coord._link_lock = asyncio.Lock()
    coord.CHARGE_KEEPALIVE_INTERVAL = 0
    coord.CHARGE_KEEPALIVE_LIMIT = 0
    reads = []

    async def read_char(uuid):
        if uuid == CHAR_HANDLE_TIME:
            reads.append(uuid)
        return b""

    coord.transport.read_char = read_char
    asyncio.run(coord._charge_keepalive())
    assert len(reads) == 1


def test_classic_battery_is_read_again_while_charging() -> None:
    coord = _coordinator()
    coord._use_condor = False
    coord.data = {"handle_state_value": 3, "battery": 70}
    published = []
    coord.async_set_updated_data = published.append

    async def read_char(uuid):
        return bytes([72])

    coord.transport.read_char = read_char
    asyncio.run(coord._refresh_charging_battery())
    assert published and published[-1]["battery"] == 72


def test_condor_battery_is_left_to_its_reports() -> None:
    coord = _coordinator()
    coord._use_condor = True

    async def read_char(uuid):
        raise AssertionError("not read")

    coord.transport.read_char = read_char
    asyncio.run(coord._refresh_charging_battery())


def test_the_keepalive_ends_after_twenty_minutes() -> None:
    """Reads and clock writes stop where a handle keeps the link longer."""
    assert PhilipsSonicareCoordinator.CHARGE_KEEPALIVE_LIMIT == 20 * 60


def test_a_spent_keepalive_stays_off_until_the_spell_ends() -> None:
    """After its limit the keepalive does not start again on the next update,
    only once the handle stopped charging (or reconnected)."""
    async def run():
        coord = _coordinator()
        coord._use_condor = False
        coord._link_lock = asyncio.Lock()
        coord.CHARGE_KEEPALIVE_INTERVAL = 0
        coord.CHARGE_KEEPALIVE_LIMIT = 0
        published = []

        async def read_char(uuid):
            return b"" if uuid == CHAR_HANDLE_TIME else b"\x46"

        coord.transport.read_char = read_char

        def publish(data):
            coord.data = data
            published.append(data)
            coord._check_charge_keepalive()

        coord.async_set_updated_data = publish
        coord._check_charge_keepalive()
        assert len(coord.entry.started) == 1
        task = asyncio.ensure_future(coord._charge_keepalive())
        coord._keepalive_task = task
        await task
        assert coord._keepalive_task is None
        assert coord._keepalive_spent
        assert published  # the battery, published from inside the task
        coord._check_charge_keepalive()
        assert len(coord.entry.started) == 1
        coord._stop_charge_keepalive()
        coord._check_charge_keepalive()
        assert len(coord.entry.started) == 2

    asyncio.run(run())


def test_a_replaced_keepalive_steps_aside() -> None:
    """A keepalive whose place another one took ends without reading."""
    async def run():
        coord = _coordinator()
        coord._use_condor = False
        coord._link_lock = asyncio.Lock()
        coord.CHARGE_KEEPALIVE_INTERVAL = 0
        coord.CHARGE_KEEPALIVE_LIMIT = 0
        reads = []

        async def read_char(uuid):
            reads.append(uuid)
            return b""

        coord.transport.read_char = read_char
        coord._keepalive_task = SimpleNamespace(done=lambda: False)
        await coord._charge_keepalive()
        assert reads == []

    asyncio.run(run())
