"""Tests for the brush-head wear derivation in ``_apply_parsed``.

A bare handle answers the lifetime characteristics with zeros and an
all-zero serial, which must not be mistaken for a brand-new head at 0 %
wear — only a valid (non-zero) serial proves a head is attached. The
serial's byte length varies per model (7 or 8 bytes), so the validity
check has to be pattern-based rather than compare a fixed string.
"""

from __future__ import annotations

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble.const import (
    CONF_ADDRESS,
    CONF_ESP_DEVICE_NAME,
    CONF_SERVICES,
    CONF_TRANSPORT_TYPE,
    DOMAIN,
    TRANSPORT_ESP_BRIDGE,
)
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)

ADDRESS = "AA:BB:CC:DD:EE:FF"
SERIAL_VALID = "04:A1:5C:32:F0:80:11:D0"
SERIAL_ZERO_8 = "00:00:00:00:00:00:00:00"
SERIAL_ZERO_7 = "00:00:00:00:00:00:00"


class StubTransport:
    """Just enough transport for coordinator construction."""

    is_connected = False
    disconnect_count = 0


def make_coordinator(hass) -> PhilipsSonicareCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ADDRESS: ADDRESS,
            CONF_TRANSPORT_TYPE: TRANSPORT_ESP_BRIDGE,
            CONF_ESP_DEVICE_NAME: "sonicare-bridge",
            CONF_SERVICES: [],
            "model": "HX9996",
        },
    )
    entry.add_to_hass(hass)
    return PhilipsSonicareCoordinator(hass, entry, StubTransport())


def test_bare_handle_reports_no_wear(hass) -> None:
    """No head attached: zeros all around must not become 0 % wear."""
    coordinator = make_coordinator(hass)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_serial": SERIAL_ZERO_8,
            "brushhead_lifetime_limit": 0,
            "brushhead_lifetime_usage": 0,
        }
    )

    assert new_data["brushhead_wear_pct"] is None


def test_bare_handle_short_serial_reports_no_wear(hass) -> None:
    """Models with a 7-byte serial must be caught by the same check."""
    coordinator = make_coordinator(hass)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_serial": SERIAL_ZERO_7,
            "brushhead_lifetime_limit": 0,
            "brushhead_lifetime_usage": 0,
        }
    )

    assert new_data["brushhead_wear_pct"] is None


def test_brand_new_head_reports_zero_wear(hass) -> None:
    """A real head with usage 0 is a brand-new head at 0 % (issue #12)."""
    coordinator = make_coordinator(hass)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_serial": SERIAL_VALID,
            "brushhead_lifetime_limit": 226800,
            "brushhead_lifetime_usage": 0,
        }
    )

    assert new_data["brushhead_wear_pct"] == 0.0


def test_brand_new_head_without_limit_reports_zero_wear(hass) -> None:
    """Bridge timing can deliver usage before limit; the serial decides."""
    coordinator = make_coordinator(hass)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_serial": SERIAL_VALID,
            "brushhead_lifetime_usage": 0,
        }
    )

    assert new_data["brushhead_wear_pct"] == 0.0


def test_used_head_reports_percentage(hass) -> None:
    coordinator = make_coordinator(hass)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_serial": SERIAL_VALID,
            "brushhead_lifetime_limit": 226800,
            "brushhead_lifetime_usage": 56700,
        }
    )

    assert new_data["brushhead_wear_pct"] == 25.0
    # No routine length known yet: 120 s default → (226800-56700)/120
    assert new_data["brushhead_sessions_left"] == 1417


def test_sessions_left_uses_handle_routine_length(hass) -> None:
    coordinator = make_coordinator(hass)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_serial": SERIAL_VALID,
            "brushhead_lifetime_limit": 43200,
            "brushhead_lifetime_usage": 21600,
            "routine_length": 180,
        }
    )

    assert new_data["brushhead_sessions_left"] == 120


def test_sessions_left_never_negative(hass) -> None:
    """An overused head (usage past the limit) reports 0, not a negative."""
    coordinator = make_coordinator(hass)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_serial": SERIAL_VALID,
            "brushhead_lifetime_limit": 43200,
            "brushhead_lifetime_usage": 50000,
        }
    )

    assert new_data["brushhead_sessions_left"] == 0


def test_bare_handle_reports_no_sessions(hass) -> None:
    coordinator = make_coordinator(hass)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_serial": SERIAL_ZERO_8,
            "brushhead_lifetime_limit": 0,
            "brushhead_lifetime_usage": 0,
        }
    )

    assert new_data["brushhead_sessions_left"] is None


def test_bare_handle_type_zero_is_not_adaptive_clean(hass) -> None:
    """The type char reads 0x00 on a bare handle — 0 is also the Clean family."""
    coordinator = make_coordinator(hass)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_serial": SERIAL_ZERO_8,
            "brushhead_type": "adaptive_clean",
            "brushhead_lifetime_limit": 0,
            "brushhead_lifetime_usage": 0,
        }
    )

    assert new_data["brushhead_type"] is None


def test_real_adaptive_clean_head_keeps_type(hass) -> None:
    coordinator = make_coordinator(hass)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_serial": SERIAL_VALID,
            "brushhead_type": "adaptive_clean",
            "brushhead_lifetime_limit": 226800,
            "brushhead_lifetime_usage": 0,
        }
    )

    assert new_data["brushhead_type"] == "adaptive_clean"


def test_other_type_codes_survive_missing_serial(hass) -> None:
    """Only the ambiguous zero code is gated on the serial."""
    coordinator = make_coordinator(hass)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_serial": SERIAL_ZERO_8,
            "brushhead_type": "non_rfid",
        }
    )

    assert new_data["brushhead_type"] == "non_rfid"


def test_usage_zero_after_head_removal_stays_cleared(hass) -> None:
    """After removal the serial is cleared; later zero reads change nothing."""
    coordinator = make_coordinator(hass)
    coordinator.data.update(
        {
            "brushhead_serial": SERIAL_VALID,
            "brushhead_lifetime_limit": 226800,
            "brushhead_lifetime_usage": 56700,
            "brushhead_wear_pct": 25.0,
        }
    )
    coordinator._clear_brushhead_data()

    new_data = coordinator._apply_parsed({"brushhead_lifetime_usage": 0})

    assert new_data["brushhead_wear_pct"] is None


# ---------------------------------------------------------------------------
# Head taken off: a handle can repeat the old serial right after reporting the
# head removed, and the re-read that triggers then answers with zeros.
# ---------------------------------------------------------------------------

from unittest.mock import AsyncMock, MagicMock, patch  # noqa: E402

from custom_components.philips_sonicare_ble.const import (  # noqa: E402
    CHAR_BRUSHHEAD_LIFETIME_LIMIT,
    CHAR_BRUSHHEAD_LIFETIME_USAGE,
    CHAR_BRUSHHEAD_SERIAL,
    CHAR_BRUSHHEAD_TYPE,
)

HEAD = {
    "brushhead_serial": SERIAL_VALID,
    "brushhead_lifetime_limit": 21600,
    "brushhead_lifetime_usage": 7251,
    "brushhead_wear_pct": 33.6,
    "brushhead_sessions_left": 119,
    "brushhead_type": "adaptive_clean",
}
ZEROS = {
    CHAR_BRUSHHEAD_LIFETIME_LIMIT: b"\x00\x00",
    CHAR_BRUSHHEAD_LIFETIME_USAGE: b"\x00\x00",
    CHAR_BRUSHHEAD_TYPE: b"\x00",
}
REAL = {
    CHAR_BRUSHHEAD_LIFETIME_LIMIT: (21600).to_bytes(2, "little"),
    CHAR_BRUSHHEAD_LIFETIME_USAGE: (7251).to_bytes(2, "little"),
    CHAR_BRUSHHEAD_TYPE: b"\x00",
}


def test_limit_zero_with_stale_serial_reports_no_wear_and_no_type(hass) -> None:
    """Zeros read while the old serial is still held are a bare handle."""
    coordinator = make_coordinator(hass)
    coordinator.data.update(HEAD)

    new_data = coordinator._apply_parsed(
        {
            "brushhead_lifetime_limit": 0,
            "brushhead_lifetime_usage": 0,
            "brushhead_type": "adaptive_clean",
        }
    )

    assert new_data["brushhead_wear_pct"] is None
    assert new_data["brushhead_sessions_left"] is None
    assert new_data["brushhead_type"] is None


def test_removal_notification_is_published(hass) -> None:
    """The cleared head must reach the entities, not only self.data."""
    from datetime import datetime, timezone

    coordinator = make_coordinator(hass)
    # Seen a moment ago, as on a live connection: no heartbeat publish.
    coordinator.data.update(HEAD, last_seen=datetime.now(timezone.utc))
    published = []
    coordinator.async_set_updated_data = lambda data: published.append(dict(data))
    coordinator._watch_timer = MagicMock()

    coordinator._make_live_callback()(CHAR_BRUSHHEAD_SERIAL, bytes(7))

    assert len(published) == 1
    assert published[0]["brushhead_serial"] is None
    assert published[0]["brushhead_wear_pct"] is None


async def test_reread_with_zeros_twice_clears_the_head(hass) -> None:
    """Old serial repeated after removal: two zero reads mean no head."""
    coordinator = make_coordinator(hass)
    coordinator.data.update(HEAD)
    coordinator.transport.is_connected = True
    coordinator._protocol.read_chars = AsyncMock(side_effect=[ZEROS, ZEROS])
    published = []
    coordinator.async_set_updated_data = lambda data: published.append(dict(data))
    coordinator._brushhead_read_pending = True

    with patch("custom_components.philips_sonicare_ble.coordinator.asyncio.sleep", AsyncMock()):
        await coordinator._read_brushhead_chars()

    assert coordinator._protocol.read_chars.await_count == 2
    assert published[-1]["brushhead_serial"] is None
    assert published[-1]["brushhead_wear_pct"] is None
    assert published[-1]["brushhead_type"] is None
    assert coordinator._brushhead_read_pending is False


async def test_early_reread_is_repeated_and_keeps_the_head(hass) -> None:
    """A read before the tag scan answers zeros; the second one has the head."""
    coordinator = make_coordinator(hass)
    coordinator.data.update(HEAD)
    coordinator.transport.is_connected = True
    coordinator._protocol.read_chars = AsyncMock(side_effect=[ZEROS, REAL])
    published = []
    coordinator.async_set_updated_data = lambda data: published.append(dict(data))
    coordinator._brushhead_read_pending = True

    with patch("custom_components.philips_sonicare_ble.coordinator.asyncio.sleep", AsyncMock()):
        await coordinator._read_brushhead_chars()

    assert coordinator._protocol.read_chars.await_count == 2
    assert published[-1]["brushhead_serial"] == SERIAL_VALID
    assert published[-1]["brushhead_lifetime_limit"] == 21600
    assert published[-1]["brushhead_wear_pct"] == 33.6


async def test_reread_with_a_head_reads_once(hass) -> None:
    coordinator = make_coordinator(hass)
    coordinator.data.update(HEAD)
    coordinator.transport.is_connected = True
    coordinator._protocol.read_chars = AsyncMock(side_effect=[REAL])
    coordinator.async_set_updated_data = MagicMock()
    coordinator._brushhead_read_pending = True

    with patch("custom_components.philips_sonicare_ble.coordinator.asyncio.sleep", AsyncMock()):
        await coordinator._read_brushhead_chars()

    assert coordinator._protocol.read_chars.await_count == 1
