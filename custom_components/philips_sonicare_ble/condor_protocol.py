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

import logging
from typing import Any

from .condor_adapter import IDENTITY_PORT, map_port_props, map_sensor_frame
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

        # What the last refresh_all enumerated, keyed by product id, plus
        # whether that enumeration ran to completion. Both only mean anything
        # together: a run that lost the link halfway produces a truncated map
        # that is indistinguishable from a genuinely smaller handle, so callers
        # must check the flag before believing the map.
        self.enumerated_ports: dict[str, list[str]] = {}
        self.enumeration_complete: bool = False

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
        self.enumerated_ports = {}
        self.enumeration_complete = False
        self._link.invalidate()

    async def disconnect(self) -> None:
        """Tear down the session. The BLE link itself is the transport's
        concern — disconnect is idempotent."""
        self._set_live_callback(None)
        self._subscribed_ports = []
        self.enumerated_ports = {}
        self.enumeration_complete = False
        await self._link.close()

    def _set_live_callback(self, callback: UpdateCallback | None) -> None:
        self._live_callback = callback
        self._link.set_change_handler(
            self._on_change_indication if callback is not None else None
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
        """Read every JSON port's state and map it.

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
        for _prod, port, props in await self._link.read_all_ports():
            mapped = map_port_props(port, props)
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

    async def start_live_updates(self, on_update: UpdateCallback) -> None:
        """Subscribe to push updates for the default port set.

        Empirically on HX742X only ``Sonicare`` + ``RoutineStatus`` are
        chatty during sessions; ``Battery`` / ``BrushHead`` /
        ``SessionStorage`` fire only on actual change.
        """
        if not self._connected:
            raise TransportError("Condor session not established")
        self._set_live_callback(on_update)
        self._subscribed_ports = await self._link.subscribe_ports(
            self._subscribe_candidates()
        )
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
