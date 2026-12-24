"""The brush head serial read on connect, and its follow-up reads.

A head put on while the brush sleeps sends no notification: nobody is
connected to receive it. The handle scans the head's tag when it wakes, and
the connect regularly reads before that scan is done, so the serial answers
with zeros. The serial is therefore read on every connect, and read again a
few seconds later when it came back as zeros.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble.const import (
    CHAR_BRUSHHEAD_LIFETIME_LIMIT,
    CHAR_BRUSHHEAD_SERIAL,
    CONF_ADDRESS,
    CONF_ESP_DEVICE_NAME,
    CONF_SERVICES,
    CONF_TRANSPORT_TYPE,
    DOMAIN,
    LIVE_READ_CHARS,
    SVC_BRUSHHEAD,
    TRANSPORT_ESP_BRIDGE,
)
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)

ADDRESS = "AA:BB:CC:DD:EE:FF"
RAW_VALID = bytes.fromhex("04A15C32F08011D0")
SERIAL_VALID = "04:A1:5C:32:F0:80:11:D0"
RAW_OTHER = bytes.fromhex("04A15C32F08011D1")
SERIAL_OTHER = "04:A1:5C:32:F0:80:11:D1"
RAW_ZERO = bytes(8)
LIMIT = (21600).to_bytes(2, "little")

SLEEP = "custom_components.philips_sonicare_ble.coordinator.asyncio.sleep"
_real_sleep = asyncio.sleep


def no_wait() -> AsyncMock:
    """Skip the waits, but still yield as a real sleep does.

    The task starts eagerly; without a real suspension it would finish
    before the setup stored it as the current probe.
    """
    async def _yield(delay: float) -> None:
        await _real_sleep(0)

    return AsyncMock(side_effect=_yield)


class StubTransport:
    is_connected = True
    disconnect_count = 0

    def has_characteristic(self, uuid):
        return True

    async def unsubscribe_all(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass


def make_coordinator(hass, services=(SVC_BRUSHHEAD,)) -> PhilipsSonicareCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ADDRESS: ADDRESS,
            CONF_TRANSPORT_TYPE: TRANSPORT_ESP_BRIDGE,
            CONF_ESP_DEVICE_NAME: "sonicare-bridge",
            CONF_SERVICES: list(services),
            "model": "HX9911",
        },
    )
    entry.add_to_hass(hass)
    coordinator = PhilipsSonicareCoordinator(hass, entry, StubTransport())
    coordinator.async_set_updated_data = MagicMock(
        side_effect=lambda data: setattr(coordinator, "data", data)
    )
    coordinator._read_brushhead_chars = AsyncMock(
        side_effect=lambda: setattr(coordinator, "_brushhead_read_pending", False)
    )
    return coordinator


async def run_probe(coordinator) -> None:
    """Run the follow-up reads as the setup starts them, as a task."""
    coordinator._brushhead_probe_active = True
    coordinator._start_brushhead_probe()
    coordinator._brushhead_probe_active = True
    await coordinator._brushhead_probe_task


def with_head(coordinator, serial=SERIAL_VALID) -> None:
    coordinator.data.update(
        brushhead_nfc_version=258,
        brushhead_date="260322 43M",
        brushhead_serial=serial,
        brushhead_lifetime_limit=21600,
        brushhead_lifetime_usage=7251,
        brushhead_wear_pct=33.6,
    )


# ---------------------------------------------------------------------------
# Which reads carry the serial
# ---------------------------------------------------------------------------


def test_serial_is_the_last_read_on_reconnect() -> None:
    assert LIVE_READ_CHARS[-1] == CHAR_BRUSHHEAD_SERIAL


def test_reconnect_reads_the_serial_with_a_head_service(hass) -> None:
    coordinator = make_coordinator(hass)
    assert coordinator._live_chars[-1] == CHAR_BRUSHHEAD_SERIAL


def test_handle_without_head_service_reads_no_serial(hass) -> None:
    coordinator = make_coordinator(hass, services=())
    assert CHAR_BRUSHHEAD_SERIAL not in coordinator._live_chars


# ---------------------------------------------------------------------------
# The read on connect
# ---------------------------------------------------------------------------


async def test_same_serial_on_connect_reads_nothing_more(hass) -> None:
    coordinator = make_coordinator(hass)
    with_head(coordinator)
    coordinator._start_brushhead_probe = MagicMock()
    coordinator._brushhead_probe_active = True

    coordinator._after_connect_serial_read(
        {CHAR_BRUSHHEAD_SERIAL: RAW_VALID, CHAR_BRUSHHEAD_LIFETIME_LIMIT: LIMIT},
        SERIAL_VALID,
        probe=True,
    )
    await hass.async_block_till_done()

    coordinator._read_brushhead_chars.assert_not_awaited()
    coordinator._start_brushhead_probe.assert_not_called()
    assert coordinator._brushhead_probe_active is False


async def test_same_serial_with_the_rest_of_the_head_missing_rereads(hass) -> None:
    """The first read after a start came while no head was on."""
    coordinator = make_coordinator(hass)
    with_head(coordinator)
    coordinator.data.update(brushhead_nfc_version=0, brushhead_date="")

    coordinator._after_connect_serial_read(
        {CHAR_BRUSHHEAD_SERIAL: RAW_VALID, CHAR_BRUSHHEAD_LIFETIME_LIMIT: LIMIT},
        SERIAL_VALID,
        probe=True,
    )
    await hass.async_block_till_done()

    coordinator._read_brushhead_chars.assert_awaited_once()


async def test_other_serial_on_connect_rereads_the_head(hass) -> None:
    """Head swapped while the brush slept: type, date and payload are stale."""
    coordinator = make_coordinator(hass)
    coordinator._start_brushhead_probe = MagicMock()

    coordinator._after_connect_serial_read(
        {CHAR_BRUSHHEAD_SERIAL: RAW_OTHER, CHAR_BRUSHHEAD_LIFETIME_LIMIT: LIMIT},
        SERIAL_VALID,
        probe=True,
    )
    await hass.async_block_till_done()

    coordinator._read_brushhead_chars.assert_awaited_once()
    coordinator._start_brushhead_probe.assert_not_called()


async def test_serial_with_limit_zero_rereads_the_head(hass) -> None:
    """The limit was read just before the scan was done."""
    coordinator = make_coordinator(hass)

    coordinator._after_connect_serial_read(
        {CHAR_BRUSHHEAD_SERIAL: RAW_VALID, CHAR_BRUSHHEAD_LIFETIME_LIMIT: b"\x00\x00"},
        SERIAL_VALID,
        probe=True,
    )
    await hass.async_block_till_done()

    coordinator._read_brushhead_chars.assert_awaited_once()


async def test_new_serial_with_reread_already_running_starts_none(hass) -> None:
    """Over the bridge the read answer reached the live callback first."""
    coordinator = make_coordinator(hass)
    coordinator._brushhead_read_pending = True

    coordinator._after_connect_serial_read(
        {CHAR_BRUSHHEAD_SERIAL: RAW_OTHER}, SERIAL_VALID, probe=True
    )
    await hass.async_block_till_done()

    coordinator._read_brushhead_chars.assert_not_awaited()


def test_zeros_on_connect_start_the_probe(hass) -> None:
    coordinator = make_coordinator(hass)
    started = []
    coordinator.entry.async_create_background_task = (
        lambda hass_, coro, name: started.append(name) or coro.close() or MagicMock(done=lambda: False)
    )

    coordinator._after_connect_serial_read(
        {CHAR_BRUSHHEAD_SERIAL: RAW_ZERO}, None, probe=True
    )

    assert started == ["philips_sonicare_brushhead_probe"]
    assert coordinator._brushhead_probe_active is True


def test_zeros_without_subscription_start_no_probe(hass) -> None:
    coordinator = make_coordinator(hass)
    coordinator._start_brushhead_probe = MagicMock()
    coordinator._brushhead_probe_active = True

    coordinator._after_connect_serial_read(
        {CHAR_BRUSHHEAD_SERIAL: RAW_ZERO}, None, probe=False
    )

    coordinator._start_brushhead_probe.assert_not_called()
    assert coordinator._brushhead_probe_active is False


def test_failed_read_on_connect_starts_the_probe(hass) -> None:
    """A slow link can drop the last reads of the batch, the serial among them."""
    coordinator = make_coordinator(hass)
    coordinator._start_brushhead_probe = MagicMock()

    coordinator._after_connect_serial_read(
        {CHAR_BRUSHHEAD_SERIAL: None}, None, probe=True
    )

    coordinator._start_brushhead_probe.assert_called_once()
    assert coordinator._brushhead_probe_active is True


# ---------------------------------------------------------------------------
# The follow-up reads
# ---------------------------------------------------------------------------


async def test_probe_finds_the_head_on_the_second_read(hass) -> None:
    coordinator = make_coordinator(hass)
    coordinator._brushhead_probe_active = True
    coordinator._protocol.read_chars = AsyncMock(
        side_effect=[{CHAR_BRUSHHEAD_SERIAL: RAW_ZERO}, {CHAR_BRUSHHEAD_SERIAL: RAW_VALID}]
    )

    with patch(SLEEP, no_wait()) as sleep:
        await run_probe(coordinator)
    await hass.async_block_till_done()

    assert [c.args[0] for c in sleep.await_args_list] == [5.0, 10.0]
    assert coordinator._protocol.read_chars.await_count == 2
    assert coordinator.data["brushhead_serial"] == SERIAL_VALID
    coordinator._read_brushhead_chars.assert_awaited_once()
    assert coordinator._brushhead_probe_active is False


async def test_probe_with_head_on_the_first_read_reads_once(hass) -> None:
    coordinator = make_coordinator(hass)
    coordinator._protocol.read_chars = AsyncMock(
        return_value={CHAR_BRUSHHEAD_SERIAL: RAW_VALID}
    )

    with patch(SLEEP, no_wait()):
        await run_probe(coordinator)
    await hass.async_block_till_done()

    assert coordinator._protocol.read_chars.await_count == 1
    coordinator._read_brushhead_chars.assert_awaited_once()


async def test_probe_zeros_twice_keep_a_held_head(hass) -> None:
    """A handle that did not scan on this wake must not lose its head."""
    coordinator = make_coordinator(hass)
    with_head(coordinator)
    coordinator._protocol.read_chars = AsyncMock(
        return_value={CHAR_BRUSHHEAD_SERIAL: RAW_ZERO}
    )

    with patch(SLEEP, no_wait()):
        await run_probe(coordinator)

    assert coordinator._protocol.read_chars.await_count == 2
    assert coordinator.data["brushhead_serial"] == SERIAL_VALID
    assert coordinator.data["brushhead_wear_pct"] == 33.6
    coordinator._read_brushhead_chars.assert_not_awaited()
    assert coordinator._brushhead_probe_active is False


async def test_failed_probe_reads_keep_the_head(hass) -> None:
    coordinator = make_coordinator(hass)
    with_head(coordinator)
    coordinator._protocol.read_chars = AsyncMock(
        return_value={CHAR_BRUSHHEAD_SERIAL: None}
    )

    with patch(SLEEP, no_wait()):
        await run_probe(coordinator)

    assert coordinator._protocol.read_chars.await_count == 2
    assert coordinator.data["brushhead_serial"] == SERIAL_VALID
    coordinator.async_set_updated_data.assert_not_called()
    assert coordinator._brushhead_probe_active is False


async def test_failed_first_read_still_finds_the_head_on_the_second(hass) -> None:
    """The first read can time out behind a session fetch on the bridge."""
    coordinator = make_coordinator(hass)
    coordinator._protocol.read_chars = AsyncMock(
        side_effect=[{CHAR_BRUSHHEAD_SERIAL: None}, {CHAR_BRUSHHEAD_SERIAL: RAW_VALID}]
    )

    with patch(SLEEP, no_wait()):
        await run_probe(coordinator)
    await hass.async_block_till_done()

    assert coordinator.data["brushhead_serial"] == SERIAL_VALID
    coordinator._read_brushhead_chars.assert_awaited_once()


async def test_probe_read_raising_ends_quietly(hass) -> None:
    coordinator = make_coordinator(hass)
    with_head(coordinator)
    coordinator._protocol.read_chars = AsyncMock(side_effect=RuntimeError("gone"))

    with patch(SLEEP, no_wait()):
        await run_probe(coordinator)

    assert coordinator._protocol.read_chars.await_count == 2
    assert coordinator.data["brushhead_serial"] == SERIAL_VALID
    assert coordinator._brushhead_probe_active is False


async def test_replaced_probe_leaves_the_new_flag_alone(hass) -> None:
    """An old probe ending late must not end the flag of the next setup."""
    coordinator = make_coordinator(hass)
    coordinator._protocol.read_chars = AsyncMock(
        return_value={CHAR_BRUSHHEAD_SERIAL: RAW_ZERO}
    )
    coordinator._start_brushhead_probe()
    old = coordinator._brushhead_probe_task
    # The next setup took over without cancelling the old probe.
    coordinator._brushhead_probe_task = None
    coordinator._brushhead_probe_active = True

    with patch(SLEEP, no_wait()):
        await old

    assert coordinator._brushhead_probe_active is True


async def test_probe_zeros_twice_on_a_bare_handle_publishes_nothing(hass) -> None:
    coordinator = make_coordinator(hass)
    coordinator._protocol.read_chars = AsyncMock(
        return_value={CHAR_BRUSHHEAD_SERIAL: RAW_ZERO}
    )

    with patch(SLEEP, no_wait()):
        await run_probe(coordinator)

    coordinator.async_set_updated_data.assert_not_called()


async def test_probe_stops_when_the_link_is_gone(hass) -> None:
    coordinator = make_coordinator(hass)
    coordinator.transport.is_connected = False
    coordinator._protocol.read_chars = AsyncMock()

    with patch(SLEEP, no_wait()):
        await run_probe(coordinator)

    coordinator._protocol.read_chars.assert_not_awaited()
    assert coordinator._brushhead_probe_active is False


async def test_probe_stops_when_a_notification_brought_the_head(hass) -> None:
    coordinator = make_coordinator(hass)
    coordinator._brushhead_read_pending = True
    coordinator._protocol.read_chars = AsyncMock()

    with patch(SLEEP, no_wait()):
        await run_probe(coordinator)

    coordinator._protocol.read_chars.assert_not_awaited()


async def test_probe_read_answer_through_the_bridge_rereads_once(hass) -> None:
    """The bridge hands the read answer to the live callback as well."""
    coordinator = make_coordinator(hass)
    coordinator._brushhead_probe_active = True
    live = coordinator._make_live_callback()
    coordinator._watch_timer = MagicMock()

    async def read_chars(uuids):
        live(CHAR_BRUSHHEAD_SERIAL, RAW_VALID)
        return {CHAR_BRUSHHEAD_SERIAL: RAW_VALID}

    coordinator._protocol.read_chars = read_chars
    # Keep the re-read the callback starts pending until the probe is done.
    coordinator._read_brushhead_chars = AsyncMock()

    with patch(SLEEP, no_wait()):
        await run_probe(coordinator)
    await hass.async_block_till_done()

    coordinator._read_brushhead_chars.assert_awaited_once()


# ---------------------------------------------------------------------------
# The live callback while the serial is being read after a connect
# ---------------------------------------------------------------------------


async def test_zeros_during_the_probe_do_not_clear_the_head(hass) -> None:
    coordinator = make_coordinator(hass)
    with_head(coordinator)
    coordinator._watch_timer = MagicMock()
    coordinator._brushhead_probe_active = True

    coordinator._make_live_callback()(CHAR_BRUSHHEAD_SERIAL, RAW_ZERO)
    await hass.async_block_till_done()

    assert coordinator.data["brushhead_serial"] == SERIAL_VALID
    coordinator._read_brushhead_chars.assert_not_awaited()


async def test_same_serial_during_the_probe_rereads_nothing(hass) -> None:
    coordinator = make_coordinator(hass)
    with_head(coordinator)
    coordinator._watch_timer = MagicMock()
    coordinator._brushhead_probe_active = True

    coordinator._make_live_callback()(CHAR_BRUSHHEAD_SERIAL, RAW_VALID)
    await hass.async_block_till_done()

    coordinator._read_brushhead_chars.assert_not_awaited()


async def test_new_serial_during_the_probe_rereads_the_head(hass) -> None:
    coordinator = make_coordinator(hass)
    with_head(coordinator)
    coordinator._watch_timer = MagicMock()
    coordinator._brushhead_probe_active = True

    coordinator._make_live_callback()(CHAR_BRUSHHEAD_SERIAL, RAW_OTHER)
    await hass.async_block_till_done()

    coordinator._read_brushhead_chars.assert_awaited_once()
    assert coordinator.data["brushhead_serial"] == SERIAL_OTHER


async def test_held_serial_after_a_limit_of_zero_ends_the_probe(hass) -> None:
    """The head went on while connected: its notification ends the wait."""
    coordinator = make_coordinator(hass)
    with_head(coordinator)
    coordinator.data["brushhead_lifetime_limit"] = 0  # read before the scan
    coordinator._watch_timer = MagicMock()
    coordinator._protocol.read_chars = AsyncMock(
        return_value={CHAR_BRUSHHEAD_SERIAL: RAW_ZERO}
    )
    coordinator._after_connect_serial_read(
        {CHAR_BRUSHHEAD_SERIAL: RAW_ZERO}, SERIAL_VALID, probe=True
    )
    task = coordinator._brushhead_probe_task

    coordinator._make_live_callback()(CHAR_BRUSHHEAD_SERIAL, RAW_VALID)
    await hass.async_block_till_done()
    await asyncio.sleep(0)

    coordinator._read_brushhead_chars.assert_awaited_once()
    assert task.cancelled() or task.done()
    assert coordinator._brushhead_probe_active is False
    coordinator._protocol.read_chars.assert_not_awaited()


async def test_zeros_after_the_probe_clear_the_head_again(hass) -> None:
    """Outside the probe, zeros keep meaning the head was taken off."""
    coordinator = make_coordinator(hass)
    with_head(coordinator)
    coordinator._watch_timer = MagicMock()

    coordinator._make_live_callback()(CHAR_BRUSHHEAD_SERIAL, RAW_ZERO)

    assert coordinator.data["brushhead_serial"] is None


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


async def test_cancel_stops_the_probe_and_clears_the_flag(hass) -> None:
    coordinator = make_coordinator(hass)
    coordinator._protocol.read_chars = AsyncMock()
    coordinator._after_connect_serial_read(
        {CHAR_BRUSHHEAD_SERIAL: RAW_ZERO}, None, probe=True
    )
    task = coordinator._brushhead_probe_task
    assert coordinator._brushhead_probe_active is True

    coordinator._cancel_brushhead_probe()
    await asyncio.sleep(0)

    assert task.cancelled() or task.done()
    assert coordinator._brushhead_probe_active is False
    assert coordinator._brushhead_probe_task is None
    coordinator._protocol.read_chars.assert_not_awaited()


async def test_shutdown_cancels_the_probe(hass) -> None:
    coordinator = make_coordinator(hass)
    coordinator._after_connect_serial_read(
        {CHAR_BRUSHHEAD_SERIAL: RAW_ZERO}, None, probe=True
    )
    task = coordinator._brushhead_probe_task

    await coordinator.async_shutdown()
    await asyncio.sleep(0)

    assert task.cancelled() or task.done()
