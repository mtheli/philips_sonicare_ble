"""Giving a single session to a person by hand."""
from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.auth.permissions import PolicyPermissions
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.philips_sonicare_ble import async_unload_entry
from custom_components.philips_sonicare_ble.const import (
    CONF_ADDRESS, CONF_DEVICE_NAME, CONF_SERVICES, DOMAIN, SVC_SENSOR,
)
from custom_components.philips_sonicare_ble.sensor import SonicareSessionHistorySensor
from custom_components.philips_sonicare_ble.session_history import (
    SessionHistory, history_storage_key,
)
from tests.test_session_brushheads import HEAD_A, _call, _set_up, brush, persons  # noqa: F401

UID = re.compile(r"[a-f0-9]{32}")


def _record(sid, day, duration=120):
    return {"session_id": sid, "started_at": f"2026-12-{day:02}T07:00:00+00:00",
            "time_source": "handle_date", "duration": duration,
            "routine_length": 120, "timestamp": 1_796_000_000 + day * 86400}


def _kids_entry(hass, address="AA:BB:CC:DD:EE:0A"):
    entry = MockConfigEntry(domain=DOMAIN, data={
        CONF_ADDRESS: address, CONF_DEVICE_NAME: "Sonicare", "model": "HX6340",
        CONF_SERVICES: [SVC_SENSOR]})
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def kids(hass, persons):  # noqa: F811
    """A Sonicare for Kids: no brush head to go by, and nothing patched in."""
    coord = await _set_up(hass, _kids_entry(hass))
    for sid in (1, 2):
        coord.history.add(_record(sid, sid))
    return coord


async def _sessions(hass, **data):
    return (await _call(hass, "get_sessions", **data))["sessions"]


async def test_given_changed_and_taken_back(hass, kids):
    first, second = await _sessions(hass)
    assert UID.fullmatch(first["session_uid"])
    assert first["session_uid"] != second["session_uid"]
    assert "person" not in first and "person_source" not in first

    uid = first["session_uid"]
    out = await _call(hass, "assign_session", session_uid=uid, person="person.alex")
    assert out == {"status": "ok", "session_uid": uid, "person": "person.alex"}
    first, second = await _sessions(hass)
    assert (first["person"], first["person_source"]) == ("person.alex", "manual")
    assert "person" not in second

    await _call(hass, "assign_session", session_uid=uid, person="person.sam")
    assert (await _sessions(hass))[0]["person"] == "person.sam"
    for nobody in ({}, {"person": None}, {"person": ""}):
        await _call(hass, "assign_session", session_uid=uid, person="person.sam")
        await _call(hass, "assign_session", session_uid=uid, **nobody)
        assert "person" not in (await _sessions(hass))[0]


async def test_the_sensor_says_so_once_per_change(hass, kids):
    sensor = SonicareSessionHistorySensor(kids, kids.entry)
    uid = (await _sessions(hass))[0]["session_uid"]
    assert sensor.extra_state_attributes["updated_at"] is None
    kids.async_update_listeners = MagicMock()
    await _call(hass, "assign_session", session_uid=uid, person="person.alex")
    stamp = sensor.extra_state_attributes["updated_at"]
    assert stamp
    await _call(hass, "assign_session", session_uid=uid, person="person.alex")
    assert sensor.extra_state_attributes["updated_at"] == stamp
    kids.async_update_listeners.assert_called_once()


async def test_the_person_id_stays_inside(hass, kids):
    uid = (await _sessions(hass))[0]["session_uid"]
    await _call(hass, "assign_session", session_uid=uid, person="person.alex")
    sensor = SonicareSessionHistorySensor(kids, kids.entry)
    assert "id-alex" not in str(await _call(hass, "get_sessions"))
    assert "id-alex" not in str(sensor.extra_state_attributes)
    assert uid not in str(sensor.extra_state_attributes)


async def test_kept_over_a_reload_a_new_fetch_and_a_reset(hass, kids):
    uid = (await _sessions(hass))[0]["session_uid"]
    await _call(hass, "assign_session", session_uid=uid, person="person.alex")
    # The handle hands out the same session again, now a second longer.
    assert not kids.history.add(_record(1, 1, 121))
    await kids.history.async_flush()

    again = SessionHistory(hass, kids.entry.entry_id)
    await again.async_load()
    assert again.sessions[1]["duration"] == 121
    assert again.assigned(uid) == "id-alex"
    assert again.updated_at == kids.history.updated_at

    # Its numbers start over: number 1 is another session from now on.
    again._archive()
    again.add(_record(1, 9))
    assert again.sessions[1]["session_uid"] != uid
    assert again.assigned(uid) == "id-alex"
    assert again.assign(uid, None) and again.assigned(uid) is None


async def test_sessions_from_an_older_version_get_a_name_once(hass, hass_storage):
    hass_storage[history_storage_key("old")] = {
        "version": 1, "minor_version": 1, "key": history_storage_key("old"),
        "data": {"sessions": {"1": _record(1, 1)}, "archived": [_record(7, 2)]}}
    history = SessionHistory(hass, "old")
    await history.async_load()
    names = [s["session_uid"] for s in history.between()]
    assert len(set(names)) == 2 and all(UID.fullmatch(n) for n in names)
    await history.async_flush()
    again = SessionHistory(hass, "old")
    await again.async_load()
    assert [s["session_uid"] for s in again.between()] == names


async def test_everything_refused_raises(hass, kids):
    uid = (await _sessions(hass))[0]["session_uid"]
    other = await _set_up(hass, _kids_entry(hass, "AA:BB:CC:DD:EE:0B"))
    here = {"entry_id": kids.entry.entry_id}
    for data in (
        {**here, "session_uid": "0" * 32, "person": "person.alex"},
        {**here, "session_uid": uid, "person": "person.nobody"},
        # Another brush's session, no brush named, and one not known.
        {"entry_id": other.entry.entry_id, "session_uid": uid, "person": "person.alex"},
        {"session_uid": uid, "person": "person.alex"},
        {"entity_id": "sensor.other", "session_uid": uid, "person": "person.alex"},
    ):
        with pytest.raises(ServiceValidationError):
            await _call(hass, "assign_session", **data)
    for data in ({**here, "session_uid": "1", "person": "person.alex"},
                 {**here, "session_uid": uid, "person": "light.alex"},
                 {**here, "person": "person.alex"}):
        with pytest.raises(vol.Invalid):
            await _call(hass, "assign_session", **data)
    assert kids.history.updated_at is None


async def test_by_any_entity_of_the_brush_as_the_card_does(hass, kids):
    await _set_up(hass, _kids_entry(hass, "AA:BB:CC:DD:EE:0B"))
    ent = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "x_brushing_time", config_entry=kids.entry)
    uid = (await _sessions(hass, entity_id=ent.entity_id))[0]["session_uid"]
    await _call(hass, "assign_session", entity_id=ent.entity_id, session_uid=uid,
                person="person.alex")
    assert kids.history.assigned(uid) == "id-alex"


@pytest.mark.parametrize("named", [True, False])
async def test_only_who_may_control_the_brush(hass, kids, named):
    ent = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{kids.entry.data[CONF_ADDRESS]}_session_history",
        config_entry=kids.entry)
    data = {"session_uid": (await _sessions(hass))[0]["session_uid"], "person": "person.alex"}
    if named:
        data["entity_id"] = ent.entity_id

    async def give(policy):
        user = MagicMock(permissions=PolicyPermissions(policy, None))
        with patch.object(hass.auth, "async_get_user", AsyncMock(return_value=user)):
            await hass.services.async_call(DOMAIN, "assign_session", data, blocking=True,
                                           context=Context(user_id="somebody"))
    with pytest.raises(Unauthorized):
        await give({"entities": {"all": {"read": True}}})
    assert kids.history.updated_at is None
    await give({"entities": {"all": True}})
    assert kids.history.updated_at


async def test_a_renamed_person_keeps_it_a_deleted_one_loses_it(hass, kids):
    uid = (await _sessions(hass))[0]["session_uid"]
    await _call(hass, "assign_session", session_uid=uid, person="person.alex")
    stamps = [kids.history.updated_at]
    reg = er.async_get(hass)
    # Somebody else's name is no news here either way; the session stays.
    reg.async_update_entity("person.alex", new_entity_id="person.alexandra")
    await hass.async_block_till_done()
    stamps.append(kids.history.updated_at)
    assert (await _sessions(hass))[0]["person"] == "person.alexandra"
    reg.async_remove("person.alexandra")
    hass.states.async_remove("person.alex")
    await hass.async_block_till_done()
    stamps.append(kids.history.updated_at)
    assert "person" not in (await _sessions(hass))[0]
    assert len(set(stamps)) == 3


async def test_the_action_goes_with_the_last_brush(hass, kids):
    def watching():
        return hass.bus.async_listeners().get(er.EVENT_ENTITY_REGISTRY_UPDATED, 0)
    before = watching()
    for _ in range(2):
        with patch.object(hass.config_entries, "async_unload_platforms",
                          AsyncMock(return_value=True)), \
             patch.object(type(kids), "async_shutdown", AsyncMock()):
            assert await async_unload_entry(hass, kids.entry)
        assert not hass.services.has_service(DOMAIN, "assign_session")
        assert watching() == before - 1
        await _set_up(hass, kids.entry)
        assert hass.services.has_service(DOMAIN, "assign_session")
        assert watching() == before


async def test_a_read_without_the_model_leaves_it_on_the_device(hass, kids):
    reg = dr.async_get(hass)
    address = kids.entry.data[CONF_ADDRESS]
    device = reg.async_get_or_create(
        config_entry_id=kids.entry.entry_id, identifiers={(DOMAIN, address)})
    kids.data = {}
    kids._apply_parsed({"firmware": "1.0"})
    assert reg.async_get(device.id).sw_version == "1.0"
    assert reg.async_get(device.id).model == "HX6340"


async def test_goes_before_the_brush_head(hass, brush):  # noqa: F811
    for n, session in enumerate(brush.history.sessions.values()):
        session["session_uid"] = f"{n:032x}"
    await _call(hass, "assign_brushhead", serial=HEAD_A, person="person.alex")

    async def one():
        return next(s for s in await _sessions(hass) if s["session_id"] == 1)
    first = await one()
    assert (first["person"], first["person_source"]) == ("person.alex", "brushhead")
    await _call(hass, "assign_session", session_uid=first["session_uid"], person="person.sam")
    now = await one()
    assert (now["person"], now["person_source"]) == ("person.sam", "manual")
    await _call(hass, "assign_session", session_uid=first["session_uid"])
    assert await one() == first
