"""Wake on the adapter's packets while a listen-only proxy is preferred.

Before each wait the advertisement history is cleared, so that the next
packet of the brush's static payload counts as new and reaches HA's
callback. That only holds when a scanner that can connect hears it first.
When a listen-only proxy does, the manager keeps the proxy as the
preferred scanner: the copy the adapter receives is stored without a
callback, and every later packet is a repeat. HA's callback never fires
although the brush is awake and in range.

These run against the real Bluetooth manager, so they need a core with
the per-packet callback and with advertisement history clearing.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BaseHaRemoteScanner,
    HaBluetoothConnector,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble.const import (
    CONF_ADDRESS,
    CONF_SERVICES,
    CONF_TRANSPORT_TYPE,
    DOMAIN,
    TRANSPORT_BLEAK,
)
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)
from custom_components.philips_sonicare_ble.transport import (
    BleakTransport,
    describe_available_paths,
)

try:
    from habluetooth import BluetoothManager

    PER_PACKET = hasattr(
        BluetoothManager, "async_register_advertisement_callback"
    ) and hasattr(bluetooth, "async_clear_advertisement_history")
except ImportError:
    PER_PACKET = False

pytestmark = [
    pytest.mark.skipif(
        not PER_PACKET, reason="core without the per-packet advertisement callback"
    ),
    pytest.mark.usefixtures("enable_bluetooth"),
]

ADDRESS = "AA:BB:CC:DD:EE:FF"
PROXY = "AA:BB:CC:00:00:01"
HCI0 = "AA:BB:CC:00:00:02"


class _Scanner(BaseHaRemoteScanner):
    """A scanner that hears the brush when told to."""

    def hears(self, rssi: int) -> None:
        # The same payload every time, as the brush sends it.
        self._async_on_advertisement(
            ADDRESS,
            rssi,
            "Philips Sonicare",
            ["477ea600-a260-11e4-ae37-0002a5d50001"],
            {},
            {477: b"\x01\x02"},
            None,
            {},
            time.monotonic(),
        )


def _add_scanner(hass, source: str, connectable: bool) -> _Scanner:
    connector = HaBluetoothConnector(
        client=None, source=source, can_connect=lambda: True
    )
    scanner = _Scanner(source, source, connector, connectable)
    unsetup = scanner.async_setup()
    unregister = bluetooth.async_register_scanner(hass, scanner)

    def _remove() -> None:
        unregister()
        unsetup()

    scanner.remove = _remove
    return scanner


@pytest.fixture
async def proxy(hass):
    """A Bluetooth proxy that listens only."""
    scanner = _add_scanner(hass, PROXY, connectable=False)
    yield scanner
    scanner.remove()


@pytest.fixture
async def hci0(hass):
    """An adapter the brush can connect through."""
    scanner = _add_scanner(hass, HCI0, connectable=True)
    yield scanner
    scanner.remove()


@pytest.fixture
async def coordinator(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ADDRESS: ADDRESS,
            CONF_TRANSPORT_TYPE: TRANSPORT_BLEAK,
            CONF_SERVICES: [],
            "model": "HX993X",
        },
    )
    entry.add_to_hass(hass)
    coordinator = PhilipsSonicareCoordinator(
        hass, entry, BleakTransport(hass, ADDRESS)
    )
    yield coordinator
    if coordinator._live_task:
        coordinator._live_task.cancel()
    await coordinator.async_shutdown()


async def _settle() -> None:
    """Let the monitor loop run up to its next wait."""
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
def connects(hass, coordinator, monkeypatch):
    """What each connect of the monitor loop found to connect with."""
    seen: list[tuple[object, list[str | None]]] = []

    async def _connect() -> None:
        seen.append((
            coordinator.transport._connect_device(),
            [path["source"] for path in describe_available_paths(hass, ADDRESS)],
        ))
        await asyncio.Event().wait()  # the link itself is not the subject

    monkeypatch.setattr(coordinator.transport, "connect", _connect)
    return seen


async def test_wakes_when_the_listen_only_proxy_hears_the_brush_first(
    coordinator, connects, proxy, hci0
) -> None:
    await coordinator.async_start()
    await _settle()  # history cleared, waiting for an advertisement

    for _ in range(3):
        proxy.hears(-72)
        hci0.hears(-74)
    await _settle()

    # One connect, and it finds the adapter's device: the packet that woke
    # the loop is in the connectable history by the time the loop resumes.
    assert len(connects) == 1
    device, sources = connects[0]
    assert device is not None and device.address == ADDRESS
    assert sources == [HCI0]


async def test_wakes_when_the_adapter_hears_the_brush_first(
    coordinator, connects, proxy, hci0
) -> None:
    await coordinator.async_start()
    await _settle()

    hci0.hears(-74)
    proxy.hears(-72)
    await _settle()

    assert len(connects) == 1
    assert connects[0][0] is not None


async def test_listen_only_proxy_alone_starts_no_connect(
    coordinator, connects, proxy, hci0
) -> None:
    await coordinator.async_start()
    await _settle()

    for _ in range(5):
        proxy.hears(-50)
    await _settle()

    assert connects == []
    assert not coordinator._wake_event.is_set()


async def test_repeated_packets_wake_without_clearing_the_history(
    coordinator, proxy, hci0
) -> None:
    coordinator._start_advertisement_callback()
    proxy.hears(-72)
    hci0.hears(-74)
    assert coordinator._adv_wake

    coordinator._consume_wake()
    proxy.hears(-72)
    assert not coordinator._wake_event.is_set()
    hci0.hears(-74)

    assert coordinator._wake_event.is_set() and coordinator._adv_wake
