"""HX999X: a mode changed from the app shows in Home Assistant.

The handle has no mode button and keeps the selected mode in 0x4022, which
does not report changes. It is read on every connect, not just the first.
"""
from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble.const import (
    CHAR_AVAILABLE_ROUTINE_IDS,
    CONF_ADDRESS,
    CONF_ESP_DEVICE_NAME,
    CONF_SERVICES,
    CONF_TRANSPORT_TYPE,
    DOMAIN,
    SVC_ROUTINE,
    SVC_SONICARE,
    TRANSPORT_ESP_BRIDGE,
)
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)
from custom_components.philips_sonicare_ble.select import SonicareBrushingModeSelect

from .test_condor_session_reset import ADDRESS


class Handle:
    is_connected = True

    def __init__(self) -> None:
        self.mode = 0

    async def read_char(self, uuid):
        return bytes([self.mode]) if uuid == CHAR_AVAILABLE_ROUTINE_IDS else None

    async def write_char(self, uuid, data):
        if uuid == CHAR_AVAILABLE_ROUTINE_IDS:
            self.mode = data[0]


def _coordinator(hass, model="HX999X"):
    entry = MockConfigEntry(domain=DOMAIN, data={
        CONF_ADDRESS: ADDRESS,
        CONF_TRANSPORT_TYPE: TRANSPORT_ESP_BRIDGE,
        CONF_ESP_DEVICE_NAME: "sonicare-bridge",
        CONF_SERVICES: [SVC_SONICARE, SVC_ROUTINE],
        "model": model,
    })
    entry.add_to_hass(hass)
    c = PhilipsSonicareCoordinator(hass, entry, Handle())
    c.data.update(brushing_mode="clean", brushing_mode_value=0)

    async def _subscribed() -> int:
        return 0

    c._scanner_needs_eager_smp = lambda: False
    c._start_all_notifications = _subscribed
    # The first connect after a start is behind it.
    c._full_read_done = True
    return c


async def test_a_mode_changed_in_between_is_read_on_reconnect(hass):
    c = _coordinator(hass)
    c.transport.mode = 1
    await c._setup_classic_session()
    assert c.data["brushing_mode"] == "white_plus"


async def test_a_mode_set_here_does_not_hide_a_later_change(hass):
    c = _coordinator(hass)
    select = SonicareBrushingModeSelect(c, c.entry)
    await c.async_set_brushing_mode("white_plus")
    assert select.current_option == "white_plus"

    c.transport.mode = 2
    await c._setup_classic_session()
    assert select.current_option == c.data["brushing_mode"] == "gum_health"


async def test_a_choice_stored_by_an_older_version_is_ignored(hass):
    c = _coordinator(hass)
    c.data["selected_mode"] = "white_plus"
    assert SonicareBrushingModeSelect(c, c.entry).current_option == "clean"


@pytest.mark.parametrize("model", ["HX992X", "HX960X", "HX6340"])
async def test_other_handles_do_not_read_it(hass, model):
    """There it is the list of modes the handle has, or not there at all."""
    assert CHAR_AVAILABLE_ROUTINE_IDS not in _coordinator(hass, model)._live_chars
