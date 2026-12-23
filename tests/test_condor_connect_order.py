"""What a connect asks of a Condor handle, and in which order.

The handle answers a subscribe with the port's values. Subscribed first,
whether the brush runs is known two requests into the session, and nothing
that changes meanwhile is missed.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble.condor_link import STATUS_OK
from custom_components.philips_sonicare_ble.condor_protocol import CondorProtocol
from custom_components.philips_sonicare_ble.const import (
    CONF_ADDRESS,
    CONF_CONDOR_PORTS,
    CONF_SERVICES,
    DOMAIN,
    HANDLE_STATE_RUNNING,
    SVC_CONDOR,
)
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
)

from .test_condor_link import DictLink
from .test_condor_session_reset import FailingBridgeTransport

PRODUCTS = {
    "0": {"firmware": {"version": "1.0"}},
    "1": {
        "Sonicare": {"HandleState": 1},
        "RoutineStatus": {"Duration": 0},
        "SensorData": {"Sensors": 0},
        "SensorData.b": b"",
        "Battery": {"BatteryPercent": 74},
        "BrushHead": {"X": 1},
        "SessionStorage": {"LatestID": 106, "Count": 107},
        "device": {"name": "HX742X"},
    },
}
KNOWN = {prod: sorted(ports) for prod, ports in PRODUCTS.items()}


class Brush(DictLink):
    """Answers a subscribe with the values, as the handle does."""

    def __init__(self, *, answers=True) -> None:
        super().__init__({
            prod: {k: dict(v) if isinstance(v, dict) else v
                   for k, v in ports.items()}
            for prod, ports in PRODUCTS.items()})
        self.answers = answers
        # Called with (kind, port) once the answer to it is fixed.
        self.during = lambda kind, port: None

    async def get_props(self, product, port, timeout=5.0):
        self.calls.append(("get", product, port))
        props = dict(self.products[product][port])
        self.during("get", port)
        return STATUS_OK, props

    async def subscribe(self, product, port):
        self.calls.append(("sub", product, port))
        props = self.products[product][port]
        props = dict(props) if self.answers and isinstance(props, dict) else {}
        self.during("sub", port)
        return STATUS_OK, props

    def change(self, port, **props):
        self.products["1"][port].update(props)
        self.push("1", port, props)

    def order(self, *kinds):
        return [(k, p) for k, _prod, p, *_ in self.calls if k in kinds]


@pytest.fixture
async def brush(hass):
    made = []

    def make(*, known=True, answers=True, running=False):
        data = {CONF_ADDRESS: "AA:BB:CC:DD:EE:FF", CONF_SERVICES: [SVC_CONDOR],
                "model": "HX742X"}
        if known:
            data[CONF_CONDOR_PORTS] = KNOWN
        entry = MockConfigEntry(domain=DOMAIN, data=data)
        entry.add_to_hass(hass)
        link = Brush(answers=answers)
        if running:
            link.products["1"]["Sonicare"]["HandleState"] = HANDLE_STATE_RUNNING
        transport = MagicMock(is_connected=True)
        c = PhilipsSonicareCoordinator(hass, entry, transport)
        assert c._use_condor
        c._protocol = CondorProtocol(transport=None, link=link)
        c._scanner_needs_eager_smp = lambda: False
        c._start_backfill = MagicMock()
        c._set_handle_clock = AsyncMock()
        c._learn_condor_ports = MagicMock()
        c._subscribe_sensor_data = AsyncMock()
        c._unsubscribe_sensor_data = AsyncMock()
        c._start_counterfeit_timer = MagicMock()
        c.CONDOR_SETTLE_S = 0.01
        c.seen = []
        c.async_set_updated_data = MagicMock(side_effect=lambda data: (
            setattr(c, "data", data), c.seen.append(dict(data))))
        c.data["_connecting"] = True
        made.append(c)
        return c, link

    yield make
    for c in made:
        c._cancel_counterfeit_timer()


async def test_whether_it_runs_comes_with_the_first_two(brush):
    c, link = brush(running=True)
    asked = []

    def during(kind, port):
        if c.seen and not asked:
            asked.extend(link.order("sub", "get"))

    link.during = during
    assert await c._setup_condor_session() == 5
    assert asked[:2] == [("sub", "Sonicare"), ("sub", "RoutineStatus")]
    assert len(asked) == 3  # published before the third was answered
    assert c.seen[0]["brushing_state"] == "on"
    assert "_connecting" not in c.seen[0]


async def test_a_port_is_asked_for_once(brush):
    c, link = brush()
    await c._setup_condor_session()
    assert {p for _k, p in link.order("get")} == {
        "firmware", "SensorData", "device"}
    assert c.data["battery"] == 74
    assert c.data["latest_session_id"] == 106


async def test_a_handle_answering_without_values_is_read(brush):
    c, link = brush(answers=False, running=True)
    await c._setup_condor_session()
    assert {"Sonicare", "RoutineStatus", "Battery", "SessionStorage"} <= {
        p for _k, p in link.order("get")}
    assert c.data["brushing_state"] == "on"
    assert c.data["battery"] == 74


async def test_ports_not_known_yet_are_read_first(brush):
    c, link = brush(known=False)
    await c._setup_condor_session()
    first_sub = next(i for i, call in enumerate(link.calls) if call[0] == "sub")
    assert all(call[0] == "sub" for call in link.calls[first_sub:])
    assert c.data["battery"] == 74


@pytest.mark.parametrize("known", [True, False])
async def test_a_start_between_read_and_subscribe_is_not_missed(brush, known):
    c, link = brush(known=known)

    def during(kind, port):
        if port == ("device" if not known else "BrushHead"):
            link.during = lambda *_: None
            link.change("Sonicare", HandleState=HANDLE_STATE_RUNNING)

    link.during = during
    await c._setup_condor_session()
    assert c.data["brushing_state"] == "on"


@pytest.mark.parametrize(("answers", "kind"), [(True, "sub"), (False, "get")])
async def test_an_answer_overtaken_by_a_report_does_not_win(brush, answers, kind):
    c, link = brush(answers=answers)

    def during(k, port):
        if (k, port) == (kind, "Battery"):
            link.during = lambda *_: None
            link.change("Battery", BatteryPercent=73)

    link.during = during
    await c._setup_condor_session()
    assert c.data["battery"] == 73


async def test_a_session_over_during_the_setup_is_fetched_after_it(brush):
    c, link = brush(running=True)
    c._set_deferred_clock = AsyncMock()

    def during(kind, port):
        if port == "SessionStorage":
            link.during = lambda *_: None
            link.change("Sonicare", HandleState=1)
            link.change("SessionStorage", LatestID=107)

    link.during = during
    c._set_handle_clock = AsyncMock(
        side_effect=lambda: c._start_backfill.assert_not_called())
    await c._setup_condor_session()
    c._start_backfill.assert_not_called()  # the handle is left a moment
    await asyncio.sleep(0.05)
    c._start_backfill.assert_called_once()
    assert c.data["latest_session_id"] == 107


async def test_what_was_filed_before_the_connect_is_not_filed_while_connected(brush):
    c, link = brush()

    def during(kind, port):
        if port == "device":
            link.during = lambda *_: None
            link.change("SessionStorage", LatestID=107)

    link.during = during
    c.data["latest_session_id"] = 90
    await c._setup_condor_session()
    assert not c._filed_while_connected(106)
    assert c._filed_while_connected(107)


async def test_the_counterfeit_countdown_waits_for_the_head(brush):
    c, link = brush(running=True)
    link.during = lambda kind, port: c._start_counterfeit_timer.assert_not_called()
    await c._setup_condor_session()
    c._start_counterfeit_timer.assert_called_once()


async def test_the_next_link_asks_again(brush):
    c, link = brush()
    await c._setup_condor_session()
    c._protocol.invalidate_session()
    link.products["1"]["Battery"]["BatteryPercent"] = 60
    link.answers = False
    await c._setup_condor_session()
    assert c.data["battery"] == 60


@pytest.mark.parametrize("how", ["reboot", "reconnect"])
async def test_nothing_is_taken_back_from_a_link_that_is_gone(
        hass, brush, monkeypatch, how):
    """The bridge is back with a new link: the old subscriptions went with
    the old one, and the handle answers none of the unsubscribes."""
    from custom_components.philips_sonicare_ble import coordinator as module

    monkeypatch.setattr(module, "EspBridgeTransport", FailingBridgeTransport)
    c, link = brush()
    c.transport = FailingBridgeTransport()
    c.transport.acknowledge_resubscribe = lambda: setattr(
        c.transport, "needs_resubscribe", False)
    c._is_esp_bridge = False
    c._is_gateway = True
    task = hass.async_create_task(c._start_live_monitoring())
    try:
        async with asyncio.timeout(2):
            while not c._live_setup_done:
                await asyncio.sleep(0.001)
            setups = len(link.order("sub"))
            if how == "reboot":
                c.transport.needs_resubscribe = True
            else:
                c.transport.disconnect_count += 1
            c._wake_event.set()
            while len(link.order("sub")) < 2 * setups or not c._live_setup_done:
                await asyncio.sleep(0.001)
                c._wake_event.set()
        assert link.order("unsub") == []
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("before, running, streams", [
    ("on", True, 1),    # the link was lost during the session
    ("off", True, 1),   # started while nobody was connected
    ("on", False, 0),   # ended while nobody was connected
    ("off", False, 0),
])
async def test_the_sensors_report_again_on_a_new_link(
        hass, brush, known, before, running, streams):
    c, link = brush(running=running, known=known)
    del c._subscribe_sensor_data, c._unsubscribe_sensor_data
    c._start_session_end_task = MagicMock()
    c._after_condor_stop = MagicMock()
    c.data["brushing_state"] = before
    assert await c._setup_condor_session() == 5
    await hass.async_block_till_done()
    assert link.order("sub").count(("sub", "SensorData.b")) == streams
    assert c._sensor_subscribed is bool(streams)
