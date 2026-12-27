"""Condor protocol implementation for newer Sonicare models.

`Condor` is the ASCII string these devices advertise in their
manufacturer-data (Philips Company ID 477). Confirmed on Sonicare
HX742X / Series 7100 running firmware 1.8.20.0.

This module is the message half of the protocol: products, ports,
properties, change indications, and how they map onto the integration's
data keys. Exchanging the messages with the device — over BLE the V4
handshake, framing and acks — is the job of a ``CondorLink``
(``condor_link.py``). By default the link is a ``CondorBleLink`` on the
transport passed in.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from .classic_protocol import (
    StoredHead,
    decode_brushhead_record,
    decode_pressure_summary,
    decode_session_record,
)
from .condor_adapter import (
    IDENTITY_PORT,
    condor_brushing_modes,
    map_port_props,
    map_sensor_frame,
)
from .condor_link import (  # noqa: F401 — re-exported for callers and tests
    MSG_CHANGE_IND,
    MSG_CHANGE_IND_RESP,
    MSG_GENERIC_RESP,
    MSG_GET_PORTS,
    MSG_GET_PRODS,
    MSG_GET_PROPS,
    MSG_INITIALIZE_REQ,
    MSG_INITIALIZE_RESP,
    MSG_PUT_PROPS,
    MSG_SUBSCRIBE,
    MSG_UNSUBSCRIBE,
    RESPONSE_TIMEOUT,
    STATUS_NAMES,
    STATUS_OK,
    SUBSCRIBE_TIMEOUT_SECS,
    CondorBleLink,
    CondorLink,
    status_name,
)
from .const import (
    BRUSHING_MODES,
    HANDLE_CLOCK_DATE_MIN,
    SESSION_RECORD_BRUSHHEAD,
    SESSION_RECORD_PRESSURE_SUMMARY,
    SESSION_RECORD_ROUTINE,
    is_condor_kids_model,
)
from .exceptions import TransportError
from .protocol import SonicareProtocol, UpdateCallback
from .transport import SonicareTransport

_LOGGER = logging.getLogger(__name__)

# Default port subscription set. Confirmed live on HX742X 2026-04-23:
# Sonicare + RoutineStatus are chatty during sessions; Battery / BrushHead /
# SessionStorage fire only on change.
DEFAULT_SUBSCRIBE_PORTS: tuple[tuple[str, str], ...] = (
    ("1", "Sonicare"),
    ("1", "RoutineStatus"),
    ("1", "Battery"),
    ("1", "BrushHead"),
    ("1", "SessionStorage"),
)

STORAGE_PORT = "SessionStorage"
STORAGE_DATA_PORT = "SessionStorage.b"
# What the port reports as ``Control`` once a record has been sent.
STORAGE_SENT = 128
# The layout version each kind of record was measured in. Another version is
# another layout, and is not decoded on the strength of this one.
STORAGE_VERSIONS = {
    SESSION_RECORD_ROUTINE: 2,
    SESSION_RECORD_PRESSURE_SUMMARY: 1,
    SESSION_RECORD_BRUSHHEAD: 3,
}
# The Sonicare for Kids HX6600 files its routine record as version 0: stamp, id,
# duration and length sit where they do in version 2, but the stamp is taken
# after the session, not at its start. Measured on one session (#73): seen from
# 22:19:31 to 22:20:05 UTC, 34 s, stamped 22:20:11. So a start counted back from
# it is late by the seconds until filing, and by any pause.
STORAGE_VERSION_KIDS_ROUTINE = 0
# Where the position in RoutineIDs and the routine id sit in a routine record,
# chunk byte counted.
CONDOR_RECORD_POSITION_AT = 11
CONDOR_RECORD_ROUTINE_ID_AT = 13
# A record follows its request within a tenth of a second on the handle.
STORAGE_RECORD_TIMEOUT = 3.0


class CondorProtocol(SonicareProtocol):
    """Port reads, writes and change indications over a ``CondorLink``."""

    def __init__(
        self, transport: SonicareTransport, link: CondorLink | None = None,
    ) -> None:
        super().__init__(transport)
        self._link: CondorLink = link if link is not None else CondorBleLink(transport)
        self._live_callback: UpdateCallback | None = None

        # Ports currently under Subscribe. Tracked so stop_live_updates can
        # clean up symmetrically regardless of which set was requested.
        self._subscribed_ports: list[tuple[str, str]] = []
        # Ports whose values came with their subscribe on this link, and what
        # was reported while an answer was awaited: that is the newer of two.
        self._answered_ports: set[tuple[str, str]] = set()
        self._reported: dict[tuple[str, str], dict[str, Any]] | None = None

        # What the last refresh_all enumerated, keyed by product id, plus
        # whether that enumeration ran to completion. Both only mean anything
        # together: a run that lost the link halfway produces a truncated map
        # that is indistinguishable from a genuinely smaller handle, so callers
        # must check the flag before believing the map.
        self.enumerated_ports: dict[str, list[str]] = {}
        self.enumeration_complete: bool = False

        # Stored sessions. Whether the pressure summary is asked for with
        # each record (set by the coordinator: only a handle with a pressure
        # sensor keeps one), why the last fetch came back empty, and the
        # record transfer being waited for, if any.
        self.pressure_records = False
        self.record_timeout = STORAGE_RECORD_TIMEOUT
        self.last_fetch_outcome: str | None = None
        self._storage_wait: dict[str, Any] | None = None
        self._storage_data_subscribed = False

    @property
    def _connected(self) -> bool:
        return self._link.is_open

    # --- Session lifecycle -------------------------------------------------

    async def connect(self) -> None:
        """Open the link's session (over BLE: the Condor V4 handshake)."""
        await self._link.open()

    def invalidate_session(self) -> None:
        """Forget the open session without touching the link.

        When a link drops, the transport drops its notification registrations
        on its own — this drops the session state on both layers,
        synchronously, so ``connect()`` cannot short-circuit on a session that
        ended with the previous link. Safe to call at any time, including when
        no session was ever open.
        """
        self._set_live_callback(None)
        self._subscribed_ports = []
        self._storage_data_subscribed = False
        self._answered_ports = set()
        self._reported = None
        self.enumerated_ports = {}
        self.enumeration_complete = False
        self._link.invalidate()

    async def disconnect(self) -> None:
        """Tear down the session. The BLE link itself is the transport's
        concern — disconnect is idempotent."""
        self._set_live_callback(None)
        self._subscribed_ports = []
        self._storage_data_subscribed = False
        self._answered_ports = set()
        self._reported = None
        self.enumerated_ports = {}
        self.enumeration_complete = False
        await self._link.close()

    def _set_live_callback(self, callback: UpdateCallback | None) -> None:
        self._live_callback = callback
        self._link.set_change_handler(
            self._on_change_indication
            if callback is not None or self._storage_wait is not None else None
        )

    # --- Property discovery -------------------------------------------------

    async def discover_products(self) -> list[str]:
        """List product IDs the device exposes.

        GetProds returns a JSON object keyed by product id (``"0"`` is
        firmware/OTA, ``"1"`` is the toothbrush functions on HX742X).
        """
        if not self._connected:
            raise TransportError("Condor session not established")
        status, data = await self._link.get_prods()
        if status != STATUS_OK:
            raise TransportError(
                f"GetProds failed: {status_name(status)}"
            )
        return list(data.keys()) if isinstance(data, dict) else []

    async def discover_ports(self, product_id: str) -> list[str]:
        """List port names for a product.

        GetPorts returns a JSON array. Port names are case-sensitive on
        the device (e.g. ``Sonicare``, ``RoutineStatus``, ``SensorData.b``)
        — lower-casing them produces empty GetProps bodies, not errors.
        """
        if not self._connected:
            raise TransportError("Condor session not established")
        status, data = await self._link.get_ports(product_id)
        if status != STATUS_OK:
            raise TransportError(
                f"GetPorts({product_id}) failed: {status_name(status)}"
            )
        if not isinstance(data, list):
            # A JSON object here is a late answer to an earlier request that
            # timed out, not a port list. Treating it as "no ports" would make
            # an aborted enumeration look like a complete, empty one.
            raise TransportError(
                f"GetPorts({product_id}) returned no port list"
            )
        return [p for p in data if isinstance(p, str)]

    async def get_props(
        self, product_id: str, port: str, timeout: float = RESPONSE_TIMEOUT,
    ) -> dict[str, Any]:
        """Read all properties of a single port.

        Returns the parsed JSON object from the device. NoSuchPort /
        NoSuchProduct status raises ``TransportError``; unknown-port
        names silently return an empty dict, which is how the device
        reports a lower-cased port name.
        """
        if not self._connected:
            raise TransportError("Condor session not established")
        status, data = await self._link.get_props(product_id, port, timeout=timeout)
        if status != STATUS_OK:
            raise TransportError(
                f"GetProps({product_id}/{port}) failed: {status_name(status)}"
            )
        return data if isinstance(data, dict) else {}

    async def put_props(
        self, product_id: str, port: str, props: dict[str, Any],
    ) -> bool:
        """Write properties to a port. Returns True on a NoError response."""
        if not self._connected:
            raise TransportError("Condor session not established")
        status, _ = await self._link.put_props(product_id, port, props)
        if status != STATUS_OK:
            _LOGGER.debug(
                "Condor PutProps(%s/%s) status=%s", product_id, port, status_name(status),
            )
        return status == STATUS_OK

    # --- Change indications -------------------------------------------------

    def _on_change_indication(
        self, product_id: str, port: str, props: dict[str, Any] | bytes,
    ) -> None:
        """Map one change indication and fan the delta out to the callback.

        Binary ``*.b`` streaming ports never go through the JSON adapter:
        ``SensorData.b`` is decoded by ``map_sensor_frame``, other binary
        ports are noted at debug level and dropped.
        """
        wait = self._storage_wait
        if wait is not None and port == STORAGE_DATA_PORT and isinstance(props, bytes):
            wait["pieces"].append(bytes(props))
            return
        if (wait is not None and port == STORAGE_PORT and isinstance(props, dict)
                and props.get("Control") == STORAGE_SENT
                and not wait["done"].done()):
            wait["done"].set_result(props.get("Version"))
        if self._reported is not None and isinstance(props, dict):
            self._reported.setdefault((product_id, port), {}).update(props)
        if self._live_callback is None:
            return
        if isinstance(props, bytes):
            if port == "SensorData.b":
                delta = map_sensor_frame(props)
                if delta:
                    try:
                        self._live_callback(delta)
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.exception("Condor sensor callback failed: %s", err)
                return
            _LOGGER.debug(
                "Condor ChangeInd binary port %s/%s (%dB) — skipped",
                product_id, port, len(props),
            )
            return
        delta = map_port_props(port, props)
        if not delta:
            return
        try:
            self._live_callback(delta)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Condor live callback failed: %s", err)

    # --- Stored sessions -----------------------------------------------------
    # The handle keeps its sessions on the SessionStorage port, by id and
    # kind. Measured on an HX742X: the session is chosen by putting ``ID``,
    # the kind by putting ``Type``, and putting ``Control`` 0 sends that
    # record. It arrives on ``SessionStorage.b`` - the same bytes a Classic
    # handle notifies, chunk byte first - and ``Control`` turning 128 on the
    # JSON port says it is complete. About a tenth of a second per record.

    async def fetch_stored_session(
        self, session_id: int | None = None, timeout: float | None = None,
        with_pressure: bool = False,
        abort: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch the handle's own record of a finished session.

        The same answer as the Classic fetch: the decoded routine record,
        with ``pressure`` where the handle keeps a pressure summary and it
        could be trusted. ``with_pressure`` is the Classic switch and is not
        what decides here - ``pressure_records`` is, as the handle's
        recording is not tied to a separate exchange on this protocol.

        ``last_fetch_outcome`` says why nothing came back. Never
        ``not_kept``: how this handle answers for an id it does not hold has
        not been seen, and a session marked missing is never asked for
        again.
        """
        self.last_fetch_outcome = "error"
        if timeout is None:
            timeout = self.record_timeout
        if not self._connected:
            return None
        if not await self._storage_ready():
            return None
        if session_id is None:
            props = await self.get_props("1", STORAGE_PORT)
            session_id = props.get("LatestID")
            if not isinstance(session_id, int):
                return None
        selected = SESSION_RECORD_ROUTINE
        try:
            status, answer = await self._link.put_props(
                "1", STORAGE_PORT, {"ID": session_id})
            if status != STATUS_OK:
                return None
            routine = await self._fetch_kind(SESSION_RECORD_ROUTINE, timeout)
            if routine is None:
                return None
            decoded = decode_session_record(routine, self.model, chunked=True)
            if decoded is None:
                self.last_fetch_outcome = "undecodable"
                _LOGGER.debug("Condor stored session %d: undecodable (%s)",
                              session_id, routine.hex())
                return None
            kids = is_condor_kids_model(self.model or "")
            if len(routine) > CONDOR_RECORD_ROUTINE_ID_AT:
                # The mode as the routine id, not as a position: the position
                # byte counts the handle's own slot list (RoutineIDs on the
                # Sonicare port), the id byte after the intensity names the
                # routine - measured on an HX742X, a 160 s session on slot 2
                # carries id 1 (White+), a 200 s one on slot 3 id 2 (Gum
                # Health), as RoutineIDs [0, 5, 1, 2, 0] maps them.
                # On the HX6600 position and id are the same for its two modes
                # (RoutineIDs [0, 1, 0]). Neither byte has been seen for
                # Extra Gentle yet; the position is taken.
                mode_id = routine[CONDOR_RECORD_POSITION_AT if kids
                                  else CONDOR_RECORD_ROUTINE_ID_AT]
                decoded["brushing_mode_value"] = mode_id
                names = condor_brushing_modes(self.model) or BRUSHING_MODES
                decoded["brushing_mode"] = names.get(mode_id)
            if decoded["session_id"] != session_id:
                # The record names its session. Another one is not this
                # session, whatever the reason.
                self.last_fetch_outcome = "other_session"
                _LOGGER.debug("Condor: asked for stored session %d, got %d",
                              session_id, decoded["session_id"])
                return None
            if kids:
                # Everything from here on takes the stamp for the start.
                decoded["timestamp"] = max(
                    0, decoded["timestamp"] - decoded["duration"])
            if decoded["timestamp"] < HANDLE_CLOCK_DATE_MIN:
                # A stamp on a count rather than the date needs the clock
                # it was taken on, read as close to the record as can be.
                try:
                    clock = (await self.get_props("1", "Sonicare")).get("HandleTime")
                    if isinstance(clock, int):
                        decoded["handle_clock"] = clock
                except TransportError as err:
                    _LOGGER.debug("Condor: could not read the handle clock: %s", err)
            self.last_fetch_outcome = "ok"
            if self.pressure_records and not (abort and abort()):
                selected = SESSION_RECORD_PRESSURE_SUMMARY
                try:
                    summary = await self._fetch_kind(
                        SESSION_RECORD_PRESSURE_SUMMARY, timeout)
                except TransportError as err:
                    # Measured just after a session ended: the record came,
                    # the request for the summary went unanswered. The
                    # record is not given up for it.
                    _LOGGER.debug("Condor: pressure summary of session %d "
                                  "not answered: %s", session_id, err)
                    summary = None
                if summary is not None:
                    pressure = decode_pressure_summary(
                        [summary], [], session_id, decoded["duration"])
                    if pressure is not None:
                        decoded["pressure"] = pressure
                # Whatever became of the summary, the record stands.
                self.last_fetch_outcome = "ok"
            _LOGGER.info(
                "Stored session %d: %ds of %ds, mode %s",
                decoded["session_id"], decoded["duration"],
                decoded["routine_length"], decoded["brushing_mode"] or "?",
            )
            return decoded
        finally:
            if selected != SESSION_RECORD_ROUTINE and self._connected:
                # The port's counters are reported for the kind selected;
                # the routine kind is what they are read under elsewhere.
                try:
                    await self._link.put_props(
                        "1", STORAGE_PORT, {"Type": SESSION_RECORD_ROUTINE})
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Condor: could not reselect the routine "
                                  "kind: %s", err)

    @asynccontextmanager
    async def brushhead_records(
        self, timeout: float | None = None,
    ) -> AsyncIterator[
            Callable[[int], Awaitable[tuple[str, StoredHead | None]]]]:
        """As on a Classic handle: which head stored sessions were brushed with."""
        if timeout is None:
            timeout = self.record_timeout

        async def _fetch(session_id: int) -> tuple[str, StoredHead | None]:
            if not self._connected or not await self._storage_ready():
                return "error", None
            status, _ = await self._link.put_props(
                "1", STORAGE_PORT, {"ID": session_id})
            if status != STATUS_OK:
                return "error", None
            self.last_fetch_outcome = "error"
            record = await self._fetch_kind(SESSION_RECORD_BRUSHHEAD, timeout)
            if record is None:
                return self.last_fetch_outcome, None
            try:
                return "ok", decode_brushhead_record([record])
            except ValueError as err:
                _LOGGER.debug("Condor stored session %d: %s", session_id, err)
                return "undecodable", None

        try:
            yield _fetch
        finally:
            if self._connected:
                try:
                    await self._link.put_props(
                        "1", STORAGE_PORT, {"Type": SESSION_RECORD_ROUTINE})
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Condor: could not reselect the routine "
                                  "kind: %s", err)

    async def _storage_ready(self) -> bool:
        """Whether a record sent now would be seen. Subscribes the data port.

        Both ports have to be subscribed: the record comes on the data
        port, the word that it is complete on the JSON one.
        """
        if ("1", STORAGE_PORT) not in self._subscribed_ports:
            _LOGGER.debug("Condor: %s not subscribed, no stored sessions",
                          STORAGE_PORT)
            return False
        if self._storage_data_subscribed:
            return True
        offered = self.enumerated_ports.get("1")
        if offered is not None and STORAGE_DATA_PORT not in offered:
            _LOGGER.debug("Condor: no %s port, no stored sessions",
                          STORAGE_DATA_PORT)
            return False
        status, _ = await self._link.subscribe("1", STORAGE_DATA_PORT)
        if status != STATUS_OK:
            _LOGGER.debug("Condor: %s subscribe failed: %s",
                          STORAGE_DATA_PORT, status_name(status))
            return False
        self._storage_data_subscribed = True
        self._subscribed_ports.append(("1", STORAGE_DATA_PORT))
        return True

    def _storage_version(self, kind: int) -> int | None:
        """The layout version this handle's records of a kind are read in."""
        if kind == SESSION_RECORD_ROUTINE and is_condor_kids_model(self.model or ""):
            return STORAGE_VERSION_KIDS_ROUTINE
        return STORAGE_VERSIONS.get(kind)

    async def _fetch_kind(self, kind: int, timeout: float) -> bytes | None:
        """One record of the session selected: the bytes, chunk byte first."""
        status, answer = await self._link.put_props(
            "1", STORAGE_PORT, {"Type": kind})
        if status != STATUS_OK:
            return None
        version = answer.get("Version") if isinstance(answer, dict) else None
        wait: dict[str, Any] = {
            "pieces": [], "done": asyncio.get_running_loop().create_future(),
        }
        # Armed before the request: the record can be on its way before the
        # answer to the request is.
        self._storage_wait = wait
        self._link.set_change_handler(self._on_change_indication)
        try:
            status, answer = await self._link.put_props(
                "1", STORAGE_PORT, {"Control": 0})
            if status != STATUS_OK:
                return None
            if version is None and isinstance(answer, dict):
                # The HX6600 names it here only (#73).
                version = answer.get("Version")
            try:
                done_version = await asyncio.wait_for(wait["done"], timeout)
            except TimeoutError:
                self.last_fetch_outcome = "timeout"
                _LOGGER.debug("Condor: record kind %d not completed in %.1fs "
                              "(%d piece(s))", kind, timeout, len(wait["pieces"]))
                return None
        finally:
            self._storage_wait = None
            if self._live_callback is None:
                self._link.set_change_handler(None)
        if isinstance(done_version, int):
            version = done_version
        pieces = wait["pieces"]
        if not pieces:
            self.last_fetch_outcome = "empty"
            return None
        if version != self._storage_version(kind):
            self.last_fetch_outcome = "undecodable"
            _LOGGER.debug("Condor: record kind %d in layout version %s, "
                          "not decoded", kind, version)
            return None
        # Every piece leads with its own number; the record runs on after
        # the first piece's.
        return pieces[0] + b"".join(p[1:] for p in pieces[1:])

    # --- Live sensor stream (pressure / temperature) ----------------------
    # The pressure/temperature telemetry rides the ``SensorData.b`` binary
    # port; it streams once the enable register on the ``SensorData`` JSON
    # port is set. Frames are decoded by ``map_sensor_frame`` inside
    # ``_on_change_indication`` and delivered through the change-indication
    # callback already registered by ``start_live_updates`` — the
    # ``callback`` argument (the Classic char signature) is accepted for
    # interface parity but unused here. How the stream is switched is the
    # link's business (see ``CondorLink.start_sensor_stream``).

    async def start_sensor_stream(
        self, enable_mask: int, callback: object = None,
    ) -> bool:
        """Switch the sensor stream on. Returns True if it is running."""
        if not self._connected:
            return False
        offered = self.enumerated_ports.get("1")
        if offered is not None and "SensorData" not in offered:
            # Same rule as _subscribe_candidates: a handle that never offered
            # the port (HX6600) would answer NoSuchPort on every session.
            _LOGGER.debug("Condor: no SensorData port — sensor stream skipped")
            return False
        return await self._link.start_sensor_stream(enable_mask)

    async def stop_sensor_stream(self) -> None:
        """Switch the sensor stream off. Best-effort — a transport teardown
        may already have ended it."""
        try:
            await self._link.stop_sensor_stream()
        except Exception:  # noqa: BLE001
            pass

    # --- SonicareProtocol surface ------------------------------------------

    async def refresh_all(self) -> dict[str, Any]:
        """Read every JSON port's state and map it, but for the ports whose
        values came with their subscribe.

        Covers both the firmware product (``0``) and the device product
        (``1``); binary streaming ports (``*.b``) and ports that fail are
        left out (see ``CondorLink.read_all_ports``). The result is a flat
        dict keyed by ``coordinator.data`` names, already merged across
        ports.
        """
        if not self._connected:
            raise TransportError("Condor session not established")
        merged: dict[str, Any] = {}
        identity: dict[str, Any] = {}
        self._reported = reported = {}
        try:
            ports = await self._link.read_all_ports(skip=self._answered_ports)
        finally:
            self._reported = None
        for prod, port, props in ports:
            mapped = map_port_props(
                port, {**props, **reported.get((prod, port), {})})
            if port == IDENTITY_PORT:
                # Held back rather than merged here: this port and the
                # firmware port both answer with a model name, and which of
                # them lands would otherwise depend on the order the handle
                # happened to enumerate them in.
                identity = mapped
            else:
                merged.update(mapped)
        merged.update(identity)
        enumerated, complete = self._link.last_enumeration
        self.enumerated_ports = enumerated
        self.enumeration_complete = complete
        return merged

    # What a session changes, subscribed ahead of the rest.
    STATE_PORTS = (("1", "Sonicare"), ("1", "RoutineStatus"))

    async def start_live_updates(
        self, on_update: UpdateCallback, on_state: UpdateCallback | None = None,
    ) -> None:
        """Subscribe to push updates for the default port set.

        ``on_state`` gets the values that came with the subscribes: first
        those of ``STATE_PORTS``, then the others.

        Empirically on HX742X only ``Sonicare`` + ``RoutineStatus`` are
        chatty during sessions; ``Battery`` / ``BrushHead`` /
        ``SessionStorage`` fire only on actual change.
        """
        if not self._connected:
            raise TransportError("Condor session not established")
        self._set_live_callback(on_update)
        self._subscribed_ports = []
        candidates = self._subscribe_candidates()
        for ports in (
            [p for p in candidates if p in self.STATE_PORTS],
            [p for p in candidates if p not in self.STATE_PORTS],
        ):
            answers: dict[tuple[str, str], dict[str, Any]] = {}
            self._reported = reported = {}
            try:
                self._subscribed_ports += await self._link.subscribe_ports(
                    ports, answers)
            finally:
                self._reported = None
            state: dict[str, Any] = {}
            for (prod, port), props in answers.items():
                state.update(map_port_props(
                    port, {**props, **reported.get((prod, port), {})}))
                self._answered_ports.add((prod, port))
            if state and on_state is not None:
                on_state(state)
        _LOGGER.debug(
            "Condor subscribed to %d port(s)", len(self._subscribed_ports)
        )

    def _subscribe_candidates(self) -> tuple[tuple[str, str], ...]:
        """The default subscribe set, minus ports this handle never offered.

        Probing a port that is absent from the enumeration costs a full
        response timeout per attempt and can never succeed — an HX6600 spends
        it on ``BrushHead`` and ``SensorData`` on every single reconnect. When
        no enumeration is available the full set is tried, which is what every
        release before this did.
        """
        if not self.enumerated_ports:
            return DEFAULT_SUBSCRIBE_PORTS
        # A product whose GetPorts failed is absent from the map entirely. Its
        # ports stay candidates — "not enumerated" would be a claim the failed
        # call never made, and dropping them would leave nothing to subscribe.
        return tuple(
            (prod, port)
            for prod, port in DEFAULT_SUBSCRIBE_PORTS
            if prod not in self.enumerated_ports
            or port in self.enumerated_ports[prod]
        )

    async def stop_live_updates(self) -> None:
        """Unsubscribe every port that successfully subscribed.

        Failures are swallowed — a dropped link already tore the
        subscriptions down device-side, so a best-effort cleanup on our
        end is all that's needed.
        """
        self._set_live_callback(None)
        ports = self._subscribed_ports
        self._subscribed_ports = []
        # Skip the graceful unsubscribe when the link is already gone: the
        # writes would each time out (3 s) against a dead connection — 15 s of
        # stalled teardown that delays the reconnect — and the device already
        # dropped its subscriptions on disconnect. The link state is the
        # authoritative gate here; the session flag is already False on the
        # drop path, because the coordinator invalidates it the moment the
        # link goes away.
        if not self._connected or not self._link.link_up:
            return
        await self._link.unsubscribe_ports(ports)

    async def set_brushing_mode(self, mode_key: str) -> None:
        raise NotImplementedError("Condor PutProps — implemented in Phase 4")

    async def set_intensity(self, intensity_key: str) -> None:
        raise NotImplementedError("Condor PutProps — implemented in Phase 4")
