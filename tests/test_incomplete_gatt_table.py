"""BlueZ can announce ServicesResolved before the GATT objects (#69).

Bleak then keeps an empty or cut-off table for the whole connection. A call to
BlueZ brings in the rest: its reply comes after everything queued before it.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.philips_sonicare_ble import config_flow as cf, transport
from custom_components.philips_sonicare_ble.const import (
    CHAR_BRUSHHEAD_SERIAL,
    CHAR_ROUTINE_LENGTH,
)
from custom_components.philips_sonicare_ble.exceptions import TransportError

FIXTURES = Path(__file__).parent / "fixtures"
ADDRESS = "24:E5:AA:00:00:01"
HX993X = "classic_hx993x_lightblue.json"


def _table(name: str = HX993X, last: str | None = "") -> list:
    """A fixture's table; ``last`` cuts it off after that characteristic."""
    services = []
    for svc in json.loads((FIXTURES / name).read_text())["gatt_services"]:
        chars = []
        services.append(SimpleNamespace(uuid=svc["uuid"], characteristics=chars))
        for char in svc["characteristics"]:
            chars.append(SimpleNamespace(uuid=char["uuid"]))
            if char["uuid"].lower() == last:
                return services
    return services


DEVICE = "/org/bluez/hci0/dev_X"


class _BlueZBackend:
    """Its module name is what marks a connection as local BlueZ."""

    _device_path = DEVICE
    services = None


_BlueZBackend.__module__ = "bleak.backends.bluezdbus.client"


def _client(services, local: bool = True):
    backend = _BlueZBackend() if local else SimpleNamespace()
    backend.services = services

    class Client:
        is_connected = True
        _backend = backend
        _connected_scanner = None
        disconnect = AsyncMock()

        @property
        def services(self):
            return backend.services

    return Client()


@pytest.fixture
def bluez(monkeypatch):
    """Bleak's own BlueZ manager, only D-Bus is replaced.

    ``queued`` is what BlueZ has not sent yet. It arrives with the reply to the
    next call on the manager's bus, as BlueZ sends its queue first.
    """
    from bleak.backends.bluezdbus import defs, manager as bluez_manager

    manager = bluez_manager.BlueZManager()
    device = {
        "Connected": True, "ServicesResolved": True, "Adapter": "/org/bluez/hci0",
    }
    manager._properties[DEVICE] = {defs.DEVICE_INTERFACE: device}

    def publish(table) -> None:
        for number, svc in enumerate(table, 1):
            path = f"{DEVICE}/service{number:02x}00"
            manager._properties[path] = {defs.GATT_SERVICE_INTERFACE: {
                "UUID": svc.uuid.lower(), "Primary": True, "Device": DEVICE,
            }}
            manager._service_map.setdefault(DEVICE, set()).add(path)
            for index, char in enumerate(svc.characteristics, 1):
                char_path = f"{path}/char{number:02x}{index:02x}"
                manager._properties[char_path] = {
                    defs.GATT_CHARACTERISTIC_INTERFACE: {
                        "UUID": char.uuid.lower(), "Service": path,
                        "Flags": ["read", "notify"],
                    }
                }
                manager._characteristic_map.setdefault(path, set()).add(char_path)

    state = SimpleNamespace(
        manager=manager, device=device, publish=publish, queued=[], calls=[],
        during=None,
    )

    async def call(message):
        state.calls.append(message)
        if state.during:
            state.during()
        publish(state.queued)

    manager._bus = SimpleNamespace(call=call)
    monkeypatch.setattr(
        bluez_manager, "get_global_bluez_manager", AsyncMock(return_value=manager)
    )

    async def connected(sent, queued=()):
        """A client as bleak returns it with only ``sent`` announced."""
        publish(sent)
        state.queued = queued
        return _client(await manager.get_services(DEVICE, True, None))

    state.connected = connected
    return state


def _uuids(client) -> list[str]:
    return sorted(char.uuid for char in client.services.characteristics.values())


ALL_UUIDS = sorted(c.uuid.lower() for s in _table() for c in s.characteristics)


@pytest.mark.parametrize("cut", [
    _table()[:0],                          # as reproduced with the emulator
    _table(last=CHAR_ROUTINE_LENGTH),      # tomeksp, 2026-12-22 23:01
    _table()[:-1],
])
async def test_the_rest_of_the_table_is_picked_up(bluez, cut) -> None:
    client = await bluez.connected(cut, _table())
    assert len(client.services.characteristics) < len(ALL_UUIDS)

    await transport.async_complete_gatt_table(client, ADDRESS)

    assert _uuids(client) == ALL_UUIDS
    # Bleak hands this one out on the next connect.
    assert await bluez.manager.get_services(DEVICE, True, None) is client.services


async def test_an_unknown_model_needs_no_list(bluez) -> None:
    own = [SimpleNamespace(uuid="12345678-0000-1000-8000-00805f9b34fb", characteristics=[
        SimpleNamespace(uuid=f"12345678-{n:04x}-1000-8000-00805f9b34fb") for n in range(3)
    ])]
    client = await bluez.connected([], own)

    await transport.async_complete_gatt_table(client, ADDRESS)

    assert len(client.services.characteristics) == 3


async def test_reconnect_with_the_kept_table_is_not_delayed(bluez) -> None:
    """BlueZ is still discovering then, reading again would wait for that."""
    client = await bluez.connected(_table())
    bluez.device["ServicesResolved"] = False

    await transport.async_complete_gatt_table(client, ADDRESS)

    assert bluez.calls == []
    assert _uuids(client) == ALL_UUIDS


async def test_proxy_connection_is_left_alone(bluez) -> None:
    await transport.async_complete_gatt_table(_client([], local=False), ADDRESS)
    assert bluez.calls == []


async def test_no_answer_does_not_block_or_keep_the_cut(monkeypatch, bluez) -> None:
    monkeypatch.setattr(transport, "_TABLE_QUERY_TIMEOUT", 0.02)
    client = await bluez.connected(_table(last=CHAR_ROUTINE_LENGTH))
    cut = client.services
    bluez.manager._bus.call = lambda message: asyncio.Event().wait()

    await asyncio.wait_for(transport.async_complete_gatt_table(client, ADDRESS), 2)
    assert client.services is cut

    bluez.publish(_table())
    kept = await bluez.manager.get_services(DEVICE, True, None)
    assert kept.get_characteristic(CHAR_BRUSHHEAD_SERIAL)


async def test_changed_bleak_internals_do_not_break_the_connect(bluez) -> None:
    client = await bluez.connected([])
    del bluez.manager._bus
    await transport.async_complete_gatt_table(client, ADDRESS)
    assert client.is_connected


def _transport(monkeypatch, client):
    captured = {}

    async def establish(cls, device, name, **kwargs):
        captured["on_disconnect"] = kwargs.get("disconnected_callback")
        return client

    monkeypatch.setattr(transport, "bleak_establish", establish)
    monkeypatch.setattr(
        transport, "async_last_service_info",
        lambda hass, address: SimpleNamespace(device=SimpleNamespace(address=ADDRESS)),
    )
    monkeypatch.setattr(transport, "describe_connection_path", lambda *a: "hci0")
    hass = SimpleNamespace(async_create_task=lambda coro: coro.close())
    return transport.BleakTransport(hass, ADDRESS), captured


async def test_connect_completes_the_table(monkeypatch, bluez) -> None:
    client = await bluez.connected(_table(last=CHAR_ROUTINE_LENGTH), _table())
    bt, _ = _transport(monkeypatch, client)
    assert bt.has_characteristic(CHAR_BRUSHHEAD_SERIAL) is None

    await bt.connect()

    assert bt.has_characteristic(CHAR_BRUSHHEAD_SERIAL) is True


async def test_a_missing_characteristic_is_reported_as_such(monkeypatch, bluez) -> None:
    without_head = [s for s in _table() if "0002a5d50006" not in s.uuid]
    bt, _ = _transport(monkeypatch, await bluez.connected(without_head))
    await bt.connect()
    assert bt.has_characteristic(CHAR_BRUSHHEAD_SERIAL) is False


async def test_link_lost_while_waiting_fails_the_connect(monkeypatch, bluez) -> None:
    client = await bluez.connected([])
    bt, captured = _transport(monkeypatch, client)
    dropped = MagicMock()
    bt.set_disconnect_callback(dropped)

    def drop():
        client.__class__.is_connected = False
        captured["on_disconnect"](client)

    bluez.during = drop
    with pytest.raises(TransportError):
        await bt.connect()

    dropped.assert_called_once()
    assert not bt.is_connected


async def test_read_chars_completes_the_table(monkeypatch, bluez) -> None:
    client = await bluez.connected(_table(last=CHAR_ROUTINE_LENGTH), _table())

    async def read_gatt_char(uuid):
        if client.services.get_characteristic(uuid) is None:
            raise RuntimeError(f"Characteristic {uuid} was not found!")
        return b"serial"

    client.read_gatt_char = read_gatt_char
    bt, _ = _transport(monkeypatch, client)

    assert await bt.read_chars([CHAR_BRUSHHEAD_SERIAL]) == {
        CHAR_BRUSHHEAD_SERIAL: b"serial"
    }


async def test_setup_probe_completes_the_table(
    hass, monkeypatch, bluez
) -> None:
    """The services the probe finds are stored with the entry."""
    client = await bluez.connected(_table(last=CHAR_ROUTINE_LENGTH), _table())
    client.read_gatt_char = AsyncMock(return_value=b"")
    flow = cf.PhilipsSonicareConfigFlow()
    flow.hass = hass
    flow.flow_id = "probe-flow"
    flow._creep_progress = AsyncMock()
    flow._async_ensure_awake = AsyncMock(return_value="awake")
    monkeypatch.setattr(cf, "async_ble_device_from_address", lambda *a: object())
    monkeypatch.setattr(cf, "bleak_establish", AsyncMock(return_value=client))
    monkeypatch.setattr(cf, "describe_connection_path", lambda *a: "hci0")
    monkeypatch.setattr(cf, "local_adapter_source", lambda client: None)

    result = await flow._async_fetch_capabilities(ADDRESS)

    assert set(result["services"]) == {s.uuid.lower() for s in _table()}
