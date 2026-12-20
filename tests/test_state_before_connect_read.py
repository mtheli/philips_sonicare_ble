"""The handle and brushing state are published ahead of the connect read.

The connect read asks for one value at a time and is published as a whole.
On a link that has just come up it has taken over half a minute, and
Activity said "initializing" for all of it while the brush was running.
"""
from __future__ import annotations

from custom_components.philips_sonicare_ble.const import (
    CHAR_BATTERY_LEVEL,
    CHAR_BRUSHING_STATE,
    CHAR_HANDLE_STATE,
    HANDLE_STATE_RUNNING,
    LIVE_READ_CHARS,
)


class Protocol:
    """Answers reads and keeps the order they were asked in."""

    def __init__(self, values: dict[str, bytes | None]):
        self.values = values
        self.batches: list[list[str]] = []

    async def read_chars(self, uuids):
        self.batches.append(list(uuids))
        return {u: self.values.get(u) for u in uuids}


def _coordinator(values, data=None, live_chars=None):
    from custom_components.philips_sonicare_ble.coordinator import (
        PhilipsSonicareCoordinator,
    )
    c = PhilipsSonicareCoordinator.__new__(PhilipsSonicareCoordinator)
    c.address = "AA:BB:CC:DD:EE:FF"
    c.data = {"_connecting": True, **(data or {})}
    c._protocol = Protocol(values)
    c._live_chars = list(LIVE_READ_CHARS if live_chars is None else live_chars)
    c.published = []
    c.steps = []

    def process(results):
        new = dict(c.data)
        if results.get(CHAR_HANDLE_STATE) is not None:
            new["handle_state_value"] = results[CHAR_HANDLE_STATE][0]
        if results.get(CHAR_BRUSHING_STATE) is not None:
            new["brushing_state"] = (
                "on" if results[CHAR_BRUSHING_STATE][0] == 2 else "off"
            )
        return new

    def publish(new):
        c.data = new
        c.published.append(dict(new))
        c.steps.append("publish")

    c._process_results = process
    c.async_set_updated_data = publish
    return c


RUNNING = {CHAR_HANDLE_STATE: bytes([HANDLE_STATE_RUNNING]),
           CHAR_BRUSHING_STATE: bytes([2])}


async def test_a_running_brush_is_published_from_the_two_state_values_alone():
    c = _coordinator(RUNNING)
    await c._report_state_first()

    assert c._protocol.batches == [[CHAR_HANDLE_STATE, CHAR_BRUSHING_STATE]]
    [published] = c.published
    assert published["brushing_state"] == "on"
    assert "_connecting" not in published


async def test_a_handle_without_a_brushing_state_is_asked_for_its_handle_state_only():
    c = _coordinator(
        {CHAR_HANDLE_STATE: bytes([HANDLE_STATE_RUNNING])},
        live_chars=[CHAR_BATTERY_LEVEL, CHAR_HANDLE_STATE],
    )
    await c._report_state_first()

    assert c._protocol.batches == [[CHAR_HANDLE_STATE]]
    assert c.published[0]["handle_state_value"] == HANDLE_STATE_RUNNING


async def test_no_answer_publishes_nothing_and_stays_initializing():
    c = _coordinator({})
    await c._report_state_first()

    assert c.published == []
    assert c.data["_connecting"] is True


async def test_a_session_held_from_the_last_link_waits_for_the_connect_read():
    c = _coordinator(RUNNING, data={"brushing_state": "on"})
    await c._report_state_first()

    assert c._protocol.batches == []
    assert c.published == []


async def test_the_state_is_published_before_the_clock_and_the_connect_read():
    c = _coordinator(RUNNING)
    c._full_read_done = True
    c._pressure_tried_on_link = set()
    c._scanner_needs_eager_smp = lambda: False

    async def select():
        c.steps.append("select records")

    async def clock():
        c.steps.append("clock")

    async def notifications():
        return 0

    c._select_routine_records = select
    c._set_handle_clock = clock
    c._start_all_notifications = notifications
    await c._setup_classic_session()

    assert c.steps[:3] == ["publish", "select records", "clock"]
    assert c._protocol.batches == [
        [CHAR_HANDLE_STATE, CHAR_BRUSHING_STATE],
        list(LIVE_READ_CHARS),
    ]
