"""Stored sessions of a Sonicare for Kids HX6600, as its raw log shows (#73)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from .test_condor_stored_sessions import StorageLink, _protocol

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
    link = KidsLink(RECORD[:22] + "0100" + id_byte + "0000")
    record = await _kids(link).fetch_stored_session(55)
    assert record["brushing_mode"] == "extra_gentle"


@pytest.mark.parametrize(("model", "version"), [("HX742X", 0), ("HX6600", 2), ("HX6600", None)])
async def test_a_version_of_another_handle_is_still_refused(model, version):
    proto = _kids(KidsLink(version=version), model)
    assert await proto.fetch_stored_session(55) is None
    assert proto.last_fetch_outcome == "undecodable"
