"""The setup dialog reads a Condor handle's ports over the link it already has.

Two things come out of that read which nothing else in the flow can supply:
the port list, which decides which entities the entry starts with, and the
type number from the ``device`` port — the only in-band model source on a
handle that has no Device Information service, which is exactly the HX6600
from Issue #33.

The read is never allowed to be fatal. A handle that drops the link here is
the one that most needs its setup to still go through.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from custom_components.philips_sonicare_ble.config_flow import PhilipsSonicareConfigFlow
from custom_components.philips_sonicare_ble.const import CONDOR_DEVICE_PRODUCT
from custom_components.philips_sonicare_ble.transport import TransportError

HX6600_PORTS = {
    "0": ["sub", "echo", "echo.b", "time", "firmware"],
    "1": [
        "Sonicare", "RoutineStatus", "SessionStorage", "SessionStorage.b",
        "Battery", "device", "bleui", "bleadvparams", "bledis", "firmware",
        "CNfirmware",
    ],
}


class StubTransport:
    is_connected = True


def _flow(hass) -> PhilipsSonicareConfigFlow:
    flow = PhilipsSonicareConfigFlow()
    flow.hass = hass
    return flow


def _protocol_stub(ports, *, props=None, connect_error=None):
    """A handle that answers from ``props``, keyed by ``(product, port)``."""
    proto = AsyncMock()
    if connect_error is not None:
        proto.connect.side_effect = connect_error
    proto.discover_products.return_value = list(ports)
    proto.discover_ports.side_effect = lambda prod: list(ports[prod])
    answers = props or {}
    proto.get_props.side_effect = lambda prod, port, **kw: answers.get(
        (prod, port), {}
    )
    return proto


HX6600_ANSWERS = {
    ("1", "device"): {"modelid": "HX6600", "type": "HX6600", "serial": "0000000000"},
    ("1", "Battery"): {"BatteryPercent": 51, "BateryMV": 3682},
    ("0", "firmware"): {"name": "Sonicare4Kids", "version": "7.4.5"},
}


async def test_reads_ports_and_what_the_dialog_needs(hass) -> None:
    proto = _protocol_stub(HX6600_PORTS, props=HX6600_ANSWERS)
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        ports, details = await _flow(hass)._async_read_condor_ports(StubTransport())

    assert ports == HX6600_PORTS
    assert details["model_number"] == "HX6600"
    assert details["battery"] == 51
    assert details["firmware"] == "7.4.5"
    asked = {call.args for call in proto.get_props.await_args_list}
    assert asked == {
        (CONDOR_DEVICE_PRODUCT, "device"),
        (CONDOR_DEVICE_PRODUCT, "Battery"),
        ("0", "firmware"),
    }


async def test_a_handle_without_the_device_port_is_not_asked_for_it(hass) -> None:
    ports_without = {"1": ["Sonicare", "BrushHead"]}
    proto = _protocol_stub(ports_without)
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        ports, details = await _flow(hass)._async_read_condor_ports(StubTransport())

    assert ports == ports_without
    assert "model_number" not in details
    proto.get_props.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [TransportError("handshake timed out"), TimeoutError(), RuntimeError("boom")],
)
async def test_a_failed_session_is_never_fatal(hass, error) -> None:
    """Setup has to survive this — the port list is an improvement, not a
    prerequisite."""
    proto = _protocol_stub(HX6600_PORTS, connect_error=error)
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        ports, details = await _flow(hass)._async_read_condor_ports(StubTransport())

    assert ports is None
    assert details == {}


@pytest.mark.parametrize(
    ("error", "level"),
    [
        (TransportError("handshake timed out"), "INFO"),
        (TimeoutError(), "INFO"),
        (RuntimeError("boom"), "WARNING"),
    ],
)
async def test_an_expected_failure_is_not_logged_as_a_fault(
    hass, caplog, error, level
) -> None:
    """A handle that drops the link is ordinary; a TypeError is a bug. Both
    are survivable, and the log has to tell them apart."""
    import logging

    proto = _protocol_stub(HX6600_PORTS, connect_error=error)
    with caplog.at_level(logging.INFO), patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        await _flow(hass)._async_read_condor_ports(StubTransport())

    levels = {
        record.levelname
        for record in caplog.records
        if "Condor enumeration" in record.message
    }
    assert levels == {level}


async def test_the_session_is_torn_down_either_way(hass) -> None:
    proto = _protocol_stub(HX6600_PORTS, connect_error=TransportError("nope"))
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        await _flow(hass)._async_read_condor_ports(StubTransport())

    proto.disconnect.assert_awaited_once()


# --- What the dialog shows ---------------------------------------------------

def test_the_port_table_lists_only_ports_we_read_something_from() -> None:
    table = PhilipsSonicareConfigFlow._get_port_status_text(HX6600_PORTS)

    for served in ("Sonicare", "RoutineStatus", "SessionStorage", "Battery"):
        assert f"✅ {served}" in table
    for absent in ("BrushHead", "SensorData"):
        assert f"❌ {absent}" in table
    # Plumbing the integration never asks about stays out of the dialog.
    for noise in ("bleadvparams", "bleui", "echo", "sub", "time"):
        assert noise not in table


def test_the_identity_port_counts_as_served() -> None:
    assert "✅ device" in PhilipsSonicareConfigFlow._get_port_status_text(HX6600_PORTS)


def test_a_missing_identity_port_is_not_a_cross() -> None:
    """The HX742X has no device port; that is no missing feature."""
    from custom_components.philips_sonicare_ble.condor_adapter import known_ports
    from custom_components.philips_sonicare_ble.const import CONDOR_GATING_PORTS

    listed = (known_ports() | set(CONDOR_GATING_PORTS)) - {"device"}
    table = PhilipsSonicareConfigFlow._get_port_status_text({"1": sorted(listed)})

    assert "device" not in table
    assert "❌" not in table


def test_a_handle_with_everything_still_fills_both_columns() -> None:
    from custom_components.philips_sonicare_ble.condor_adapter import known_ports
    from custom_components.philips_sonicare_ble.const import CONDOR_GATING_PORTS

    listed = known_ports() | set(CONDOR_GATING_PORTS)
    table = PhilipsSonicareConfigFlow._get_port_status_text({"1": sorted(listed)})

    assert "❌" not in table
    assert table.count("<tr>") == (len(listed) + 1) // 2


@pytest.mark.parametrize(
    ("have_ports", "read_failed", "condor_note", "expected"),
    [
        (True, False, True, "error.caps_condor_ports"),
        (False, True, True, "error.caps_condor_unreadable"),
        (False, False, True, "error.caps_condor_note"),
        (False, False, False, None),
    ],
)
def test_the_legend_says_what_it_is_looking_at(
    have_ports, read_failed, condor_note, expected
) -> None:
    text = {
        "error.caps_condor_ports": "ports",
        "error.caps_condor_unreadable": "unreadable",
        "error.caps_condor_note": "classic",
    }

    note = PhilipsSonicareConfigFlow._caps_note(
        text, condor_note, have_ports, read_failed
    )

    assert note == (text[expected] if expected else "")


def test_every_legend_key_exists_in_both_languages() -> None:
    import json
    from pathlib import Path

    base = Path("custom_components/philips_sonicare_ble")
    keys = ("caps_condor_ports", "caps_condor_unreadable", "caps_condor_note")
    for name in ("../strings.json", "translations/de.json", "translations/en.json"):
        path = base / name if name.startswith("t") else base / "strings.json"
        errors = json.loads(path.read_text(encoding="utf-8"))["config"]["error"]
        for key in keys:
            assert errors.get(key), f"{path} is missing {key}"


# --- Naming the handle must not change how it is driven ----------------------

@pytest.mark.parametrize(
    "helper",
    [
        "supports_mode_write",
        "uses_routine_id_mode",
        "is_kids_model",
    ],
)
def test_the_type_number_does_not_change_model_keyed_behaviour(helper) -> None:
    """Reading `HX6600` in-band fills a field that was empty before, and that
    field steers the mode tables, the sector pacing and which characteristics
    are polled. None of it may move as a side effect of learning the name."""
    from custom_components.philips_sonicare_ble import const

    fn = getattr(const, helper)

    assert fn("") == fn("HX6600")


def test_the_type_number_sets_only_the_kids_mode_names_and_sectors() -> None:
    """What the name does change on an HX6600: its two modes and the four
    segments of its pacer. An entry without it gets both once the type
    number is read."""
    from custom_components.philips_sonicare_ble.const import (
        brushing_mode_for_model,
        sector_sequence,
        sector_step_seconds,
        supports_stored_sessions,
        uses_direct_session_read,
    )

    assert supports_stored_sessions("", set()) == supports_stored_sessions(
        "HX6600", set()
    )
    for value in range(4):
        assert brushing_mode_for_model("", value) == brushing_mode_for_model(
            "HX6600", value
        )
    assert not uses_direct_session_read("HX6600")
    for mode in ("gentle", "extra_gentle", None):
        assert sector_sequence("HX6600", mode) == [1, 2, 3, 4]
        assert sector_step_seconds("HX6600", mode, 120) == [30.0] * 4


# --- What the created entry carries ------------------------------------------

async def _run_capabilities_step(hass, fetched: dict) -> dict:
    """Drive the capability step to entry creation and return the entry data."""
    from custom_components.philips_sonicare_ble.const import (
        CONF_DEVICE_NAME,
        TRANSPORT_ESP_BRIDGE,
    )

    flow = _flow(hass)
    flow._fetched_data = fetched
    flow._transport_type = TRANSPORT_ESP_BRIDGE
    flow._esp_device_name = "sonicare-bridge"
    flow._address = "AA:BB:CC:DD:EE:FF"
    result = await flow.async_step_show_capabilities({CONF_DEVICE_NAME: "Bath"})
    return result["data"]


async def test_the_entry_starts_with_the_ports_already_learned(hass) -> None:
    """The whole point of reading them during setup: a fresh entry has the
    right entities from the first second and never needs the reload."""
    from custom_components.philips_sonicare_ble.const import (
        CONF_CONDOR_PORTS,
        SVC_CONDOR,
    )

    data = await _run_capabilities_step(
        hass,
        {
            "services": [SVC_CONDOR],
            "model": "HX6600",
            "condor_ports": HX6600_PORTS,
        },
    )

    assert data[CONF_CONDOR_PORTS] == {
        product: sorted(names) for product, names in HX6600_PORTS.items()
    }


async def test_an_unread_enumeration_leaves_the_entry_on_the_service_gate(
    hass,
) -> None:
    from custom_components.philips_sonicare_ble.const import (
        CONF_CONDOR_PORTS,
        SVC_CONDOR,
    )

    data = await _run_capabilities_step(
        hass,
        {
            "services": [SVC_CONDOR],
            "model": "HX6600",
            "condor_ports": None,
            "condor_read_failed": True,
        },
    )

    assert CONF_CONDOR_PORTS not in data


async def test_the_page_shows_ports_where_they_were_read(hass) -> None:
    """Pins the substitution itself, not just the renderer behind it."""
    from custom_components.philips_sonicare_ble.const import SVC_CONDOR

    flow = _flow(hass)
    flow._fetched_data = {
        "services": [SVC_CONDOR],
        "model": "HX6600",
        "condor_ports": HX6600_PORTS,
    }
    flow._transport_type = "esp_bridge"
    flow._esp_device_name = "sonicare-bridge"

    result = await flow.async_step_show_capabilities()

    services = result["description_placeholders"]["services"]
    assert "✅ Sonicare" in services and "❌ BrushHead" in services


async def test_the_page_falls_back_to_services_without_them(hass) -> None:
    from custom_components.philips_sonicare_ble.const import SVC_CONDOR

    flow = _flow(hass)
    flow._fetched_data = {
        "services": [SVC_CONDOR],
        "model": "HX6600",
        "condor_ports": None,
        "condor_read_failed": True,
    }
    flow._transport_type = "esp_bridge"
    flow._esp_device_name = "sonicare-bridge"

    result = await flow.async_step_show_capabilities()

    services = result["description_placeholders"]["services"]
    assert "Sonicare" not in services or "❌ BrushHead" not in services


# --- What a probe result gains from the enumeration --------------------------

async def test_the_enumeration_fills_ports_and_the_model(hass) -> None:
    """Shared by the bridge and direct-BLE probes, so both agree on what a
    Condor handle contributes."""
    result = {"services": [], "model": ""}
    proto = _protocol_stub(HX6600_PORTS, props=HX6600_ANSWERS)
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        await _flow(hass)._async_apply_condor_enumeration(result, StubTransport())

    assert result["condor_ports"] == HX6600_PORTS
    assert result["condor_read_failed"] is False
    assert result["model"] == "HX6600"


async def test_a_handle_that_answers_no_type_number_keeps_the_read_one(
    hass,
) -> None:
    """Device Information already gave a model on an HX742X; an enumeration
    that carries none must not blank it."""
    result = {"services": [], "model": "HX742X"}
    proto = _protocol_stub({"0": ["firmware"], "1": ["Sonicare"]})
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        await _flow(hass)._async_apply_condor_enumeration(result, StubTransport())

    assert result["model"] == "HX742X"
    assert result["condor_ports"] == {"0": ["firmware"], "1": ["Sonicare"]}


async def test_a_failed_enumeration_marks_itself_without_touching_the_model(
    hass,
) -> None:
    result = {"services": [], "model": "HX742X"}
    proto = _protocol_stub(HX6600_PORTS, connect_error=TransportError("nope"))
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        await _flow(hass)._async_apply_condor_enumeration(result, StubTransport())

    assert result["condor_ports"] is None
    assert result["condor_read_failed"] is True
    assert result["model"] == "HX742X"


# --- Filling the device-information table ------------------------------------

async def test_the_ports_fill_what_device_information_could_not(hass) -> None:
    """A handle with no 0x180A showed a table of dashes before this."""
    result = {"services": [], "model": "", "serial": None, "firmware": None,
              "battery": None}
    proto = _protocol_stub(HX6600_PORTS, props=HX6600_ANSWERS)
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        await _flow(hass)._async_apply_condor_enumeration(result, StubTransport())

    assert result["model"] == "HX6600"
    assert result["battery"] == 51
    assert result["firmware"] == "7.4.5"


async def test_device_information_stays_authoritative_where_it_answered(
    hass,
) -> None:
    """Only the type number overrides; the rest fills gaps."""
    result = {"services": [], "model": "HX742X", "serial": "01C04D3C69",
              "firmware": "1.8.20.0", "battery": 80}
    proto = _protocol_stub(HX6600_PORTS, props=HX6600_ANSWERS)
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        await _flow(hass)._async_apply_condor_enumeration(result, StubTransport())

    assert result["serial"] == "01C04D3C69"
    assert result["firmware"] == "1.8.20.0"
    assert result["battery"] == 80
    assert result["model"] == "HX6600"


async def test_a_serial_of_ascii_zeros_is_not_written_through(hass) -> None:
    """The handle answers that way when none was programmed; shown raw it
    reads as data rather than the absence of it."""
    result = {"services": [], "model": "", "serial": None}
    proto = _protocol_stub(HX6600_PORTS, props=HX6600_ANSWERS)
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        await _flow(hass)._async_apply_condor_enumeration(result, StubTransport())

    assert result["serial"] is None


async def test_a_battery_of_zero_still_counts_as_an_answer(hass) -> None:
    """`is None`, not truthiness — an empty handle answered."""
    result = {"services": [], "model": "", "battery": None}
    answers = dict(HX6600_ANSWERS)
    answers[("1", "Battery")] = {"BatteryPercent": 0}
    proto = _protocol_stub(HX6600_PORTS, props=answers)
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        await _flow(hass)._async_apply_condor_enumeration(result, StubTransport())

    assert result["battery"] == 0


async def test_the_identity_port_wins_over_the_firmware_name_in_the_flow(
    hass,
) -> None:
    """Both ports answer with a name; the loop order must not decide."""
    result = {"services": [], "model": ""}
    proto = _protocol_stub(HX6600_PORTS, props=HX6600_ANSWERS)
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        await _flow(hass)._async_apply_condor_enumeration(result, StubTransport())

    assert result["model"] == "HX6600"


async def test_one_unreadable_port_does_not_cost_the_enumeration(hass) -> None:
    proto = _protocol_stub(HX6600_PORTS, props=HX6600_ANSWERS)

    def _answer(prod, port, **kw):
        if port == "Battery":
            raise TransportError("timed out")
        return HX6600_ANSWERS.get((prod, port), {})

    proto.get_props.side_effect = _answer
    with patch(
        "custom_components.philips_sonicare_ble.condor_protocol.CondorProtocol",
        return_value=proto,
    ):
        ports, details = await _flow(hass)._async_read_condor_ports(StubTransport())

    assert ports == HX6600_PORTS
    assert details["model_number"] == "HX6600"
    assert "battery" not in details


async def test_the_heading_follows_what_the_table_shows(hass) -> None:
    """A port list under a "Detected Services" heading is a small lie."""
    from custom_components.philips_sonicare_ble.const import SVC_CONDOR

    flow = _flow(hass)
    flow._transport_type = "esp_bridge"
    flow._esp_device_name = "sonicare-bridge"

    flow._fetched_data = {
        "services": [SVC_CONDOR], "model": "HX6600", "condor_ports": HX6600_PORTS,
    }
    with_ports = await flow.async_step_show_capabilities()

    flow._fetched_data = {
        "services": [SVC_CONDOR], "model": "HX6600", "condor_ports": None,
    }
    without = await flow.async_step_show_capabilities()

    assert (
        with_ports["description_placeholders"]["caps_heading"]
        != without["description_placeholders"]["caps_heading"]
    )
    assert "Port" in with_ports["description_placeholders"]["caps_heading"]


def test_the_columns_stay_balanced() -> None:
    """Nine served ports and one gap used to make a nine-row table."""
    table = PhilipsSonicareConfigFlow._two_column_table(
        [f"✅ {n}" for n in "abcdefghi"], ["❌ j"]
    )

    assert table.count("<tr>") == 5
