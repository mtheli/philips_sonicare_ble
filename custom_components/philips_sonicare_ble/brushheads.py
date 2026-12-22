"""Which brush head belongs to whom.

Several people can share one handle, each with a head of their own. The
handle files with every session the id of the head that was on it; who that
head belongs to is said here, once for all Sonicare entries, because a head
can move from one handle to another.

A session keeps only the head's id. Whose it is, is looked up when asked
for, so assigning a head also settles the sessions already brushed with it.

People are Home Assistant's persons, held by their id rather than by
entity id: renaming one changes nothing here.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import BRUSHHEAD_LIFETIME_S, DOMAIN

BRUSHHEADS_STORAGE_VERSION = 1
BRUSHHEADS_STORAGE_KEY = f"{DOMAIN}.brushheads"
_DATA_KEY = f"{DOMAIN}_brushheads"
PERSON_DOMAIN = "person"

_SERIAL = re.compile(r"[0-9A-F]{2}(:[0-9A-F]{2}){3,9}")


def normalize_serial(value: Any) -> str:
    """A head id as the sensors show it; ValueError for anything else."""
    serial = str(value).strip().upper().replace("-", ":")
    if not _SERIAL.fullmatch(serial) or not is_head(serial):
        raise ValueError(f"not a brush head serial: {value}")
    return serial


def is_head(serial: str | None) -> bool:
    """Whether a serial names a head: all zeros is what no tag reads as."""
    return bool(serial) and any(c not in "0:" for c in serial)


# ── Persons ─────────────────────────────────────────────────────────────────

def person_id(hass: HomeAssistant, entity_id: str) -> str | None:
    """The id of a person entity, or None where there is no such person."""
    ent = er.async_get(hass).async_get(entity_id)
    if ent is not None and ent.domain == PERSON_DOMAIN:
        return ent.unique_id
    state = hass.states.get(entity_id)
    if state is not None and state.domain == PERSON_DOMAIN:
        return state.attributes.get("id")
    return None


def person_entity(hass: HomeAssistant, pid: str | None) -> str | None:
    """The entity of a person by id, None once the person is gone."""
    if pid is None:
        return None
    entity_id = er.async_get(hass).async_get_entity_id(
        PERSON_DOMAIN, PERSON_DOMAIN, pid)
    if entity_id is not None:
        return entity_id
    return next((s.entity_id for s in hass.states.async_all(PERSON_DOMAIN)
                 if s.attributes.get("id") == pid), None)


class BrushHeadOwners:
    """The heads somebody said something about, by serial."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, BRUSHHEADS_STORAGE_VERSION, BRUSHHEADS_STORAGE_KEY)
        self._lock = asyncio.Lock()
        self._loaded = False
        # serial -> {"person": id or None, "not": [ids]}
        self.heads: dict[str, dict[str, Any]] = {}
        # What is known of the heads whichever handle they were on:
        # serial -> {"limit", "usage"}, each only once it was read.
        self.read: dict[str, dict[str, Any]] = {}
        # When something last changed: tells a card to ask again.
        self.updated: str | None = None

    async def async_load(self) -> None:
        async with self._lock:
            if self._loaded:
                return
            stored = await self._store.async_load() or {}
            self.heads = dict(stored.get("heads") or {})
            self.read = dict(stored.get("read") or {})
            self.updated = stored.get("updated")
            self._loaded = True

    async def _changed(self) -> None:
        self.updated = dt_util.utcnow().isoformat()
        await self._store.async_save(
            {"heads": self.heads, "read": self.read, "updated": self.updated})

    async def async_assign(self, serial: str, pid: str) -> None:
        held = self.heads.get(serial) or {}
        self.heads[serial] = {
            "person": pid, "not": [p for p in held.get("not", []) if p != pid]}
        await self._changed()

    async def async_exclude(self, serial: str, pid: str) -> None:
        """Note that a head is not this person's; whose it is stays open."""
        held = self.heads.get(serial) or {}
        owner = held.get("person")
        self.heads[serial] = {
            "person": None if owner == pid else owner,
            "not": sorted({*held.get("not", []), pid}),
        }
        await self._changed()

    async def async_clear(self, serial: str) -> None:
        """Forget what was said about a head, as if it were new."""
        if self.heads.pop(serial, None) is not None:
            await self._changed()

    async def async_note(self, usages: dict[str, int],
                         limits: dict[str, int] | None = None) -> bool:
        """Keep how long heads were used, and how long they last; whether it
        is news.

        For every brush alike: a head moved to another handle goes on
        wearing there, and the first knows nothing of it. The usage of a
        head only grows, so the most is the latest.
        """
        read = dict(self.read)
        for serial, usage in usages.items():
            if is_head(serial) and usage > read.get(serial, {}).get("usage", 0):
                read[serial] = {**read.get(serial, {}), "usage": usage}
        for serial, limit in (limits or {}).items():
            if is_head(serial) and limit:
                read[serial] = {**read.get(serial, {}), "limit": limit}
        if read == self.read:
            return False
        self.read = read
        await self._changed()
        return True

    def person(self, serial: str | None) -> str | None:
        """The person entity a head belongs to, or None."""
        held = self.heads.get(serial or "")
        return person_entity(self._hass, held.get("person")) if held else None

    def excluded(self, serial: str | None) -> list[str]:
        """The person entities a head was said not to belong to."""
        held = self.heads.get(serial or "") or {}
        found = (person_entity(self._hass, p) for p in held.get("not", []))
        return [e for e in found if e]

    def describe(self, sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Every head the sessions were brushed with, last used first."""
        heads: dict[str, dict[str, Any]] = {}
        for session in sessions:
            serial = session.get("brushhead_serial")
            if not is_head(serial):
                continue
            head = heads.setdefault(serial, {
                "serial": serial, "person": self.person(serial),
                "not_persons": self.excluded(serial),
                "sessions": 0, "last_used": None,
                "type": None,
                "usage": self.read.get(serial, {}).get("usage"),
            })
            # It can have been on another handle since: the most is the last.
            head["usage"] = max(
                filter(None, (head["usage"], session.get("brushhead_usage"))),
                default=None)
            head["type"] = head["type"] or session.get("brushhead_type")
            head["sessions"] += 1
            head["last_used"] = max(
                filter(None, (head["last_used"], session.get("started_at"))),
                default=None)
        for serial, head in heads.items():
            limit = self.read.get(serial, {}).get("limit") or BRUSHHEAD_LIFETIME_S
            head["wear"] = (None if head["usage"] is None else
                            min(round(head["usage"] / limit * 100, 1), 100.0))
        return sorted(heads.values(), key=lambda h: h["last_used"] or "",
                      reverse=True)


async def async_get_owners(hass: HomeAssistant) -> BrushHeadOwners:
    """The one list of heads, loaded on first use."""
    owners = hass.data.get(_DATA_KEY)
    if owners is None:
        owners = hass.data[_DATA_KEY] = BrushHeadOwners(hass)
    await owners.async_load()
    return owners


async def async_remove_owners(hass: HomeAssistant) -> None:
    """Delete the list, with the last Sonicare entry."""
    hass.data.pop(_DATA_KEY, None)
    await Store(hass, BRUSHHEADS_STORAGE_VERSION,
                BRUSHHEADS_STORAGE_KEY).async_remove()
