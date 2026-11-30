"""Replay a real Condor brushing session through the live-update path.

``tests/fixtures/condor_hx742x_live_session.json`` holds every change
indication a real HX742X (firmware 1.8.20.0) sent while it was brushed:
a short start, then a 160 s session in which the handle was pressed too
hard 25 times. Each frame goes through ``CondorProtocol`` the way it
arrives from the device, so these tests pin the whole route from the
wire body to the coordinator keys against real firmware output.

Issue #52: pressure stayed on "too high" after the first over-pressure
phase. The real end frame is ``01 00 xx 00 00`` (state 0).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.philips_sonicare_ble.condor_protocol import CondorProtocol

FIXTURE = Path(__file__).parent / "fixtures" / "condor_hx742x_live_session.json"


def _wire_body(frame: dict) -> bytes:
    """Rebuild the ChangeInd body: ``1/<port>\\0<payload>``."""
    header = f"1/{frame['port']}".encode() + b"\x00"
    if "hex" in frame:
        return header + bytes.fromhex(frame["hex"])
    return header + json.dumps(frame["props"]).encode() + b"\x00"


@pytest.fixture(scope="module")
def frames() -> list[dict]:
    return json.loads(FIXTURE.read_text())["frames"]


@pytest.fixture(scope="module")
def deltas(frames) -> list[tuple[str, dict]]:
    """Every frame paired with what the live callback received for it."""
    proto = CondorProtocol(object())
    out: list[tuple[str, dict]] = []
    for frame in frames:
        received: list[dict] = []
        proto._set_live_callback(received.append)
        # The body arrives at the link, which parses it and hands the
        # change to the protocol, as on the wire.
        proto._link._route_change_indication(_wire_body(frame))
        merged: dict = {}
        for delta in received:
            merged.update(delta)
        out.append((frame["port"], merged))
    return out


def _changes(deltas, key) -> list:
    """The values ``key`` takes over the session, repeats collapsed."""
    seq: list = []
    for _port, delta in deltas:
        if key in delta and (not seq or seq[-1] != delta[key]):
            seq.append(delta[key])
    return seq


def test_every_sensor_frame_is_decoded(deltas) -> None:
    sensor = [d for port, d in deltas if port == "SensorData.b"]
    assert len(sensor) == 213
    assert all(sensor)


def test_pressure_returns_to_ok_after_each_over_pressure(deltas) -> None:
    states = _changes(deltas, "pressure_state")
    assert states == ["too_high", "ok"] * 25
    alarms = _changes(deltas, "pressure_alarm")
    assert alarms == [2, 0] * 25


def test_temperature_follows_the_handle(deltas) -> None:
    temps = _changes(deltas, "temperature")
    assert temps[0] == 29
    assert temps[-1] == 31
    assert set(temps) == {28, 29, 30, 31}


def test_session_runs_to_its_full_length(deltas) -> None:
    # Counted up second by second, then reset when the session closed.
    assert _changes(deltas, "brushing_time") == [*range(1, 161), 0]
    # The short start before the real session is a session of its own.
    assert _changes(deltas, "brushing_state") == ["on", "off", "on", "off"]
    assert _changes(deltas, "session_id")[-1] == 101
    assert _changes(deltas, "session_count")[-1] == 101
    assert _changes(deltas, "latest_session_id")[-1] == 100


def test_session_ends_off_and_ok(deltas) -> None:
    final: dict = {}
    for _port, delta in deltas:
        final.update(delta)
    assert final["brushing_state"] == "off"
    assert final["pressure_state"] == "ok"
