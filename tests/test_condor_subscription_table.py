"""The handle's subscription table is never read (#73).

Asked for ``0/sub`` after our own subscribes, an HX6600 does not answer and the
link drops about 6 s after connecting.
"""
from __future__ import annotations

from .test_condor_link import DictLink


async def test_read_all_ports_never_asks_for_sub():
    link = DictLink({
        "0": {"sub": {"subscriptions": []}, "echo": {"int": 0}},
        "1": {"Sonicare": {"mode": 2}},
    })
    await link.open()
    asked, get_props = [], link.get_props

    async def noting(prod, port, *args, **kwargs):
        asked.append((prod, port))
        return await get_props(prod, port, *args, **kwargs)

    link.get_props = noting
    await link.read_all_ports()
    assert asked == [("0", "echo"), ("1", "Sonicare")]
