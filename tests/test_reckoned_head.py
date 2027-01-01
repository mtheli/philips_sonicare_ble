"""A brush head the handle cannot read: its wear is reckoned from the sessions
brushed since the change somebody noted."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble import (
    _async_drop_unserved_condor_entities,
    button,
    date as date_platform,
    sensor,
)
from custom_components.philips_sonicare_ble.const import (
    CONF_ADDRESS,
    CONF_CONDOR_PORTS,
    CONF_SERVICES,
    CONF_TRANSPORT_TYPE,
    DOMAIN,
    SVC_BRUSHHEAD,
    SVC_CONDOR,
    TRANSPORT_BLEAK,
    TRANSPORT_MQTT_GATEWAY,
    reckons_head_wear,
)
from custom_components.philips_sonicare_ble.coordinator import PhilipsSonicareCoordinator
from custom_components.philips_sonicare_ble.session_history import SessionHistory

from .test_condor_port_gating import ADDRESS, HX742X_PORTS, HX6600_PORTS, StubTransport

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _data(model="HX6340", services=(), ports=None, transport=TRANSPORT_BLEAK):
    data = {CONF_ADDRESS: ADDRESS, CONF_TRANSPORT_TYPE: transport,
            CONF_SERVICES: list(services), "model": model}
    if ports is not None:
        data[CONF_CONDOR_PORTS] = ports
    return data


def _brush(hass, **kw):
    entry = MockConfigEntry(domain=DOMAIN, data=_data(**kw))
    entry.add_to_hass(hass)
    c = PhilipsSonicareCoordinator(hass, entry, StubTransport())
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"coordinator": c}
    return entry, c


def _session(sid, days_ago, duration=120):
    at = None if days_ago is None else (NOW - timedelta(days=days_ago)).isoformat()
    return {"session_id": sid, "started_at": at, "duration": duration}


async def _created(hass, entry, platform):
    added = []
    await platform.async_setup_entry(hass, entry, lambda new, *_: added.extend(new))
    return {e.unique_id.removeprefix(f"{ADDRESS}_"): e for e in added}


# ── Which brushes ───────────────────────────────────────────────────────────

@pytest.mark.parametrize(("kw", "expected"), [
    ({}, True),
    ({"services": [SVC_BRUSHHEAD]}, False),
    ({"transport": TRANSPORT_MQTT_GATEWAY}, False),
    ({"model": "HX992X"}, False),
    ({"model": "HX6600", "services": [SVC_CONDOR], "ports": HX6600_PORTS}, True),
    # Not known yet what it serves.
    ({"model": "HX6600", "services": [SVC_CONDOR]}, False),
    # Its sessions are not collected through a gateway.
    ({"model": "HX6600", "services": [SVC_CONDOR], "ports": HX6600_PORTS,
      "transport": TRANSPORT_MQTT_GATEWAY}, False),
    ({"model": "HX742X", "services": [SVC_CONDOR], "ports": HX742X_PORTS}, False),
])
def test_only_a_kids_brush_without_a_reader(kw, expected):
    assert reckons_head_wear(_data(**kw)) is expected


async def test_the_entities_of_a_kids_brush(hass):
    entry, _ = _brush(hass)
    assert {k for k in await _created(hass, entry, sensor) if k.startswith("brushhead")} == {
        "brushhead_wear", "brushhead_sessions_left", "brushhead_usage"}
    assert set(await _created(hass, entry, button)) == {"brushhead_new"}
    assert set(await _created(hass, entry, date_platform)) == {"brushhead_changed"}


async def test_a_brush_that_reads_its_head_gets_neither(hass):
    entry, _ = _brush(hass, model="HX992X", services=[SVC_BRUSHHEAD])
    assert not await _created(hass, entry, button)
    assert not await _created(hass, entry, date_platform)


async def test_the_sub_device_of_a_kids_brush_stays(hass):
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    entry, _ = _brush(hass, model="HX6600", services=[SVC_CONDOR], ports=HX6600_PORTS)
    dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{ADDRESS}_brushhead")})
    reg = er.async_get(hass)
    for suffix in ("brushhead_wear", "brushhead_serial"):
        reg.async_get_or_create("sensor", DOMAIN, f"{ADDRESS}_{suffix}",
                                config_entry=entry, device_id=dev.id)
    _async_drop_unserved_condor_entities(hass, entry)
    assert dr.async_get(hass).async_get(dev.id) is not None
    assert reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_brushhead_wear")
    assert not reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_brushhead_serial")


# ── The reckoning ───────────────────────────────────────────────────────────

def _history(hass, *sessions, changed=None, noted=0):
    h = SessionHistory(hass, "e1")
    h.sessions = {s["session_id"]: s for s in sessions}
    if changed is not None:
        h.head_changed_at = NOW - timedelta(days=changed)
        h.head_noted_at = NOW - timedelta(days=noted)
    return h


async def test_unknown_until_a_change_is_noted(hass):
    assert _history(hass, _session(1, 3)).head_usage() is None


async def test_only_sessions_since_the_change_count(hass):
    h = _history(hass, _session(1, 5), _session(2, 3, 100), _session(3, 1, 60), changed=4)
    assert h.head_usage() == 160


async def test_an_undated_session_follows_the_one_before_it(hass):
    h = _history(hass, _session(1, 5), _session(2, None), _session(3, 3), _session(4, None, 50),
                 changed=4)
    assert h.head_usage() == 170


async def test_undated_sessions_after_the_change_was_noted_count(hass):
    """The clock of the handle started over, and nothing dates them any more."""
    h = _history(hass, _session(1, 5))
    h.set_head_changed(NOW - timedelta(days=1))
    h.sessions |= {2: _session(2, None), 3: _session(3, None, 60)}
    assert h.head_usage() == 180


async def test_sessions_from_before_the_numbers_restarted_count(hass):
    h = _history(hass, _session(1, 1), changed=4)
    h.archived = [_session(900, 5), _session(901, 3)]
    assert h.head_usage() == 240


async def test_days_before_the_first_session_count_as_brushed_twice(hass):
    h = _history(hass, _session(1, 10), changed=30)
    assert h.head_usage() == 20 * 240 + 120


async def test_days_after_the_change_was_noted_are_not_made_up(hass):
    """Nobody brushed since: a head in a drawer does not wear."""
    assert _history(hass, changed=30, noted=20).head_usage() == 10 * 240


# ── Button and date ─────────────────────────────────────────────────────────

async def test_the_button_starts_over_and_sessions_add_up(hass):
    entry, c = _brush(hass)
    c.history.sessions = {1: _session(1, 2)}
    await (await _created(hass, entry, button))["brushhead_new"].async_press()
    assert c.data["brushhead_wear_pct"] == 0
    assert c.data["brushhead_sessions_left"] == 180
    c.history.add({"session_id": 2, "duration": 120,
                   "started_at": (NOW + timedelta(minutes=5)).isoformat()})
    c.async_update_listeners()
    assert c.data["brushhead_lifetime_usage"] == 120
    assert c.data["brushhead_wear_pct"] == 0.6
    assert c.data["brushhead_sessions_left"] == 179


async def test_the_wear_stops_at_100(hass):
    _, c = _brush(hass)
    c.async_head_changed(NOW - timedelta(days=200))
    assert c.data["brushhead_wear_pct"] == 100
    assert c.data["brushhead_sessions_left"] == 0


async def test_without_a_change_there_is_no_wear(hass):
    _, c = _brush(hass)
    c.history.sessions = {1: _session(1, 2)}
    c.async_update_listeners()
    assert c.data["brushhead_wear_pct"] is None


async def test_the_date(hass):
    entry, c = _brush(hass)
    day = (await _created(hass, entry, date_platform))["brushhead_changed"]
    assert day.native_value is None
    today = dt_util.now().date()
    await day.async_set_value(today - timedelta(days=3))
    assert day.native_value == today - timedelta(days=3)
    with pytest.raises(ServiceValidationError):
        await day.async_set_value(today + timedelta(days=1))
    # The same day again leaves the minute the button noted alone.
    c.async_head_changed(NOW)
    await day.async_set_value(dt_util.as_local(NOW).date())
    assert c.history.head_changed_at == NOW


async def test_the_change_outlives_a_restart(hass):
    h = SessionHistory(hass, "e1")
    h.set_head_changed(NOW - timedelta(days=3))
    await h.async_flush()
    again = SessionHistory(hass, "e1")
    await again.async_load()
    assert again.head_changed_at == NOW - timedelta(days=3)
    assert again.head_noted_at == h.head_noted_at


async def test_a_brush_that_reads_its_head_is_left_alone(hass):
    _, c = _brush(hass, model="HX992X", services=[SVC_BRUSHHEAD])
    c.data.update(brushhead_lifetime_usage=5000, brushhead_wear_pct=23.1)
    c.history.set_head_changed(NOW)
    c.async_update_listeners()
    assert c.data["brushhead_wear_pct"] == 23.1


# ── Asked when the brush is set up ──────────────────────────────────────────

def _flow(hass, **fetched):
    from custom_components.philips_sonicare_ble.config_flow import (
        PhilipsSonicareConfigFlow,
    )

    flow = PhilipsSonicareConfigFlow()
    flow.hass = hass
    flow.context = {}
    flow._transport_type = TRANSPORT_BLEAK
    flow._address = ADDRESS
    flow._fetched_data = {"model": "HX6340", "services": [], **fetched}
    return flow


def _fields(result):
    return {str(k) for k in result["data_schema"].schema}


@pytest.mark.parametrize(("fetched", "asked"), [
    ({}, True),
    ({"model": "HX992X", "services": [SVC_BRUSHHEAD]}, False),
    ({"model": "HX6600", "services": [SVC_CONDOR],
      "condor_ports": {k: set(v) for k, v in HX6600_PORTS.items()}}, True),
    ({"model": "HX742X", "services": [SVC_CONDOR],
      "condor_ports": {k: set(v) for k, v in HX742X_PORTS.items()}}, False),
])
async def test_only_a_brush_that_cannot_tell_is_asked_about(hass, fetched, asked):
    result = await _flow(hass, **fetched).async_step_device_settings()
    assert ("brushhead_changed" in _fields(result)) is asked


async def test_the_answer_is_optional(hass):
    result = await _flow(hass).async_step_device_settings({"device_name": "Kid"})
    assert result["type"] == "create_entry"
    assert "brushhead_changed" not in result["data"]


async def test_a_day_to_come_is_asked_again(hass):
    day = (dt_util.now().date() + timedelta(days=1)).isoformat()
    result = await _flow(hass).async_step_device_settings(
        {"device_name": "Kid", "brushhead_changed": day})
    assert result["type"] == "form"
    assert result["errors"] == {"brushhead_changed": "head_changed_in_future"}
    name = next(k for k in result["data_schema"].schema if k == "device_name")
    assert name.default() == "Kid"


async def test_the_day_told_is_where_the_wear_starts(hass):
    told = dt_util.now().date() - timedelta(days=10)
    result = await _flow(hass).async_step_device_settings(
        {"device_name": "Kid", "brushhead_changed": told.isoformat()})
    assert result["data"]["brushhead_changed"] == told.isoformat()
    entry = MockConfigEntry(domain=DOMAIN, data=result["data"])
    entry.add_to_hass(hass)
    c = PhilipsSonicareCoordinator(hass, entry, StubTransport())
    await c.async_load_stored_data()
    assert dt_util.as_local(c.history.head_changed_at).date() == told
    # Entered anew since: the day from the setup no longer counts.
    c.async_head_changed(NOW)
    await c.history.async_flush()
    again = PhilipsSonicareCoordinator(hass, entry, StubTransport())
    await again.async_load_stored_data()
    assert again.history.head_changed_at == NOW


async def test_a_brush_that_reads_its_head_says_so_instead(hass):
    for fetched, said in (
        ({"model": "HX992X", "services": [SVC_BRUSHHEAD]}, True),
        ({"model": "HX742X", "services": [SVC_CONDOR],
          "condor_ports": {k: set(v) for k, v in HX742X_PORTS.items()}}, True),
        ({}, False),
        # Not known what it serves: nothing is claimed.
        ({"model": "HX742X", "services": [SVC_CONDOR]}, False),
    ):
        result = await _flow(hass, **fetched).async_step_device_settings()
        line = result["data_schema"].schema.get("brushhead_automatic")
        assert (line is not None) is said, fetched
        # The label is what the dialog shows: without one it would say "true".
        assert not said or "automatic" in line.config["label"]


async def test_the_summary_leads_to_the_settings(hass):
    flow = _flow(hass)
    assert (await flow.async_step_show_capabilities())["step_id"] == "show_capabilities"
    assert (await flow.async_step_show_capabilities({}))["step_id"] == "device_settings"


async def test_the_area_picked_goes_to_the_entry(hass):
    from homeassistant.helpers import area_registry as ar

    bath = ar.async_get(hass).async_create("Bath")
    kids = ar.async_get(hass).async_create("Kids")
    answer = {"device_name": "Kid"}
    result = await _flow(hass).async_step_device_settings({**answer, "area": kids.id})
    assert result["data"]["area_picked"] == kids.id
    assert "area" not in result["data"]
    assert "area" not in (await _flow(hass).async_step_device_settings(answer))["data"]

    # From the YAML of the bridge: offered, and can be changed or taken out.
    form = await _flow(hass, area="Bath").async_step_device_settings()
    field = next(k for k in form["data_schema"].schema if k == "area")
    assert field.description == {"suggested_value": bath.id}
    result = await _flow(hass, area="Bath").async_step_device_settings({**answer, "area": bath.id})
    assert result["data"]["area"] == "Bath"
    result = await _flow(hass, area="Bath").async_step_device_settings({**answer, "area": kids.id})
    assert "area" not in result["data"]
    result = await _flow(hass, area="Bath").async_step_device_settings(answer)
    assert "area" not in result["data"]
    # One that does not exist yet cannot be shown, and is not lost.
    result = await _flow(hass, area="Attic").async_step_device_settings(answer)
    assert result["data"]["area"] == "Attic"


async def test_the_picked_area_is_given_once(hass):
    """Renamed or deleted later, it does not come back with a restart."""
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr

    from custom_components.philips_sonicare_ble import _async_apply_picked_area

    areas, devices = ar.async_get(hass), dr.async_get(hass)
    old, new = areas.async_create("Old"), areas.async_create("New")
    entry = MockConfigEntry(domain=DOMAIN, data={**_data(), "area_picked": new.id})
    entry.add_to_hass(hass)
    ids = [devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, n)}).id
           for n in (ADDRESS, f"{ADDRESS}_brushhead", f"{ADDRESS}_bridge")]
    devices.async_update_device(ids[0], area_id=old.id)
    _async_apply_picked_area(hass, entry)
    assert {devices.async_get(i).area_id for i in ids} == {new.id}
    assert "area_picked" not in entry.data
    devices.async_update_device(ids[0], area_id=None)
    _async_apply_picked_area(hass, entry)
    assert devices.async_get(ids[0]).area_id is None


async def test_a_year_mistyped_breaks_nothing(hass):
    answer = {"device_name": "Kid", "brushhead_changed": "0001-01-01"}
    result = await _flow(hass).async_step_device_settings(answer)
    assert "brushhead_changed" not in result["data"]
    entry, _ = _brush(hass)
    changed = (await _created(hass, entry, date_platform))["brushhead_changed"]
    await changed.async_set_value(date(1, 1, 1))
    assert changed.native_value == date(2000, 1, 1)
