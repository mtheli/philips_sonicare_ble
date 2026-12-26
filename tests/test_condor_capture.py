"""The Condor ports in a GATT capture, without what identifies the unit."""

from __future__ import annotations

import json
from typing import Any

from custom_components.philips_sonicare_ble import capture

from .test_condor_link import DictLink

SERIAL = "00002a25-0000-1000-8000-00805f9b34fb"
MAC = "24:E5:AA:12:34:56"
SERIAL_TEXT = b"SN123456789"

PRODUCTS: dict[str, dict[str, Any]] = {
    "0": {
        "sub": {"subscriptions": [{"product": "1", "port": "Battery"}]},
        "echo": {"int": 0, "string": ""},
        "echo.b": {"raw": "00"},
    },
    "1": {
        "Sonicare": {"mode": 2},
        "device": {"serial": "SN123456789", "mac": MAC},
        "SessionStorage.b": {"raw": "00"},
    },
}


async def test_async_read_condor_lists_every_port_and_reads_props():
    link = DictLink(PRODUCTS)
    await link.open()
    condor = await capture.async_read_condor(link)

    assert set(condor) == {"0", "1"}
    assert condor["0"]["name"] == "Product 0"
    ports_0 = condor["0"]["ports"]
    assert ports_0["sub"] is None
    assert ports_0["echo.b"] is None
    assert ports_0["echo"] == {"int": 0, "string": ""}
    ports_1 = condor["1"]["ports"]
    assert ports_1["SessionStorage.b"] is None
    assert ports_1["Sonicare"] == {"mode": 2}


async def test_scrub_condor_blanks_serial_and_mac():
    link = DictLink(PRODUCTS)
    await link.open()
    condor = await capture.async_read_condor(link)
    values = {SERIAL: SERIAL_TEXT}

    scrubbed = capture.scrub_condor(condor, values, [MAC])
    text = json.dumps(scrubbed)

    assert SERIAL_TEXT.decode() not in text
    assert MAC not in text
    assert scrubbed["1"]["ports"]["Sonicare"] == {"mode": 2}


async def test_serials_are_blanked_where_gatt_does_not_have_them():
    condor = {"1": {"name": "Product 1", "ports": {
        "device": {"serial": "AB12345678", "type": "HX6600"},
        "BrushHead": {"SerialNumber": [4, 80, 109, 210, 174, 34, 145], "RingId": 2},
    }}}

    ports = capture.scrub_condor(condor, {}, [])["1"]["ports"]

    assert ports["device"] == {"serial": "0000000000", "type": "HX6600"}
    assert ports["BrushHead"] == {"SerialNumber": [0] * 7, "RingId": 2}


async def test_the_subscription_table_is_listed_but_not_asked_for():
    link = DictLink(PRODUCTS)
    await link.open()
    asked, get_props = [], link.get_props

    async def noting(prod, port, *args, **kwargs):
        asked.append((prod, port))
        return await get_props(prod, port, *args, **kwargs)

    link.get_props = noting
    await capture.async_read_condor(link)
    assert ("0", "sub") not in asked and ("0", "echo") in asked
