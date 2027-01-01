"""The sessions a handle has kept, collected one connect at a time.

A handle files every session it runs and keeps a few hundred of them. The
integration reads the newest as it ends; this keeps the rest - the ones run
while nobody was connected, and the ones from before the integration was set
up - in a store of their own, so they can be listed and counted.

What is held here is what the handle filed, and only that. Each id is asked
for once; an id the handle cannot answer for (overwritten, or not a session
record) is noted and not asked for again.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import BRUSHING_PER_DAY_S, DOMAIN, HANDLE_CLOCK_DATE_MIN

if TYPE_CHECKING:
    from .classic_protocol import StoredHead

HISTORY_STORAGE_VERSION = 1
HISTORY_SAVE_DELAY = 5
# How many sessions the list sensor shows; the store keeps all of them.
HISTORY_LIST_LENGTH = 30
# The newest-session id of a handle that has filed nothing yet.
NO_SESSION_ID = 0xFFFF
# Connects in a row a session may go unanswered before it is given up on.
UNANSWERED_LIMIT = 3
# The same for the brush head of a session held already.
HEAD_TRIES_LIMIT = 3
# Kept with a session, but nobody's business outside: the handle's raw stamp,
# and the id of the person it was given to (handed out as an entity instead).
_PRIVATE = frozenset({"timestamp", "person_id"})


def history_storage_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}.sessions"


async def async_remove_history(hass: HomeAssistant, entry_id: str) -> None:
    await Store(hass, HISTORY_STORAGE_VERSION, history_storage_key(entry_id)).async_remove()


def _begun(session: dict[str, Any]) -> float:
    """When a date-stamped session began: its start where one was worked
    out - a stamp on a clock set wrong is put right there - else its stamp."""
    started = session.get("started_at")
    if isinstance(started, str):
        try:
            return datetime.fromisoformat(started).timestamp()
        except ValueError:
            pass
    return session["timestamp"]


def _dated(session: dict[str, Any]) -> bool:
    stamp = session.get("timestamp")
    return isinstance(stamp, int) and stamp >= HANDLE_CLOCK_DATE_MIN


def _public(session: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in session.items() if k not in _PRIVATE}


def compact(record: dict[str, Any]) -> dict[str, Any]:
    """What is kept of a session: the reading, not how it was fetched."""
    out = {
        "session_id": record.get("session_id"),
        "started_at": record.get("started_at"),
        "time_source": record.get("time_source"),
        "duration": record.get("duration"),
        "routine_length": record.get("routine_length"),
        "brushing_mode": record.get("brushing_mode"),
        "intensity": record.get("intensity"),
        # The handle's own stamp, kept to judge the record below it by: a
        # stamp on a count from zero is only placed while the counts keep
        # falling towards older sessions.
        "timestamp": record.get("timestamp"),
    }
    if record.get("clock_off_seconds"):
        out["clock_off_seconds"] = record["clock_off_seconds"]
    pressure = record.get("pressure") or {}
    if "too_high_seconds" in pressure:
        out["pressure_seconds"] = pressure["too_high_seconds"]
    return out


class SessionHistory:
    """The stored sessions of one handle, and which ids are still to fetch."""

    # Per session, how often its brush head could not be had. Replaced, never
    # changed in place.
    head_tries: dict[int, int] = {}
    # The oldest session the handle still kept when last asked for heads:
    # what is older will never get one.
    heads_from: int = 0
    # When a session was last given to somebody. The count of sessions stays
    # the same then, so this is what tells a card to ask again.
    updated_at: str | None = None
    # When the brush head was changed, and when that was said. Only for a
    # handle that cannot tell one head from the next.
    head_changed_at: datetime | None = None
    head_noted_at: datetime | None = None
    # The newest session held when it was noted, None without any.
    head_noted_sid: int | None = None

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, Any]] = Store(
            hass, HISTORY_STORAGE_VERSION, history_storage_key(entry_id)
        )
        self.sessions: dict[int, dict[str, Any]] = {}
        # Ids the handle could not answer for. Not asked again while they
        # stay inside the range it reports.
        self.missing: set[int] = set()
        # How many connects in a row each id went unanswered. At
        # UNANSWERED_LIMIT it moves to ``missing``: a handle that never
        # answers for one session would otherwise be asked on every connect,
        # and the ones below it never.
        self.unanswered: dict[int, int] = {}
        # The ids in ``missing`` that got there by going unanswered, not by
        # the handle saying it does not keep them.
        self.given_up: set[int] = set()
        # Sessions from before the handle started its numbers over.
        self.archived: list[dict[str, Any]] = []
        # The newest id the handle reported when collecting began. Everything
        # up to it was on the handle before; going back through it is filling
        # the history, not news an automation should hear about one by one.
        self.known_up_to: int | None = None
        self._reset_suspected = False

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self.sessions = {
            int(k): v for k, v in (stored.get("sessions") or {}).items()
        }
        self.missing = {int(i) for i in stored.get("missing") or []}
        self.unanswered = {
            int(k): int(v) for k, v in (stored.get("unanswered") or {}).items()
        }
        self.given_up = {int(i) for i in stored.get("given_up") or []}
        self.archived = list(stored.get("archived") or [])
        self.head_tries = {
            int(k): int(v) for k, v in (stored.get("head_tries") or {}).items()
        }
        self.heads_from = int(stored.get("heads_from") or 0)
        known = stored.get("known_up_to")
        self.known_up_to = known if isinstance(known, int) else None
        updated = stored.get("updated_at")
        self.updated_at = updated if isinstance(updated, str) else None
        if head := stored.get("head_changed"):
            self.head_changed_at = datetime.fromisoformat(head["at"])
            self.head_noted_at = datetime.fromisoformat(head["noted_at"])
            self.head_noted_sid = head.get("noted_sid")
        # Sessions kept by a version that gave them no name yet.
        nameless = [s for s in self._all() if not s.get("session_uid")]
        for session in nameless:
            session["session_uid"] = uuid4().hex
        if nameless:
            self.save()

    def _all(self) -> list[dict[str, Any]]:
        """Every session held, also those from before the numbers restarted."""
        return [*self.sessions.values(), *self.archived]

    def _data_to_save(self) -> dict[str, Any]:
        return {
            "sessions": {str(k): v for k, v in sorted(self.sessions.items())},
            "missing": sorted(self.missing),
            "unanswered": {str(k): v for k, v in sorted(self.unanswered.items())},
            "given_up": sorted(self.given_up),
            "archived": self.archived,
            "known_up_to": self.known_up_to,
            "head_tries": {str(k): v for k, v in sorted(self.head_tries.items())},
            "heads_from": self.heads_from,
            "updated_at": self.updated_at,
            "head_changed": {
                "at": self.head_changed_at.isoformat(),
                "noted_at": self.head_noted_at.isoformat(),
                "noted_sid": self.head_noted_sid,
            } if self.head_changed_at and self.head_noted_at else None,
        }

    def save(self) -> None:
        self._store.async_delay_save(self._data_to_save, HISTORY_SAVE_DELAY)

    async def async_flush(self) -> None:
        await self._store.async_save(self._data_to_save())

    # ── What to fetch ───────────────────────────────────────────────────────

    def outstanding(self, latest: int | None, count: int | None) -> list[int]:
        """The ids the handle keeps that are not here yet, newest first.

        Newest first because each record is judged against the one above it
        (see ``chain_reference``), and because the newest are the ones
        anybody looks at.

        A handle that reports a newest id below ids already held was reset
        (or replaced): its numbers start over, and the ones held describe
        sessions the handle no longer has. Those are kept - they still
        happened - but the new numbers are fetched as they come.
        """
        # 0xFFFF is what a handle reports before it has filed anything, for
        # instance right after a reset - not a session number.
        if not isinstance(latest, int) or latest <= 0 or latest >= NO_SESSION_ID:
            return []
        # A handle that says it keeps no sessions has none to hand out, and
        # asking for one only runs into the timeout on every connect.
        if count == 0:
            return []
        if not isinstance(count, int) or count < 0:
            count = 1
        if self.sessions and latest < max(self.sessions):
            # Taken as a reset only when the next connect says the same: a
            # single low reading - the counter of another kind of record,
            # one read cut short - would otherwise fetch everything again.
            if not self._reset_suspected:
                self._reset_suspected = True
                return []
            self._archive()
        self._reset_suspected = False
        if self.known_up_to is None:
            self.known_up_to = latest
            self.save()
        lowest = max(1, latest - count + 1)
        # Ids gone out of the range are no longer worth remembering as gaps.
        self.missing = {i for i in self.missing if lowest <= i <= latest}
        self.unanswered = {
            i: n for i, n in self.unanswered.items() if lowest <= i <= latest
        }
        self.given_up &= self.missing
        return [
            sid for sid in range(latest, lowest - 1, -1)
            if sid not in self.missing and sid not in self.sessions
        ]

    def _archive(self) -> None:
        """Set aside what was held under the numbers a reset handle reuses."""
        self.archived.extend(s for s in self.sessions.values() if s.get("started_at"))
        self.sessions = {}
        self.missing = set()
        self.unanswered = {}
        self.given_up = set()
        self.head_tries = {}
        # The new numbers are taken as found, like those of a new handle.
        self.known_up_to = None
        if self.head_noted_sid is not None:
            self.head_noted_sid = 0
        self.save()

    def is_news(self, sid: int) -> bool:
        """Whether a session ran after collecting began - one missed, not
        one from before."""
        return self.known_up_to is not None and sid > self.known_up_to

    def nearest_above(self, sid: int) -> int | None:
        return next((i for i in sorted(self.sessions) if i > sid), None)

    def chain_reference(self, sid: int) -> tuple[bool, int | None]:
        """Whether a count stamp on ``sid`` can be placed, and below what.

        A handle's clock counting from zero restarts after a flat battery,
        and the sessions stamped before that keep the old count. Nothing in
        a stamp says which count it is on - but sessions follow each other,
        so a session's stamp cannot be above the one filed after it. Where
        it is, the count changed in between, and this session and everything
        older on a count cannot be placed.

        Returns ``(placeable, ceiling)``: the stamp of the session above, or
        None where there is none held to judge by (then the clock is).
        """
        # The nearest one held above, across ids the handle had nothing
        # under: judged against the clock instead, a stamp from before a
        # reset below such a gap would pass for one on the current count.
        above_id = self.nearest_above(sid)
        above = self.sessions.get(above_id) if above_id is not None else None
        if above is None:
            return True, None
        stamp = above.get("timestamp")
        if not isinstance(stamp, int):
            return True, None
        if stamp >= HANDLE_CLOCK_DATE_MIN:
            # The one above is on the date; this one is either too, or on
            # the count the clock was set from - for the clock basis to say.
            return True, None
        if above.get("started_at") is None:
            # The one above is on a count nobody could place: so is this.
            return False, None
        return True, stamp

    # Slack for a start worked out from a count against the dated sessions
    # around it: the count and the date may be a second or two apart.
    BOUND_SLACK_S = 60

    def fits_between(self, sid: int, started_at: str | None, duration: int) -> bool:
        """Whether a start lies between the date-stamped sessions around it.

        A session cannot have begun before the one filed below it ended, nor
        ended after the one above it began. Only sessions stamped with the
        date are taken as bounds - they need no working out.
        """
        if not started_at:
            return True
        start = datetime.fromisoformat(started_at).timestamp()
        below = next((self.sessions[i] for i in sorted(self.sessions, reverse=True)
                      if i < sid and _dated(self.sessions[i])), None)
        above = next((self.sessions[i] for i in sorted(self.sessions)
                      if i > sid and _dated(self.sessions[i])), None)
        if below and start < (_begun(below) + (below.get("duration") or 0)
                              - self.BOUND_SLACK_S):
            return False
        if above and start + duration > _begun(above) + self.BOUND_SLACK_S:
            return False
        return True

    # ── Holding them ────────────────────────────────────────────────────────

    def add(self, record: dict[str, Any]) -> bool:
        """Keep a session. Returns whether it is new."""
        sid = record.get("session_id")
        if not isinstance(sid, int):
            return False
        kept = compact(record)
        held = self.sessions.get(sid)
        if held is not None:
            # A placed start, or a pressure reading, is not given up for a
            # later fetch without one.
            if kept.get("started_at") is None and "clock_off_seconds" in held:
                kept["clock_off_seconds"] = held["clock_off_seconds"]
            for key in ("started_at", "time_source", "pressure_seconds"):
                if kept.get(key) is None and held.get(key) is not None:
                    kept[key] = held[key]
            # Asked for on its own, after the record: no fetch of the record
            # has it. The key alone says it was asked for.
            for key in ("brushhead_serial", "brushhead_usage", "brushhead_type",
                        "brushhead_source", "session_uid", "person_id"):
                if key in held:
                    kept[key] = held[key]
            if kept == held:
                return False
        # A name of its own: the handle's numbers start over after a reset.
        kept.setdefault("session_uid", uuid4().hex)
        self.sessions[sid] = kept
        self.missing.discard(sid)
        self.unanswered.pop(sid, None)
        self.given_up.discard(sid)
        self.save()
        return held is None

    # ── Whose it was ────────────────────────────────────────────────────────

    def assign(self, uid: str, person_id: str | None) -> bool:
        """Give a session to a person; None takes that back.

        Returns whether that changed anything. LookupError where no session
        held goes by that name.
        """
        session = next((s for s in self._all() if s.get("session_uid") == uid), None)
        if session is None:
            raise LookupError(uid)
        if session.get("person_id") == person_id:
            return False
        if person_id is None:
            del session["person_id"]
        else:
            session["person_id"] = person_id
        self.touch()
        return True

    def assigned(self, uid: str | None) -> str | None:
        """The id of the person a session was given to, or None."""
        if uid is None:
            return None
        return next((s.get("person_id") for s in self._all()
                     if s.get("session_uid") == uid), None)

    @property
    def assigned_people(self) -> set[str]:
        return {s["person_id"] for s in self._all() if s.get("person_id")}

    def touch(self) -> None:
        """Note that whose sessions are whose has changed."""
        self.updated_at = datetime.now(timezone.utc).isoformat()
        self.save()

    # ── The brush head of each ──────────────────────────────────────────────

    def heads_outstanding(self, latest: int | None, count: int | None) -> list[int]:
        """The sessions held whose head was not asked for yet, newest first.

        Only those the handle still keeps. A session without a head read is
        not among them: it has the key, with None.
        """
        if (not isinstance(latest, int) or not 0 < latest < NO_SESSION_ID
                or not isinstance(count, int) or count <= 0):
            return []
        lowest = max(1, latest - count + 1)
        self.heads_from = lowest
        return [sid for sid in self._without_head() if lowest <= sid <= latest]

    def _without_head(self) -> list[int]:
        return [
            sid for sid in sorted(self.sessions, reverse=True)
            if "brushhead_serial" not in self.sessions[sid]
            and self.head_tries.get(sid, 0) < HEAD_TRIES_LIMIT
        ]

    @property
    def heads_waiting(self) -> int:
        """How many heads are still to be asked for, also while the brush sleeps."""
        return sum(1 for sid in self._without_head() if sid >= self.heads_from)

    def set_brushhead(self, sid: int, head: StoredHead | None,
                      watched: StoredHead | None = None) -> None:
        """Note the head of a session held; None where the handle read none.

        With its serial how long it had been used by then, and its kind.
        ``watched`` is the head read live during the session. It fills in
        for a record without one, and is marked as such; its usage can be
        missing, or be from the start of the session.
        """
        if sid not in self.sessions:
            return
        noted: dict[str, Any] = {"brushhead_serial": None}
        if head is not None:
            noted = {"brushhead_serial": head.serial,
                     "brushhead_usage": head.usage,
                     "brushhead_type": head.kind}
        elif watched:
            noted = {"brushhead_serial": watched.serial, "brushhead_source": "live"}
            if watched.usage:
                noted["brushhead_usage"] = watched.usage
        self.sessions[sid] = {**self.sessions[sid], **noted}
        self.head_tries = {k: n for k, n in self.head_tries.items() if k != sid}
        self.save()

    def note_head_failed(self, sid: int) -> None:
        self.head_tries = {**self.head_tries, sid: self.head_tries.get(sid, 0) + 1}
        self.save()

    # ── A head the handle knows nothing of ──────────────────────────────────

    def set_head_changed(self, at: datetime) -> None:
        """Note that the brush head was changed at ``at``."""
        self.head_changed_at = at.astimezone(timezone.utc)
        self.head_noted_at = datetime.now(timezone.utc)
        self.head_noted_sid = max(self.sessions, default=None)
        self.save()

    def head_usage(self) -> int | None:
        """The seconds brushed since the head was changed, None without a change.

        For a change before the first session held, the days in between count
        as brushed the usual twice - but never days after it was noted, which
        would wear a head nobody brushes with.
        """
        changed, noted = self.head_changed_at, self.head_noted_at
        if changed is None or noted is None:
            return None
        used = 0
        first: datetime | None = None
        since = False

        def count(session: dict[str, Any]) -> None:
            nonlocal used, first, since
            if started := session.get("started_at"):
                begun = datetime.fromisoformat(started)
                first = min(first or begun, begun)
                since = begun >= changed
            # One without a start follows the one filed before it.
            if since:
                used += session.get("duration") or 0

        for session in self.archived:
            count(session)
        since = False
        for sid, session in sorted(self.sessions.items()):
            # Newer than the change, whatever the clock of the handle says.
            if self.head_noted_sid is not None and sid > self.head_noted_sid:
                since = True
            count(session)
        untold = (min(first or noted, noted) - changed).total_seconds()
        return used + round(max(0.0, untold) / 86400 * BRUSHING_PER_DAY_S)

    def mark_missing(self, sid: int) -> None:
        self.missing.add(sid)
        self.unanswered.pop(sid, None)
        self.save()

    def forget_skipped(self) -> list[int]:
        """Take back every id given up on or reported as not kept.

        They are asked for again on the next fetch. Returns them, newest
        first.
        """
        ids = sorted(self.missing | set(self.unanswered), reverse=True)
        if self.head_tries:
            self.head_tries = {}
            self.save()
        if ids:
            self.missing = set()
            self.unanswered = {}
            self.given_up = set()
            self.save()
        return ids

    def note_unanswered(self, sid: int) -> bool:
        """Count a connect on which ``sid`` went unanswered.

        Returns True when that was the last allowed one: the id is then
        given up on and not asked for again.
        """
        count = self.unanswered.get(sid, 0) + 1
        if count >= UNANSWERED_LIMIT:
            self.given_up.add(sid)
            self.mark_missing(sid)
            return True
        self.unanswered[sid] = count
        self.save()
        return False

    def recent(self, limit: int = HISTORY_LIST_LENGTH) -> list[dict[str, Any]]:
        """The newest sessions that have a start, newest first."""
        placed = [s for s in self.sessions.values() if s.get("started_at")]
        placed += self.archived
        placed.sort(key=lambda s: s["started_at"], reverse=True)
        # Without the name either: it is there for get_sessions, to say which
        # session is meant, and only makes the list longer here.
        return [
            {k: v for k, v in _public(s).items() if k != "session_uid"}
            for s in placed[:limit]
        ]

    def between(self, start: datetime | None = None,
                end: datetime | None = None) -> list[dict[str, Any]]:
        """The sessions with a start from ``start`` up to ``end``, oldest first.

        All of them, not only the newest the sensor lists - including those
        kept from before the handle started its numbers over. ``end`` is
        excluded, as in a calendar's events.
        """
        out = []
        for s in self._all():
            if not s.get("started_at"):
                continue
            at = datetime.fromisoformat(s["started_at"])
            if (start is None or at >= start) and (end is None or at < end):
                out.append((at, s))
        out.sort(key=lambda pair: pair[0])
        return [_public(s) for _, s in out]

    @property
    def placed_count(self) -> int:
        return (sum(1 for s in self.sessions.values() if s.get("started_at"))
                + len(self.archived))

    @property
    def newest_start(self) -> datetime | None:
        recent = self.recent(1)
        if not recent:
            return None
        return datetime.fromisoformat(recent[0]["started_at"]).astimezone(timezone.utc)
