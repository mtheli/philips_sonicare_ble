"""Condor entity creation follows the ports a handle enumerates.

The service UUID says only that a handle speaks Condor, not which ports it
serves. An HX742X enumerates ``BrushHead`` and ``SensorData``; the HX6600 from
Issue #33 enumerates neither, yet was given ten entities that could never be
populated. These tests pin both directions against the two captured port maps,
plus the rules that decide when a learned set is written back.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, flush_store

from custom_components.philips_sonicare_ble import binary_sensor, sensor
from custom_components.philips_sonicare_ble.condor_link import CondorLink
from custom_components.philips_sonicare_ble.const import (
    CONDOR_PORT_BRUSHHEAD,
    CONDOR_PORT_SENSORDATA,
    CONDOR_PORT_SESSIONSTORAGE,
    CONF_ADDRESS,
    CONF_CONDOR_PORTS,
    CONF_DEVICE_NAME,
    CONF_ESP_DEVICE_NAME,
    CONF_SERVICES,
    CONF_TRANSPORT_TYPE,
    DOMAIN,
    SVC_BRUSHHEAD,
    SVC_CONDOR,
    TRANSPORT_ESP_BRIDGE,
    condor_serves_port,
    learned_condor_ports,
)
from custom_components.philips_sonicare_ble.coordinator import (
    PhilipsSonicareCoordinator,
    _condor_gate_signature,
    _condor_ports_shrink,
)

ADDRESS = "AA:BB:CC:DD:EE:FF"

HX742X_PORTS = {
    "0": ["firmware"],
    "1": [
        "Sonicare", "RoutineStatus", "SensorData", "SensorData.b", "BrushHead",
        "SessionStorage", "SessionStorage.b", "Diagnostics", "Extended", "Battery",
    ],
}
HX6600_PORTS = {
    "0": ["sub", "echo", "echo.b", "time", "firmware"],
    "1": [
        "Sonicare", "RoutineStatus", "SessionStorage", "SessionStorage.b",
        "Battery", "device", "bleui", "bleadvparams", "bledis", "firmware",
        "CNfirmware",
    ],
}


class StubTransport:
    """Just enough transport for coordinator construction."""

    is_connected = False
    disconnect_count = 0


def make_entry(hass, ports: dict | None = None, model: str = "HX742X"):
    data = {
        CONF_ADDRESS: ADDRESS,
        CONF_TRANSPORT_TYPE: TRANSPORT_ESP_BRIDGE,
        CONF_ESP_DEVICE_NAME: "sonicare-bridge",
        CONF_DEVICE_NAME: "Sonicare",
        CONF_SERVICES: [SVC_CONDOR],
        "model": model,
    }
    if ports is not None:
        data[CONF_CONDOR_PORTS] = ports
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    return entry


async def setup_platform(hass, entry, platform) -> set[str]:
    """Set up one platform and return the unique-id suffixes it created."""
    coordinator = PhilipsSonicareCoordinator(hass, entry, StubTransport())
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"coordinator": coordinator}
    added: list = []
    await platform.async_setup_entry(hass, entry, lambda new, *_: added.extend(new))
    prefix = f"{ADDRESS}_"
    return {
        e.unique_id[len(prefix):]
        for e in added
        if e.unique_id and e.unique_id.startswith(prefix)
    }


# --- The captured port maps are what the fixtures actually contain ----------

def _ports_of(snapshot: dict) -> dict[str, list[str]]:
    return {
        prod: list(body.get("ports", {}))
        for prod, body in snapshot.get("condor", {}).items()
    }


def test_fixture_port_maps_match_the_constants(condor_hx742x, condor_hx6600) -> None:
    """The maps these tests gate on come from the real captures."""
    assert _ports_of(condor_hx742x) == HX742X_PORTS
    assert _ports_of(condor_hx6600) == HX6600_PORTS


def test_hx6600_serves_neither_brushhead_nor_sensordata(condor_hx6600) -> None:
    device = set(_ports_of(condor_hx6600)["1"])
    assert CONDOR_PORT_BRUSHHEAD not in device
    assert CONDOR_PORT_SENSORDATA not in device
    # ...but it does serve the one the integration never asked about.
    assert CONDOR_PORT_SESSIONSTORAGE in device


# --- The gate helpers -------------------------------------------------------

def test_unlearned_ports_fall_back_to_the_default() -> None:
    """None means "never connected", not "serves nothing"."""
    assert learned_condor_ports({}) is None
    assert condor_serves_port(None, CONDOR_PORT_BRUSHHEAD, default=True) is True
    assert condor_serves_port(None, CONDOR_PORT_SESSIONSTORAGE, default=False) is False


def test_learned_but_empty_is_not_the_same_as_unlearned() -> None:
    ports = learned_condor_ports({CONF_CONDOR_PORTS: {}})
    assert ports == {}
    assert condor_serves_port(ports, CONDOR_PORT_BRUSHHEAD, default=True) is False


def test_gate_keys_on_the_product_id_not_the_name() -> None:
    """``firmware`` sits on both products; a device gate must not see it."""
    ports = learned_condor_ports({CONF_CONDOR_PORTS: HX6600_PORTS})
    assert condor_serves_port(ports, "firmware", default=False, product="0") is True
    assert condor_serves_port(ports, "time", default=False) is False


# --- Entity creation --------------------------------------------------------

async def test_hx6600_gets_no_brushhead_or_telemetry_entities(hass) -> None:
    entry = make_entry(hass, HX6600_PORTS, model="HX6600")
    created = await setup_platform(hass, entry, sensor)

    # These three are reckoned from its sessions, see test_reckoned_head.py.
    assert {c for c in created if c.startswith("brushhead")} == {
        "brushhead_wear", "brushhead_sessions_left", "brushhead_usage"}
    assert "pressure_state" not in created
    assert "temperature" not in created


async def test_hx6600_gets_no_counterfeit_sensor(hass) -> None:
    entry = make_entry(hass, HX6600_PORTS, model="HX6600")
    created = await setup_platform(hass, entry, binary_sensor)

    assert "brushhead_counterfeit" not in created


async def test_hx6600_gains_the_session_storage_sensors(hass) -> None:
    """The other direction: a port that was there all along, never asked."""
    entry = make_entry(hass, HX6600_PORTS, model="HX6600")
    created = await setup_platform(hass, entry, sensor)

    assert "latest_session_id" in created
    assert "session_count" in created


async def test_hx742x_keeps_everything_and_gains_storage(hass) -> None:
    entry = make_entry(hass, HX742X_PORTS)
    created = await setup_platform(hass, entry, sensor)

    assert "brushhead_wear" in created
    assert "pressure_state" in created
    assert "temperature" in created
    assert {"latest_session_id", "session_count"} <= created


async def test_unlearned_entry_keeps_todays_entity_set(hass) -> None:
    """No regression for an entry that has never connected."""
    entry = make_entry(hass, None)
    created = await setup_platform(hass, entry, sensor)

    assert "brushhead_wear" in created
    assert "pressure_state" in created
    # These two were never created on Condor before a port list existed.
    assert "latest_session_id" not in created
    assert "session_count" not in created


async def test_classic_kids_storage_sensor_is_untouched(hass) -> None:
    """An HX63xx Classic handle keeps its single storage sensor."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ADDRESS: ADDRESS,
            CONF_TRANSPORT_TYPE: TRANSPORT_ESP_BRIDGE,
            CONF_ESP_DEVICE_NAME: "sonicare-bridge",
            CONF_SERVICES: [],
            "model": "HX6340",
        },
    )
    entry.add_to_hass(hass)
    created = await setup_platform(hass, entry, sensor)

    assert "latest_session_id" in created
    assert "session_count" not in created


# --- Writing the learned set back -------------------------------------------

def test_gate_signature_ignores_ports_no_entity_depends_on() -> None:
    a = {"1": ["Sonicare", "BrushHead", "SessionStorage"]}
    b = {"1": ["Sonicare", "BrushHead", "SessionStorage", "Diagnostics"]}
    assert _condor_gate_signature(a) == _condor_gate_signature(b)


def test_gate_signature_of_unlearned_differs_from_learned() -> None:
    assert _condor_gate_signature(None) != _condor_gate_signature({"1": []})


@pytest.mark.parametrize(
    ("stored", "observed", "expected"),
    [
        ({"1": ["a", "b"]}, {"1": ["a", "b"]}, False),
        ({"1": ["a"]}, {"1": ["a", "b"]}, False),
        ({"1": ["a", "b"]}, {"1": ["a"]}, True),
        ({"0": ["x"], "1": ["a"]}, {"1": ["a"]}, True),
        ({"1": ["a"]}, {"0": ["x"], "1": ["a"]}, False),
    ],
)
def test_shrink_detection(stored, observed, expected) -> None:
    assert _condor_ports_shrink(stored, observed) is expected


def _closing_task_stub():
    """A hass.async_create_task stand-in that disposes of the coroutine.

    Leaving it un-awaited is harmless but noisy — pytest reports it as a
    RuntimeWarning against whichever test happens to trigger the GC.
    """

    def _create_task(coro, *args, **kwargs):
        coro.close()
        return None

    return _create_task


class StubProtocol:
    """Stands in for CondorProtocol's enumeration surface."""

    def __init__(self, ports, complete=True):
        self.enumerated_ports = ports
        self.enumeration_complete = complete


def make_coordinator(hass, entry) -> PhilipsSonicareCoordinator:
    return PhilipsSonicareCoordinator(hass, entry, StubTransport())


def test_incomplete_enumeration_is_never_written(hass) -> None:
    """A session that lost the link mid-enumeration proves nothing.

    Deliberately a *growing* set: the shrink guard would stop a truncated one
    anyway, so only a growth actually exercises the completeness check.
    """
    entry = make_entry(hass, {"1": ["Sonicare"]})
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol(
        {"1": ["Sonicare", "BrushHead"]}, complete=False
    )

    coordinator._learn_condor_ports()

    assert entry.data[CONF_CONDOR_PORTS] == {"1": ["Sonicare"]}


def test_first_learn_requires_a_complete_enumeration(hass) -> None:
    """The very first write decides the entity set — it has to be a full one."""
    entry = make_entry(hass, None)
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol({"1": ["Sonicare"]}, complete=False)

    coordinator._learn_condor_ports()

    assert CONF_CONDOR_PORTS not in entry.data


async def test_first_learn_that_removes_entities_needs_two_looks(hass) -> None:
    """An unlearned entry runs as if every gating port were there. A first
    observation without BrushHead/SensorData would delete entities, so it
    waits for a second identical one (review of #34: a late answer could
    otherwise pass for an empty port list)."""
    entry = make_entry(hass, None)
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol(HX6600_PORTS)

    with patch.object(
        hass, "async_create_task", side_effect=_closing_task_stub()
    ) as create_task:
        coordinator._learn_condor_ports()
        assert CONF_CONDOR_PORTS not in entry.data
        assert not create_task.called
        coordinator._learn_condor_ports()

    assert entry.data[CONF_CONDOR_PORTS] == {
        prod: sorted(ports) for prod, ports in HX6600_PORTS.items()
    }
    assert create_task.called
    await flush_store(hass.config_entries._store)


async def test_first_learn_of_a_full_handle_writes_at_once(hass) -> None:
    entry = make_entry(hass, None)
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol(HX742X_PORTS)

    with patch.object(hass, "async_create_task", side_effect=_closing_task_stub()):
        coordinator._learn_condor_ports()

    assert entry.data[CONF_CONDOR_PORTS] == {
        prod: sorted(ports) for prod, ports in HX742X_PORTS.items()
    }
    await flush_store(hass.config_entries._store)


async def test_empty_device_product_is_never_learned(hass) -> None:
    """{"0": [...], "1": []} came from a desynced response slot, not a handle."""
    entry = make_entry(hass, None)
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol({"0": ["firmware"], "1": []})

    with patch.object(hass, "async_create_task", side_effect=_closing_task_stub()):
        coordinator._learn_condor_ports()
        coordinator._learn_condor_ports()

    assert CONF_CONDOR_PORTS not in entry.data


async def test_growth_writes_immediately(hass) -> None:
    entry = make_entry(hass, {"1": ["Sonicare"]})
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol({"1": ["Sonicare", "BrushHead"]})

    with patch.object(hass, "async_create_task", side_effect=_closing_task_stub()):
        coordinator._learn_condor_ports()

    assert entry.data[CONF_CONDOR_PORTS] == {"1": ["BrushHead", "Sonicare"]}
    await flush_store(hass.config_entries._store)


async def test_shrink_needs_a_second_identical_observation(hass) -> None:
    entry = make_entry(hass, {"1": ["Sonicare", "BrushHead"]})
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol({"1": ["Sonicare"]})

    with patch.object(hass, "async_create_task", side_effect=_closing_task_stub()):
        coordinator._learn_condor_ports()
        assert entry.data[CONF_CONDOR_PORTS] == {"1": ["Sonicare", "BrushHead"]}

        coordinator._learn_condor_ports()
    assert entry.data[CONF_CONDOR_PORTS] == {"1": ["Sonicare"]}
    await flush_store(hass.config_entries._store)


async def test_first_look_without_brushhead_stops_counterfeit_check(hass) -> None:
    """Upgrade of an HX6600 (#34): the port set is written only on the second
    connection, but the first already shows there is no BrushHead port. The
    counterfeit check must stop there, not keep a warning up until cleanup."""
    entry = make_entry(hass, None, model="HX6600")
    coordinator = make_coordinator(hass, entry)
    assert coordinator._has_brushhead  # unlearned: service gate, as before
    coordinator._protocol = StubProtocol(HX6600_PORTS)
    coordinator._start_counterfeit_timer()
    coordinator._counterfeit_detected = True
    coordinator.async_set_updated_data({"brushhead_counterfeit": True})

    with patch.object(
        coordinator, "_clear_counterfeit_issue"
    ) as clear_issue, patch.object(
        hass, "async_create_task", side_effect=_closing_task_stub()
    ) as create_task:
        coordinator._learn_condor_ports()

    assert CONF_CONDOR_PORTS not in entry.data  # removal still waits
    assert not create_task.called
    assert not coordinator._has_brushhead
    assert coordinator._counterfeit_timer_task is None
    assert not coordinator._counterfeit_detected
    assert coordinator.data["brushhead_counterfeit"] is False
    assert clear_issue.called


def test_a_handle_with_brushhead_keeps_the_counterfeit_check(hass) -> None:
    entry = make_entry(hass, None)
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol(HX742X_PORTS)

    with patch.object(hass, "async_create_task", side_effect=_closing_task_stub()):
        coordinator._learn_condor_ports()

    assert coordinator._has_brushhead


def test_an_incomplete_look_keeps_the_counterfeit_check(hass) -> None:
    entry = make_entry(hass, None, model="HX6600")
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol(HX6600_PORTS, complete=False)

    coordinator._learn_condor_ports()

    assert coordinator._has_brushhead


def test_classic_brushhead_service_keeps_the_counterfeit_check(hass) -> None:
    entry = make_entry(hass, None, model="HX6600")
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_SERVICES: [SVC_CONDOR, SVC_BRUSHHEAD]},
    )
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol(HX6600_PORTS)

    coordinator._learn_condor_ports()

    assert coordinator._has_brushhead


def test_a_different_shrink_restarts_the_count(hass) -> None:
    """Two different truncated sets are not a confirmation."""
    entry = make_entry(hass, {"1": ["Sonicare", "BrushHead", "Battery"]})
    coordinator = make_coordinator(hass, entry)

    coordinator._protocol = StubProtocol({"1": ["Sonicare"]})
    coordinator._learn_condor_ports()
    coordinator._protocol = StubProtocol({"1": ["Sonicare", "Battery"]})
    coordinator._learn_condor_ports()

    assert entry.data[CONF_CONDOR_PORTS] == {"1": ["Sonicare", "BrushHead", "Battery"]}


def test_unchanged_set_writes_nothing(hass) -> None:
    stored = {prod: sorted(p) for prod, p in HX742X_PORTS.items()}
    entry = make_entry(hass, stored)
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol(HX742X_PORTS)

    with patch.object(hass.config_entries, "async_update_entry") as update:
        coordinator._learn_condor_ports()

    assert not update.called


async def test_cosmetic_change_writes_without_reloading(hass) -> None:
    """A non-gating port appearing must not churn the entity list."""
    entry = make_entry(hass, {"1": ["Sonicare", "BrushHead"]})
    coordinator = make_coordinator(hass, entry)
    coordinator._protocol = StubProtocol({"1": ["Sonicare", "BrushHead", "Extended"]})

    with patch.object(
        hass, "async_create_task", side_effect=_closing_task_stub()
    ) as create_task:
        coordinator._learn_condor_ports()

    assert entry.data[CONF_CONDOR_PORTS] == {"1": ["BrushHead", "Extended", "Sonicare"]}
    assert not create_task.called
    await flush_store(hass.config_entries._store)


# --- Subscribing follows the enumeration ------------------------------------

def _protocol(link=None):
    from custom_components.philips_sonicare_ble.condor_protocol import CondorProtocol

    return CondorProtocol(StubTransport(), link=link if link is not None else _FakeLink())


class _FakeLink(CondorLink):
    """A CondorLink that answers from a capture and records what is sent."""

    def __init__(self, captured=None, *, ports=None, fail_ports=(), getports_answer=None):
        self.captured = captured or {}
        self.ports = ports  # callable prod -> list, overrides the capture
        self.fail_ports = set(fail_ports)
        self.getports_answer = getports_answer
        self.sent: list[tuple] = []
        self.handler = None

    @property
    def is_open(self) -> bool:
        return True

    @property
    def link_up(self) -> bool:
        return True

    async def open(self) -> None:
        return None

    def invalidate(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def set_change_handler(self, handler) -> None:
        self.handler = handler

    async def get_prods(self):
        return 0, {prod: {} for prod in self.captured}

    async def get_ports(self, product):
        from custom_components.philips_sonicare_ble.transport import TransportError

        if product in self.fail_ports:
            raise TransportError(f"GetPorts({product}) failed: Timeout")
        if self.getports_answer is not None:
            return 0, self.getports_answer
        if self.ports is not None:
            return 0, self.ports(product)
        return 0, list(self.captured[product]["ports"])

    async def get_props(self, product, port, timeout=None):
        return 0, self.captured[product]["ports"][port] or {}

    async def put_props(self, product, port, props):
        self.sent.append(("put_props", product, port))
        return 0, None

    async def subscribe(self, product, port):
        self.sent.append(("subscribe", product, port))
        return 0, None

    async def unsubscribe(self, product, port):
        return 0, None


def test_subscribe_skips_ports_the_handle_never_offered() -> None:
    """An HX6600 must not spend a response timeout per reconnect on absent
    ports — that cost is what left no room in a four-second link."""
    proto = _protocol()
    proto.enumerated_ports = HX6600_PORTS

    ports = [port for _prod, port in proto._subscribe_candidates()]

    assert CONDOR_PORT_BRUSHHEAD not in ports
    assert CONDOR_PORT_SENSORDATA not in ports
    assert "Sonicare" in ports and CONDOR_PORT_SESSIONSTORAGE in ports


def test_subscribe_tries_everything_without_an_enumeration() -> None:
    from custom_components.philips_sonicare_ble.condor_protocol import (
        DEFAULT_SUBSCRIBE_PORTS,
    )

    proto = _protocol()

    assert proto._subscribe_candidates() == DEFAULT_SUBSCRIBE_PORTS


def test_subscribe_keeps_candidates_of_a_product_that_failed() -> None:
    """A failed GetPorts leaves a hole, not a statement about the ports."""
    from custom_components.philips_sonicare_ble.condor_protocol import (
        DEFAULT_SUBSCRIBE_PORTS,
    )

    proto = _protocol()
    proto.enumerated_ports = {"0": ["firmware"]}

    assert proto._subscribe_candidates() == DEFAULT_SUBSCRIBE_PORTS


def test_invalidate_session_forgets_the_enumeration() -> None:
    """Session state must not outlive the session — the v0.28.0 lesson."""
    proto = _protocol()
    proto.enumerated_ports = HX742X_PORTS
    proto.enumeration_complete = True

    proto.invalidate_session()

    assert proto.enumerated_ports == {}
    assert proto.enumeration_complete is False


# --- Orphaned registry rows -------------------------------------------------

async def test_unserved_ports_drop_their_registry_rows(hass) -> None:
    """An entity that stops being created must not linger as an orphan."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.philips_sonicare_ble import (
        _async_drop_unserved_condor_entities,
    )

    entry = make_entry(hass, HX6600_PORTS, model="HX742X")
    reg = er.async_get(hass)
    for platform, suffix in (
        ("sensor", "brushhead_wear"),
        ("sensor", "pressure_state"),
        ("sensor", "battery"),
    ):
        reg.async_get_or_create(
            platform, DOMAIN, f"{ADDRESS}_{suffix}", config_entry=entry
        )

    _async_drop_unserved_condor_entities(hass, entry)

    assert reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_brushhead_wear") is None
    assert reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_pressure_state") is None
    # Untouched: nothing about the port set rules this one out.
    assert reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_battery") is not None


async def test_unlearned_entry_keeps_its_registry_rows(hass) -> None:
    from homeassistant.helpers import entity_registry as er

    from custom_components.philips_sonicare_ble import (
        _async_drop_unserved_condor_entities,
    )

    entry = make_entry(hass, None)
    reg = er.async_get(hass)
    reg.async_get_or_create(
        "sensor", DOMAIN, f"{ADDRESS}_brushhead_wear", config_entry=entry
    )

    _async_drop_unserved_condor_entities(hass, entry)

    assert (
        reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_brushhead_wear")
        is not None
    )


# --- The enumeration path itself --------------------------------------------

async def test_refresh_all_records_the_captured_enumeration(condor_hx6600) -> None:
    """Drive the real discovery path against the HX6600 capture.

    Everything above sets ``enumerated_ports`` by hand; this pins that
    ``refresh_all`` fills it from what the handle answered.
    """
    captured = condor_hx6600["condor"]
    proto = _protocol(_FakeLink(captured))

    await proto.refresh_all()

    assert proto.enumerated_ports == {
        prod: list(body["ports"]) for prod, body in captured.items()
    }
    assert proto.enumeration_complete is True


async def test_refresh_all_marks_a_partial_enumeration_incomplete(
    condor_hx6600,
) -> None:
    """One product's GetPorts failing must not look like a full picture."""
    captured = condor_hx6600["condor"]

    proto = _protocol(_FakeLink(captured, fail_ports={"1"}))

    await proto.refresh_all()

    assert "1" not in proto.enumerated_ports
    assert proto.enumeration_complete is False


async def test_the_empty_brushhead_subdevice_goes_too(hass) -> None:
    """Dropping the last entity must not leave an empty sub-device behind."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    from custom_components.philips_sonicare_ble import (
        _async_drop_unserved_condor_entities,
    )

    entry = make_entry(hass, HX6600_PORTS, model="HX742X")
    dev_reg = dr.async_get(hass)
    sub = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{ADDRESS}_brushhead")},
    )
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{ADDRESS}_brushhead_wear",
        config_entry=entry, device_id=sub.id,
    )

    _async_drop_unserved_condor_entities(hass, entry)

    assert dev_reg.async_get(sub.id) is None


async def test_the_brushhead_subdevice_survives_a_served_port(hass) -> None:
    from homeassistant.helpers import device_registry as dr

    from custom_components.philips_sonicare_ble import (
        _async_drop_unserved_condor_entities,
    )

    entry = make_entry(hass, HX742X_PORTS)
    dev_reg = dr.async_get(hass)
    sub = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{ADDRESS}_brushhead")},
    )

    _async_drop_unserved_condor_entities(hass, entry)

    assert dev_reg.async_get(sub.id) is not None


async def test_dropping_session_storage_removes_both_sensors(hass) -> None:
    """A confirmed shrink that loses the port must not leave orphans."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.philips_sonicare_ble import (
        _async_drop_unserved_condor_entities,
    )

    entry = make_entry(hass, {"1": ["Sonicare", "BrushHead", "SensorData"]})
    reg = er.async_get(hass)
    for suffix in ("latest_session_id", "session_count"):
        reg.async_get_or_create(
            "sensor", DOMAIN, f"{ADDRESS}_{suffix}", config_entry=entry
        )

    _async_drop_unserved_condor_entities(hass, entry)

    assert reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_session_count") is None
    assert (
        reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_latest_session_id") is None
    )


async def test_a_kids_handle_keeps_its_latest_session_id(hass) -> None:
    """That sensor has a second source, so the port alone must not remove it."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.philips_sonicare_ble import (
        _async_drop_unserved_condor_entities,
    )

    entry = make_entry(
        hass, {"1": ["Sonicare", "BrushHead", "SensorData"]}, model="HX6340"
    )
    reg = er.async_get(hass)
    for suffix in ("latest_session_id", "session_count"):
        reg.async_get_or_create(
            "sensor", DOMAIN, f"{ADDRESS}_{suffix}", config_entry=entry
        )

    _async_drop_unserved_condor_entities(hass, entry)

    assert reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_session_count") is None
    assert (
        reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_latest_session_id")
        is not None
    )


async def test_an_unlearned_entry_never_loses_storage_sensors(hass) -> None:
    from homeassistant.helpers import entity_registry as er

    from custom_components.philips_sonicare_ble import (
        _async_drop_unserved_condor_entities,
    )

    entry = make_entry(hass, None)
    reg = er.async_get(hass)
    reg.async_get_or_create(
        "sensor", DOMAIN, f"{ADDRESS}_session_count", config_entry=entry
    )

    _async_drop_unserved_condor_entities(hass, entry)

    assert (
        reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_session_count") is not None
    )


# --- The identity port ------------------------------------------------------

def test_device_port_yields_the_type_number(condor_hx6600) -> None:
    """``HX6600``, not the marketing name the firmware port answers with."""
    from custom_components.philips_sonicare_ble.condor_adapter import map_port_props

    props = condor_hx6600["condor"]["1"]["ports"]["device"]

    assert map_port_props("device", props)["model_number"] == "HX6600"


def test_device_port_falls_back_to_type(condor_hx6600) -> None:
    from custom_components.philips_sonicare_ble.condor_adapter import map_port_props

    props = dict(condor_hx6600["condor"]["1"]["ports"]["device"])
    props.pop("modelid")

    assert map_port_props("device", props)["model_number"] == "HX6600"


async def test_identity_port_wins_over_the_firmware_name(condor_hx6600) -> None:
    """The whole point: which of the two names reaches the device page must
    not depend on the order the handle enumerated its ports in."""
    captured = condor_hx6600["condor"]
    proto = _protocol(_FakeLink(captured))

    merged = await proto.refresh_all()

    assert merged["model_number"] == "HX6600"


async def test_identity_port_wins_even_when_enumerated_first(condor_hx6600) -> None:
    """Same assertion with the enumeration order reversed."""
    captured = condor_hx6600["condor"]
    proto = _protocol(_FakeLink(captured, ports=lambda prod: list(reversed(list(captured[prod]["ports"])))))

    merged = await proto.refresh_all()

    assert merged["model_number"] == "HX6600"


async def test_a_handle_without_the_port_keeps_the_firmware_name(
    condor_hx742x,
) -> None:
    """An HX742X has no device port; nothing about it may change."""
    captured = condor_hx742x["condor"]
    proto = _protocol(_FakeLink(captured))

    merged = await proto.refresh_all()

    assert merged["model_number"] == "HX742X"


def test_a_padding_serial_is_not_written_through(condor_hx6600) -> None:
    """The port answers with ASCII zeros where no serial was programmed."""
    from custom_components.philips_sonicare_ble.condor_adapter import map_port_props
    from custom_components.philips_sonicare_ble.coordinator import _has_reported_value

    mapped = map_port_props("device", condor_hx6600["condor"]["1"]["ports"]["device"])

    assert _has_reported_value(mapped["serial_number"]) is False


async def test_sensor_stream_skipped_without_sensordata_port() -> None:
    """The HX6600 answered NoSuchPort on SensorData in every session (#34)."""
    link = _FakeLink()
    proto = _protocol(link)
    proto.enumerated_ports = HX6600_PORTS

    assert await proto.start_sensor_stream(3) is False
    assert link.sent == []


async def test_sensor_stream_runs_without_an_enumeration() -> None:
    link = _FakeLink()
    proto = _protocol(link)

    assert await proto.start_sensor_stream(3) is True
    assert ("subscribe", "1", "SensorData.b") in link.sent


async def test_getports_without_a_list_is_an_error() -> None:
    """A late GetProps answer in the GetPorts slot must not read as 'no ports'."""
    from custom_components.philips_sonicare_ble.condor_protocol import (
        TransportError,
    )

    proto = _protocol(_FakeLink(getports_answer={"name": "HX742X"}))
    with pytest.raises(TransportError):
        await proto.discover_ports("1")


async def test_enumeration_keeps_binary_and_empty_ports() -> None:
    """The port list is what GetPorts said, not what had values: a 7100 with
    an empty BrushHead answer still has the port, and must keep its entities."""
    captured = {
        "1": {"ports": {"Sonicare": {"Mode": 1}, "BrushHead": {}, "SensorData.b": None}},
    }
    proto = _protocol(_FakeLink(captured))

    await proto.refresh_all()

    assert proto.enumerated_ports == {"1": ["Sonicare", "BrushHead", "SensorData.b"]}
    assert proto.enumeration_complete is True


async def test_getports_without_a_list_marks_the_enumeration_incomplete(
    condor_hx6600,
) -> None:
    proto = _protocol(_FakeLink(condor_hx6600["condor"], getports_answer={"name": "HX742X"}))

    await proto.refresh_all()

    assert proto.enumerated_ports == {}
    assert proto.enumeration_complete is False
