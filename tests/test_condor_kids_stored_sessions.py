"""Stored sessions of a Sonicare for Kids HX6600, as its raw log shows (#73)."""

from __future__ import annotations

import struct
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from custom_components.philips_sonicare_ble.const import CONF_CONDOR_PORTS

from .test_condor_stored_sessions import PORTS, StorageLink, _coordinator, _protocol

# Session 55 of a real handle: 34 s, seen live from 22:19:31 to 22:20:05 UTC.
RECORD = "009b3d306b3700220078000000000000"


class KidsLink(StorageLink):
    """Answers a put with what was put, and only ``Control`` with all values."""

    def __init__(self, record=RECORD, version=0):
        super().__init__({"55": {"0": {"version": version, "hex": record}}})
        self.props.update({"LatestID": 55, "Count": 42, "MinSessions": 42,
                           "ID": 55, "Version": version})

    async def put_props(self, product, port, props):
        status, everything = await super().put_props(product, port, props)
        return status, everything if "Control" in props else dict(props)

    def _change(self, port, props):
        if isinstance(props, dict):
            props = {k: v for k, v in props.items() if k != "Version"}
        super()._change(port, props)


def _kids(link, model="HX6600"):
    proto = _protocol(link, pressure=False)
    proto.model = model
    return proto


@pytest.mark.parametrize("model", ["HX6600", "Sonicare4Kids"])
async def test_the_real_record_is_read(model):
    record = await _kids(KidsLink(), model).fetch_stored_session(55)
    assert record["session_id"] == 55
    assert (record["duration"], record["routine_length"]) == (34, 120)
    assert record["brushing_mode"] == "gentle"


async def test_the_stamp_is_taken_back_to_the_start():
    record = await _kids(KidsLink()).fetch_stored_session(55)
    start = datetime.fromtimestamp(record["timestamp"], timezone.utc)
    seen = datetime(2026, 12, 26, 22, 19, 31, tzinfo=timezone.utc)
    # Filed a few seconds after the motor stopped.
    assert 0 <= (start - seen).total_seconds() <= 10


async def test_a_count_from_zero_does_not_go_below_it():
    record = await _kids(KidsLink("000a000000" + RECORD[10:])).fetch_stored_session(55)
    assert record["timestamp"] == 0
    assert record["handle_clock"] == 1_796_765_777


@pytest.mark.parametrize("id_byte", ["00", "01"])
async def test_extra_gentle_is_told_by_its_position(id_byte):
    # Made up: no Extra Gentle record of a real handle has been seen yet.
    link = KidsLink(RECORD[:22] + "0100" + id_byte + "0000")
    record = await _kids(link).fetch_stored_session(55)
    assert record["brushing_mode"] == "extra_gentle"


@pytest.mark.parametrize(("model", "version"), [("HX742X", 0), ("HX6600", 2), ("HX6600", None)])
async def test_a_version_of_another_handle_is_still_refused(model, version):
    proto = _kids(KidsLink(version=version), model)
    assert await proto.fetch_stored_session(55) is None
    assert proto.last_fetch_outcome == "undecodable"


# ── Placed in time by the coordinator ───────────────────────────────────────

def _filed(stamp, sid=55, duration=34):
    return "00" + struct.pack("<IHHH", stamp, sid, duration, 120).hex() + "0000000000"


def _brush(link, data=None):
    coord = _coordinator(
        link, {"latest_session_id": 55, "session_count": 1, **(data or {})},
        entry_data={"model": "HX6600", CONF_CONDOR_PORTS: PORTS})
    coord._protocol.model = "HX6600"
    coord._protocol.pressure_records = False
    return coord


@pytest.mark.parametrize("ahead", [-2, 0, 1, 2])
async def test_a_session_just_filed_gets_its_start(ahead):
    """Asked for at once, on a clock as far ahead as it is left running."""
    now = int(time.time())
    coord = _brush(KidsLink(_filed(now + ahead)))
    await coord._run_backfill()
    held = coord.history.sessions[55]
    assert held["time_source"] == "handle_date"
    start = datetime.fromisoformat(held["started_at"]).timestamp()
    assert start == now + ahead - 34


async def test_a_stamp_well_in_the_future_is_still_not_believed():
    coord = _brush(KidsLink(_filed(int(time.time()) + 60)))
    await coord._run_backfill()
    assert coord.history.sessions[55]["started_at"] is None


@pytest.mark.parametrize("model", ["HX6600", "HX6340", "HX742X"])
async def test_a_clock_behind_by_the_utc_offset_is_known_on_every_kids_handle(model):
    coord = _brush(KidsLink())
    coord.entry.data = {**coord.entry.data, "model": model}
    now = int(time.time())
    vienna = timezone(timedelta(hours=1))
    with patch("custom_components.philips_sonicare_ble.coordinator.dt_util.now",
               return_value=datetime.now(vienna)):
        skew = coord._kids_app_skew(now - 3600, now)
    assert skew == (0 if model == "HX742X" else 3600)
