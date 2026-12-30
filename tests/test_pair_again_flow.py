"""Reconfigure: pair an entry's brush with its ESP bridge slot again (#55)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble.config_flow import (
    PhilipsSonicareConfigFlow,
)

IDENTITY = "24:E5:AA:92:32:F9"
OLD_BOND = "5E:6C:30:FC:02:CE"
NEW_BOND = "4A:11:22:33:44:55"


def _flow(info, transport="esp_bridge"):
    entry = SimpleNamespace(
        entry_id="abc", unique_id=IDENTITY,
        data={
            "transport_type": transport, "address": IDENTITY,
            "bond_address": OLD_BOND, "esp_device_name": "atom_lite",
            "esp_bridge_id": "slot",
        },
    )
    flow = PhilipsSonicareConfigFlow()
    flow.flow_id = "flow"
    flow.handler = "philips_sonicare_ble"
    flow.context = {"source": SOURCE_RECONFIGURE, "entry_id": "abc"}
    flow.hass = MagicMock()
    flow._get_reconfigure_entry = lambda: entry
    flow._probe_bridge_info = AsyncMock(return_value=info)
    flow.async_set_unique_id = AsyncMock()
    flow.entry = entry
    return flow


def _info(**extra):
    return {
        "version": "1.17.0", "mode": "standalone", "paired": "false",
        "pair_capable": "false", "identity_address": OLD_BOND, **extra,
    }


@pytest.mark.parametrize(("transport", "info", "reason"), [
    ("bleak", _info(), "pair_again_only_bridge"),
    ("esp_bridge", None, "pair_again_offline"),
    ("esp_bridge", _info(mode="external"), "pair_again_not_supported"),
    ("esp_bridge", _info(version="1.16.1"), "pair_again_outdated"),
])
async def test_not_possible(transport, info, reason) -> None:
    result = await _flow(info, transport).async_step_reconfigure()
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == reason


async def test_asks_before_removing_the_pairing() -> None:
    flow = _flow(_info())
    flow.async_step_reset_bridge = AsyncMock()
    result = await flow.async_step_reconfigure()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    flow.async_step_reset_bridge.assert_not_called()


@pytest.mark.parametrize("paired", ["true", "false"])
async def test_lost_and_unusable_pairing_both_lead_to_the_reset(paired) -> None:
    flow = _flow(_info(paired=paired))
    flow.async_step_reset_bridge = AsyncMock(return_value="reset")
    assert await flow.async_step_reconfigure({}) == "reset"
    flow.async_step_reset_bridge.assert_awaited_once_with({})


async def test_empty_slot_goes_straight_to_pairing() -> None:
    # An earlier attempt removed the pairing and was then closed.
    flow = _flow(_info(pair_capable="true", identity_address=""))
    result = await flow.async_step_reconfigure({})
    assert result["step_id"] == "request_pair"


async def test_same_brush_keeps_the_entry() -> None:
    flow = _flow(_info())
    flow._esp_device_name, flow._esp_bridge_id = "atom_lite", "slot"
    flow._pair_result = {
        "status": "pair_complete", "identity_address": NEW_BOND,
        "peer_identity": IDENTITY,
    }
    result = await flow.async_step_pair_finish()
    assert result["reason"] == "pair_again_done"
    [call] = flow.hass.config_entries.async_update_entry.call_args_list
    assert call.kwargs["data"] == {**flow.entry.data, "bond_address": NEW_BOND}
    flow.hass.config_entries.async_schedule_reload.assert_called_once_with("abc")


async def test_other_brush_is_undone() -> None:
    flow = _flow(_info())
    flow._esp_device_name, flow._esp_bridge_id = "atom_lite", "slot"
    flow._async_undo_pairing = MagicMock()
    flow._pair_result = {
        "status": "pair_complete", "identity_address": "24:E5:AA:00:00:01",
        "peer_identity": "24:E5:AA:00:00:01",
    }
    result = await flow.async_step_pair_finish()
    assert result["reason"] == "pair_again_other_brush"
    flow._async_undo_pairing.assert_called_once_with("atom_lite", "slot")
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.parametrize("taken", [False, True])
async def test_entry_that_never_learned_the_identity(taken) -> None:
    # Set up before bridge firmware 1.15.0: keyed by its old bond address.
    flow = _flow(_info())
    flow.entry.unique_id = OLD_BOND
    flow.entry.data = {**flow.entry.data, "address": OLD_BOND}
    del flow.entry.data["bond_address"]
    flow._esp_device_name, flow._esp_bridge_id = "atom_lite", "slot"
    flow._async_undo_pairing = MagicMock()
    others = [SimpleNamespace(unique_id=IDENTITY)] if taken else []
    flow._async_current_entries = lambda: [flow.entry, *others]
    flow._pair_result = {
        "status": "pair_complete", "identity_address": NEW_BOND,
        "peer_identity": IDENTITY,
    }
    result = await flow.async_step_pair_finish()
    update = flow.hass.config_entries.async_update_entry
    if taken:
        assert result["reason"] == "pair_again_other_brush"
        update.assert_not_called()
        return
    assert result["reason"] == "pair_again_done"
    # The reload moves the entry to the identity.
    data = update.call_args.kwargs["data"]
    assert data["pending_identity"] == IDENTITY
    assert data["bond_address"] == NEW_BOND


@pytest.mark.parametrize(("peer", "reason", "bond", "unpairs"), [
    (IDENTITY, "pair_again_done", NEW_BOND, 1),
    ("24:E5:AA:00:00:01", "pair_again_other_brush", OLD_BOND, 2),
])
async def test_whole_flow(
    hass, enable_custom_integrations, peer, reason, bond, unpairs
) -> None:
    """Through Home Assistant's flow manager, against a scripted bridge."""
    calls = []

    def later(delay, status, **data):
        hass.loop.call_later(
            delay, hass.bus.async_fire, "esphome.philips_sonicare_ble_status",
            {"status": status, "bridge_id": "slot", **data},
        )

    async def unpair(call):
        calls.append("unpair")
        later(0.02, "unpaired", mac="00:00:00:00:00:00", previous_mac=OLD_BOND)

    async def pair(call):
        if call.data["enabled"]:
            calls.append("pair")
            later(0.02, "pair_mode_started")
            later(0.1, "pair_complete", mac=NEW_BOND,
                  identity_address=NEW_BOND, peer_identity=peer)

    hass.services.async_register("esphome", "atom_lite_ble_unpair_slot", unpair)
    hass.services.async_register("esphome", "atom_lite_ble_pair_mode_slot", pair)
    entry = MockConfigEntry(
        domain="philips_sonicare_ble", unique_id=IDENTITY,
        data=_flow(None).entry.data,
    )
    entry.add_to_hass(hass)
    manager = hass.config_entries.flow
    with (
        patch("homeassistant.config_entries.async_process_deps_reqs"),
        patch.object(
            PhilipsSonicareConfigFlow, "_probe_bridge_info",
            AsyncMock(return_value=_info()),
        ),
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        result = await manager.async_init(
            "philips_sonicare_ble",
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
        )
        forms = []
        for _ in range(100):
            if result["type"] == FlowResultType.ABORT:
                break
            user_input = None
            if result["type"] == FlowResultType.FORM:
                forms.append(result["step_id"])
                user_input = {}
            else:
                await asyncio.sleep(0.02)
            result = await manager.async_configure(result["flow_id"], user_input)
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()
    assert result.get("reason") == reason
    assert forms == ["reconfigure", "request_pair"]
    assert calls == ["unpair", "pair", "unpair"][: unpairs + 1]
    assert entry.data["bond_address"] == bond
