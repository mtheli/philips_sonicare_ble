"""Classic toothbrushes that need a bond, over a stock Bluetooth proxy (#64).

The brush refuses reads with "insufficient encryption" (0x0F). A stock proxy
starts no pairing on that, so it has to be asked for.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from bleak.exc import BleakError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble import config_flow as cf
from custom_components.philips_sonicare_ble import coordinator as coord_mod
from custom_components.philips_sonicare_ble.const import (
    CHAR_BATTERY_LEVEL,
    CONF_ADDRESS,
    CONF_SERVICES,
    CONF_TRANSPORT_TYPE,
    DOMAIN,
    TRANSPORT_BLEAK,
)
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)
from custom_components.philips_sonicare_ble.exceptions import (
    NotPairedException,
    ProxyEncryptionError,
    TransportError,
)

ADDRESS = "24:E5:AA:00:00:64"
ENC = "Bluetooth GATT Error address=X handle=61 error=15 description=Insufficient encryption"
AUTH = "Bluetooth GATT Error address=X handle=61 error=5 description=Insufficient authentication"


class Link:
    """A protected brush: every read is refused until the link is encrypted."""

    def __init__(self, refusal: str = ENC, *, lazy: bool = False, pair_error=None):
        self.is_connected = True
        self.encrypted = False
        self.refusal = refusal
        self.lazy = lazy
        self.pair_error = pair_error
        self.pairs = 0
        self._error: str | None = None

    async def pair(self, timeout=None):
        self.pairs += 1
        if self.pair_error:
            raise self.pair_error
        self.encrypted = True

    async def read_gatt_char(self, char_uuid):
        if self.encrypted:
            return b"\x2a"
        self.encrypted = self.lazy
        raise BleakError(self.refusal)

    async def read_char(self, char_uuid):
        try:
            return await self.read_gatt_char(char_uuid)
        except BleakError as err:
            self._error = str(err)
            return None

    def pop_read_error(self, char_uuid):
        err, self._error = self._error, None
        return err

    def set_disconnect_callback(self, cb) -> None:
        pass


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    """Collapse the sleeps; the loop clock runs on by what they would take."""
    clock = SimpleNamespace(now=0.0)

    async def _sleep(delay, *args):
        clock.now += delay

    class _Asyncio:
        sleep = staticmethod(_sleep)

        @staticmethod
        def get_running_loop():
            return SimpleNamespace(time=lambda: clock.now)

        def __getattr__(self, name):
            return getattr(asyncio, name)

    fake = _Asyncio()
    monkeypatch.setattr(cf, "asyncio", fake)
    monkeypatch.setattr(coord_mod, "asyncio", fake)


def _flow(monkeypatch, *, local: bool = False):
    monkeypatch.setattr(cf, "is_local_bluez_connection", lambda client: local)
    return cf.PhilipsSonicareConfigFlow()


async def test_setup_pairs_on_insufficient_encryption(monkeypatch) -> None:
    link = Link()
    flow = _flow(monkeypatch)
    assert await flow._read_with_auth_retry(link, CHAR_BATTERY_LEVEL) == b"\x2a"
    assert link.pairs == 1
    assert flow._probe_needed_encryption is True


async def test_setup_leaves_lazy_pairing_to_the_proxy(monkeypatch) -> None:
    link = Link(AUTH, lazy=True)
    assert await _flow(monkeypatch)._read_with_auth_retry(link, CHAR_BATTERY_LEVEL)
    assert link.pairs == 0


async def test_setup_pairs_when_lazy_pairing_never_came(monkeypatch) -> None:
    link = Link(AUTH)
    assert await _flow(monkeypatch)._read_with_auth_retry(link, CHAR_BATTERY_LEVEL)
    assert link.pairs == 1


async def test_setup_failed_pairing_asks_for_pairing(monkeypatch) -> None:
    link = Link(pair_error=RuntimeError("Pairing failed due to error: 82"))
    with pytest.raises(NotPairedException):
        await _flow(monkeypatch)._read_with_auth_retry(link, CHAR_BATTERY_LEVEL)


async def test_setup_on_the_local_adapter_never_pairs_here(monkeypatch) -> None:
    link = Link()
    with pytest.raises(BleakError):
        await _flow(monkeypatch, local=True)._read_with_auth_retry(
            link, CHAR_BATTERY_LEVEL
        )
    assert link.pairs == 0


def _coordinator(hass, link) -> PhilipsSonicareCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ADDRESS: ADDRESS,
            CONF_TRANSPORT_TYPE: TRANSPORT_BLEAK,
            CONF_SERVICES: [],
            "model": "HX962X",
        },
    )
    entry.add_to_hass(hass)
    coordinator = PhilipsSonicareCoordinator(hass, entry, link)
    assert not coordinator._use_condor
    coordinator._last_adapter_type = "stock_proxy"
    return coordinator


@pytest.mark.parametrize(
    ("link", "pairs"),
    [
        (Link(), 1),
        (Link(AUTH, lazy=True), 0),
        (Link(AUTH), 1),
    ],
)
async def test_connect_encrypts_when_the_proxy_does_not(hass, link, pairs) -> None:
    await _coordinator(hass, link)._eager_smp_probe()
    assert link.pairs == pairs
    assert link.encrypted


async def test_open_brush_is_not_asked_to_bond(hass) -> None:
    link = Link()
    link.encrypted = True
    await _coordinator(hass, link)._eager_smp_probe()
    assert link.pairs == 0


async def test_unrelated_read_error_does_not_pair(hass) -> None:
    link = Link("Bluetooth GATT Error handle=61 error=133 description=x")
    await _coordinator(hass, link)._eager_smp_probe()
    assert link.pairs == 0


async def test_refused_pairing_counts_for_the_repair_issue(hass) -> None:
    link = Link(pair_error=ProxyEncryptionError("Pairing failed"))
    coordinator = _coordinator(hass, link)
    with pytest.raises(ProxyEncryptionError) as info:
        await coordinator._eager_smp_probe()
    assert coordinator._is_proxy_encryption_error(info.value)


async def test_proxy_without_pairing_goes_on_as_before(hass) -> None:
    link = Link(pair_error=TransportError("does not support pairing"))
    await _coordinator(hass, link)._eager_smp_probe()
    assert link.pairs == 1
