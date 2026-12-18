"""Smoke tests for the repair issue on bridges built with a bond-losing ESP-IDF.

ESP-IDF 5.5.6 (ESPHome 2026.10.0) forgets a bond after the first reconnect
(espressif/esp-idf#19286). The bridge reports its IDF version in info
events; the coordinator raises one issue per ESP device while it is
affected and clears it once the bridge reports a different version.
"""

from types import SimpleNamespace

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)
from custom_components.philips_sonicare_ble.transport import EspBridgeTransport


@pytest.fixture
def calls(monkeypatch):
    seen = {"create": [], "delete": []}
    monkeypatch.setattr(
        ir, "async_create_issue",
        lambda hass, domain, issue_id, **kw: seen["create"].append((issue_id, kw)),
    )
    monkeypatch.setattr(
        ir, "async_delete_issue",
        lambda hass, domain, issue_id: seen["delete"].append(issue_id),
    )
    return seen


def _coordinator(idf_version, bond_keys_fix=False):
    transport = EspBridgeTransport.__new__(EspBridgeTransport)
    transport._idf_version = idf_version
    transport._bond_keys_fix = bond_keys_fix
    coord = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    coord.hass = None
    coord.transport = transport
    coord.address = "AA:BB:CC:DD:EE:FF"
    coord.entry = SimpleNamespace(data={"esp_device_name": "Atom-S3R"})
    return coord


@pytest.mark.parametrize(
    "idf", ["v5.5.6", "v5.5.6-dirty", "5.5.6", "v6.1.1", "v6.1.1-dirty"]
)
def test_affected_idf_raises_issue_per_esp_device(calls, idf) -> None:
    _coordinator(idf)._check_bridge_idf()
    assert calls["delete"] == []
    [(issue_id, kw)] = calls["create"]
    assert issue_id == "esp_bridge_idf_bond_loss_atom-s3r"
    assert kw["translation_key"] == "esp_bridge_idf_bond_loss"
    assert kw["translation_placeholders"] == {
        "esp_device": "Atom-S3R",
        "idf_version": idf,
    }


@pytest.mark.parametrize(
    "idf", ["v5.5.5", "v5.5.7", "v6.0.1", "v5.5.60", "v6.1.0", "v6.1.2", "v6.1.11"]
)
def test_other_idf_clears_issue(calls, idf) -> None:
    _coordinator(idf)._check_bridge_idf()
    assert calls["create"] == []
    assert calls["delete"] == ["esp_bridge_idf_bond_loss_atom-s3r"]


def test_unknown_idf_leaves_issue_alone(calls) -> None:
    # Firmware before 1.10.0 does not report the IDF version at all.
    _coordinator(None)._check_bridge_idf()
    assert calls == {"create": [], "delete": []}


@pytest.mark.parametrize("idf", ["v5.5.6", "v6.1.1"])
def test_esphome_workaround_clears_issue(calls, idf) -> None:
    # ESPHome 2026.11+ native builds link a workaround (esphome#22559); the
    # bridge then reports bond_keys_fix and the IDF version alone is no reason
    # to warn.
    _coordinator(idf, bond_keys_fix=True)._check_bridge_idf()
    assert calls["create"] == []
    assert calls["delete"] == ["esp_bridge_idf_bond_loss_atom-s3r"]


def _transport():
    return EspBridgeTransport.__new__(EspBridgeTransport)


def test_transport_reads_bond_keys_flag() -> None:
    transport = _transport()
    assert transport.bond_keys_fix is False
    assert transport._update_bond_keys_fix(
        {"idf_version": "v5.5.6", "bond_keys_fix": "true"}
    )
    assert transport.bond_keys_fix is True
    # Same value again: no change reported.
    assert not transport._update_bond_keys_fix(
        {"idf_version": "v5.5.6", "bond_keys_fix": "true"}
    )


def test_transport_flag_cleared_by_build_without_it() -> None:
    # Reflashed with a build that lacks the workaround (e.g. PlatformIO).
    transport = _transport()
    transport._bond_keys_fix = True
    assert transport._update_bond_keys_fix({"idf_version": "v5.5.6"})
    assert transport.bond_keys_fix is False


def test_transport_flag_ignores_events_without_build_info() -> None:
    transport = _transport()
    transport._bond_keys_fix = True
    assert not transport._update_bond_keys_fix({"uptime_s": "12"})
    assert transport.bond_keys_fix is True
