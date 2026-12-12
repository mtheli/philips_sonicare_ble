"""Tests for releasing the brush from the ESP bridge (ble_release / ble_connect).

Switching the Bridge connection off has the bridge disconnect and stay off
the brush for a while, so the Philips app can connect; switching it on ends
that early. The switch follows the transport's released flag, which the
bridge reports through status events, info and heartbeats; its attributes
say until when (release_until) or that it lasts until ble_connect
(release_forever).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch


from custom_components.philips_sonicare_ble.switch import (
    RELEASE_TIMEOUT_S,
    SonicareBridgeConnectionSwitch,
)
from custom_components.philips_sonicare_ble.transport import (
    ESP_STATUS_EVENT_NAME,
    EspBridgeTransport,
)


class _FakeBus:
    def __init__(self) -> None:
        self.listeners: dict[str, object] = {}

    def async_listen(self, event_name, cb):
        self.listeners[event_name] = cb
        return lambda: None


class _FakeServices:
    def __init__(self, *, has: bool = True) -> None:
        self._has = has
        self.calls: list[tuple[str, str, dict]] = []
        self.blocking: list[bool] = []

    def has_service(self, domain, name) -> bool:
        if name.endswith("_ble_read_char_slot1"):
            return True
        return self._has and name.endswith("_ble_release_slot1")

    async def async_call(self, domain, name, data, blocking=False):
        self.calls.append((domain, name, data))
        self.blocking.append(blocking)


def _transport(services: _FakeServices) -> EspBridgeTransport:
    transport = EspBridgeTransport.__new__(EspBridgeTransport)
    transport._hass = SimpleNamespace(services=services)
    transport._device_name = "atom_echo"
    transport._esp_bridge_id = "slot1"
    transport._setup_done = True
    transport._esp_alive = True
    return transport


MAC = "24:E5:AA:9C:55:84"


async def _live_transport() -> tuple[EspBridgeTransport, list[int], object]:
    """A transport wired to a fake event bus, as after connect()."""
    bus = _FakeBus()
    hass = SimpleNamespace(services=_FakeServices(), bus=bus)
    transport = EspBridgeTransport(hass, MAC, "atom_echo", "slot1")
    changes: list[int] = []
    transport._disconnect_cb = lambda: changes.append(1)
    with (
        patch(
            "custom_components.philips_sonicare_ble.transport."
            "async_track_time_interval",
            return_value=lambda: None,
        ),
        patch.object(EspBridgeTransport, "_wait_for_bridge", return_value=None),
    ):
        await transport.connect()
    transport._detected_mac = MAC
    handler = bus.listeners[ESP_STATUS_EVENT_NAME]

    def fire(**data) -> None:
        data.setdefault("mac", MAC)
        handler(SimpleNamespace(data=data))

    return transport, changes, fire


def _switch(transport: EspBridgeTransport) -> SonicareBridgeConnectionSwitch:
    switch = SonicareBridgeConnectionSwitch.__new__(SonicareBridgeConnectionSwitch)
    switch.coordinator = SimpleNamespace(transport=transport)
    return switch


async def test_turn_off_releases_with_timeout() -> None:
    services = _FakeServices()
    await _switch(_transport(services)).async_turn_off()
    assert services.calls == [
        ("esphome", "atom_echo_ble_release_slot1",
         {"timeout_s": str(RELEASE_TIMEOUT_S)}),
    ]
    assert services.blocking == [True]


async def test_turn_on_ends_release() -> None:
    services = _FakeServices()
    await _switch(_transport(services)).async_turn_on()
    assert services.calls == [("esphome", "atom_echo_ble_connect_slot1", {})]


def test_state_follows_released_flag() -> None:
    transport = _transport(_FakeServices())
    switch = _switch(transport)
    assert switch.is_on is True
    transport._released = True
    assert switch.is_on is False
    assert switch.icon == "mdi:bluetooth-off"


def test_unavailable_on_bridge_without_release_service() -> None:
    assert _switch(_transport(_FakeServices(has=False))).available is False
    assert _switch(_transport(_FakeServices())).available is True


def test_unavailable_while_bridge_offline() -> None:
    transport = _transport(_FakeServices())
    transport._esp_alive = False
    assert _switch(transport).available is False


async def test_released_event_sets_end_time() -> None:
    transport, changes, fire = await _live_transport()
    before = datetime.now(timezone.utc)
    fire(status="released", timeout_s="600")
    assert transport.released is True
    assert transport.release_forever is False
    until = transport.release_until
    assert until is not None
    assert before + timedelta(seconds=599) <= until
    assert until <= datetime.now(timezone.utc) + timedelta(seconds=601)
    attrs = _switch(transport).extra_state_attributes
    assert attrs == {"release_until": until.isoformat(), "release_forever": False}
    assert changes == [1]


async def test_released_forever_has_no_end_time() -> None:
    transport, _, fire = await _live_transport()
    fire(status="released", timeout_s="-1")
    assert transport.released is True
    assert transport.release_forever is True
    assert _switch(transport).extra_state_attributes == {
        "release_until": None,
        "release_forever": True,
    }


async def test_release_ended_clears_everything() -> None:
    transport, changes, fire = await _live_transport()
    fire(status="released", timeout_s="-1")
    fire(status="release_ended", reason="request")
    assert transport.released is False
    assert transport.release_forever is False
    assert transport.release_until is None
    assert _switch(transport).is_on is True
    assert changes == [1, 1]


async def test_heartbeat_reports_release_after_ha_restart() -> None:
    # HA missed the released event: the heartbeat alone carries the state.
    transport, changes, fire = await _live_transport()
    fire(status="heartbeat", ble_connected="false", released="true",
         release_remaining_s="120", uptime_s="500")
    assert transport.released is True
    first = transport.release_until
    assert first is not None
    # A heartbeat whose time left differs by a second of rounding doesn't
    # move the end time and doesn't notify again.
    count = len(changes)
    fire(status="heartbeat", ble_connected="false", released="true",
         release_remaining_s="119", uptime_s="515")
    assert transport.release_until == first
    assert len(changes) == count


async def test_info_reports_forever_release() -> None:
    transport, _, fire = await _live_transport()
    fire(status="info", ble_connected="false", released="true",
         release_remaining_s="-1", uptime_s="10")
    assert transport.released is True
    assert transport.release_forever is True


async def test_bridge_restart_ends_release() -> None:
    transport, _, fire = await _live_transport()
    fire(status="heartbeat", ble_connected="false", released="true",
         release_remaining_s="-1", uptime_s="900")
    assert transport.released is True
    # Uptime went backwards: the bridge restarted, which ends any release.
    fire(status="heartbeat", ble_connected="true", uptime_s="5")
    assert transport.released is False
    assert transport.release_forever is False


async def test_release_of_another_brush_is_ignored() -> None:
    transport, changes, fire = await _live_transport()
    fire(status="released", timeout_s="600", mac="24:E5:AA:98:56:DF")
    assert transport.released is False
    assert changes == []
