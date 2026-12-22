"""Classic protocol implementation — one GATT characteristic per property.

Used by HX992X, HX9992 / Prestige 9900, HX6340 / Kids, HX962V, HX991M,
HX9996 and other Sonicare models that expose Philips' original service
``477ea600-a260-11e4-ae37-0002a5d5…``. Each property (brushing mode,
intensity, session data, brush-head info, …) lives on its own 16-byte
characteristic with simple binary encoding.

This is an intentionally thin wrapper around ``SonicareTransport``.
The coordinator still owns the connection lifecycle and state
bookkeeping (last-seen, sensor-stream gating, device-registry sync);
this class holds the pure transform between raw GATT bytes and
``coordinator.data`` keys, plus the primitive GATT IO operations.
"""

from __future__ import annotations

import asyncio
import logging
import struct
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, NamedTuple

from .const import (
    BRUSHHEAD_RECORD_SERIAL,
    BRUSHHEAD_RECORD_TYPE,
    BRUSHHEAD_RECORD_USAGE,
    BRUSHHEAD_TYPES,
    BRUSHING_MODES,
    BRUSHING_STATES,
    CHAR_AVAILABLE_ROUTINE_IDS,
    CHAR_BATTERY_LEVEL,
    CHAR_BRUSHHEAD_DATE,
    CHAR_BRUSHHEAD_LIFETIME_LIMIT,
    CHAR_BRUSHHEAD_LIFETIME_USAGE,
    CHAR_BRUSHHEAD_NFC_VERSION,
    CHAR_BRUSHHEAD_PAYLOAD,
    CHAR_BRUSHHEAD_RING_ID,
    CHAR_BRUSHHEAD_SERIAL,
    CHAR_BRUSHHEAD_TYPE,
    CHAR_BRUSHING_MODE,
    CHAR_BRUSHING_STATE,
    CHAR_BRUSHING_TIME,
    CHAR_ERROR_PERSISTENT,
    CHAR_ERROR_VOLATILE,
    CHAR_FIRMWARE_REVISION,
    CHAR_HANDLE_STATE,
    CHAR_HANDLE_TIME,
    CHAR_HARDWARE_REVISION,
    CHAR_INTENSITY,
    CHAR_LATEST_SESSION_ID,
    CHAR_MANUFACTURER_NAME,
    CHAR_MODEL_NUMBER,
    CHAR_MOTOR_RUNTIME,
    CHAR_ROUTINE_LENGTH,
    CHAR_ACTIVE_SESSION_ID,
    CHAR_SENSOR_DATA,
    CHAR_SENSOR_ENABLE,
    CHAR_SERIAL_NUMBER,
    CHAR_SESSION_ACTION,
    CHAR_SESSION_COUNT,
    CHAR_SESSION_DATA,
    CHAR_SESSION_ID,
    CHAR_SESSION_TYPE,
    CHAR_SETTINGS,
    CHAR_SOFTWARE_REVISION,
    HANDLE_STATES,
    INTENSITIES,
    PRESSURE_ALARM_STATES,
    SENSOR_FRAME_PRESSURE,
    SENSOR_FRAME_TEMPERATURE,
    SESSION_ACTION_CANCEL,
    SESSION_ACTION_START,
    SESSION_STATUS_COMPLETE,
    SESSION_STATUS_PARTIAL,
    MAX_DURATION_FACTOR,
    MAX_ROUTINE_SECONDS,
    SESSION_RECORD_INTENSITY_OFFSET,
    SESSION_RECORD_MODE_INDEX_OFFSET,
    SESSION_RECORD_READ_LEN,
    SESSION_RECORD_ROUTINE_ID_OFFSET,
    SESSION_RECORD_BRUSHHEAD,
    SESSION_RECORD_ROUTINE,
    SESSION_RECORD_PRESSURE_SUMMARY,
    brushing_mode_for_model,
    uses_routine_id_mode,
)
from .protocol import SonicareProtocol, UpdateCallback
from .transport import EspBridgeTransport

_LOGGER = logging.getLogger(__name__)

# How often a stored record is asked for before giving up on this link. The
# routine record is the session itself and gets one more go than the pressure
# recording, which only adds to it: a handle stays awake for a short while
# after a session, and three five-second waits for each would not fit.
ROUTINE_ATTEMPTS = 3
PRESSURE_ATTEMPTS = 2
# Pause after taking back an unfinished transfer, so that a late answer to it
# lands while nobody is listening instead of in the next request.
RETRY_SETTLE_S = 0.3
# How long a stored record may take to arrive. Measured on an HX991X handle,
# the answer came 5.4-5.8 s after the request - past the 5 s this used to
# be, so the record was given up on just before it arrived, on every connect.
STORED_SESSION_TIMEOUT_S = 10.0
# How long to wait for the pressure summary once its status is in, in ticks
# of PRESSURE_STRAGGLER_S - and how long where the status said the handle has
# none, in case the piece was merely overtaken.
PRESSURE_STRAGGLER_S = 0.1
PRESSURE_STRAGGLER_TICKS = 10
PRESSURE_NOT_KEPT_TICKS = 3
# How far the three pressure levels may fall short of the session's length,
# in hundredths of a second: whichever is larger, a fixed margin or a share.
# Measured within 0.6 s on three sessions of 120 s and 160 s.
PRESSURE_SUMMARY_SLACK = 200
PRESSURE_SUMMARY_SLACK_SHARE = 0.03


class ClassicProtocol(SonicareProtocol):
    """Direct-GATT protocol: every property is a distinct characteristic."""

    # --- Session lifecycle -------------------------------------------------
    # Classic has no framed session; the transport-level GATT connection
    # is all that's needed.

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    # --- High-level lifecycle placeholders --------------------------------
    # The coordinator drives reads/subscribes via the primitive GATT
    # methods below because Classic needs per-call connection checks and
    # retry behavior that the state-free protocol interface can't model
    # without duplicating coordinator logic. Condor will implement these
    # directly since its framed transport owns its own session state.

    async def refresh_all(self):
        raise NotImplementedError("Classic refresh still lives in coordinator")

    async def start_live_updates(self, on_update: UpdateCallback) -> None:
        raise NotImplementedError("Classic subscribe still lives in coordinator")

    async def stop_live_updates(self) -> None:
        raise NotImplementedError("Classic unsubscribe still lives in coordinator")

    # --- GATT primitives ---------------------------------------------------

    async def read_chars(
        self, uuids: list[str]
    ) -> dict[str, bytes | None]:
        """Read a batch of characteristics.

        Stops early when the transport drops, so a reconnect can restart
        from a clean state rather than accumulating partial data. Per-char
        failures are logged at debug level and result in a ``None`` entry,
        letting parse_results simply skip them.
        """
        if isinstance(self._transport, EspBridgeTransport):
            # The bridge serialises overlapping GATT ops itself, so its
            # read_chars can fire the whole batch concurrently (gated on
            # bridge version there). Direct BLE must NOT take this path:
            # BleakTransport.read_chars is a connect-read-disconnect poll
            # helper and would tear down the persistent connection.
            return await self._transport.read_chars(uuids)

        results: dict[str, bytes | None] = {}
        for uuid in uuids:
            if not self._transport.is_connected:
                break
            try:
                results[uuid] = await self._transport.read_char(uuid)
            except Exception as e:
                _LOGGER.debug("Read failed for %s: %s", uuid, e)
                results[uuid] = None
        return results

    async def subscribe_notifications(
        self,
        uuids: list[str],
        callback: Callable[[str, bytes], None],
    ) -> int:
        """Subscribe the same callback to each characteristic.

        Returns the number of successful subscriptions. Failures are
        warn-logged but don't abort the batch — a partially subscribed
        device is still useful.
        """
        count = 0
        for uuid in uuids:
            try:
                await self._transport.subscribe(uuid, callback)
                count += 1
                _LOGGER.debug("subscribed to %s", uuid)
            except Exception as e:
                _LOGGER.warning("Failed to subscribe %s: %s", uuid, e)
        return count

    async def unsubscribe_all(self) -> None:
        await self._transport.unsubscribe_all()

    # --- Live sensor stream (pressure / temperature / gyroscope) ----------
    # The sensor-data characteristic (0x4130) only emits while the sensors
    # are explicitly enabled via the enable bitmask on 0x4120. The handle
    # powers down the sensor frontend when the bitmask is cleared, so
    # enabling must happen before subscribe and disabling after unsubscribe.

    async def start_sensor_stream(
        self,
        enable_mask: int,
        callback: Callable[[str, bytes], None],
    ) -> bool:
        """Turn the sensor frontend on and subscribe to its notification
        stream. Returns True if the subscribe succeeded. Subscribing is
        worth attempting even when the enable write failed — some firmwares
        emit data on a stale enable bitmask, so a failed write is not proof
        that the stream will stay silent."""
        try:
            await self._transport.write_char(
                CHAR_SENSOR_ENABLE, bytes([enable_mask])
            )
            _LOGGER.debug("Sensor enable written: 0x%02X", enable_mask)
        except Exception as e:
            _LOGGER.warning("Failed to write sensor enable: %s", e)
        try:
            await self._transport.subscribe(CHAR_SENSOR_DATA, callback)
            return True
        except Exception as e:
            _LOGGER.warning("Failed to subscribe sensor data: %s", e)
            return False

    async def stop_sensor_stream(self) -> None:
        """Drop the sensor-data subscription and power the frontend down
        by clearing the enable bitmask. Both calls are best-effort: a
        transport teardown may already have invalidated the subscription."""
        try:
            await self._transport.unsubscribe(CHAR_SENSOR_DATA)
        except Exception:
            pass
        try:
            await self._transport.write_char(CHAR_SENSOR_ENABLE, bytes([0x00]))
        except Exception:
            pass

    # --- Parsing -----------------------------------------------------------

    def parse_results(
        self, results: dict[str, bytes | None]
    ) -> dict[str, Any]:
        """Decode raw GATT payloads into coordinator-data keys.

        Pure transform: given a ``{char_uuid: bytes}`` dict, returns a flat
        ``{data_key: value}`` dict. Mappings (mode IDs, intensity IDs,
        handle states …) are resolved against the tables in ``const.py``.
        Only characteristics present in ``results`` with non-None bytes
        produce entries in the output; derived fields and state-change
        side effects are the coordinator's responsibility.
        """
        out: dict[str, Any] = {}

        # Standard BLE characteristics
        if raw := results.get(CHAR_BATTERY_LEVEL):
            out["battery"] = raw[0]
        if raw := results.get(CHAR_FIRMWARE_REVISION):
            out["firmware"] = raw.decode("utf-8", "ignore").strip()
        if raw := results.get(CHAR_HARDWARE_REVISION):
            out["hardware_revision"] = raw.decode("utf-8", "ignore").strip()
        if raw := results.get(CHAR_SOFTWARE_REVISION):
            out["software_revision"] = raw.decode("utf-8", "ignore").strip()
        if raw := results.get(CHAR_MODEL_NUMBER):
            out["model_number"] = raw.decode("utf-8", "ignore").strip()
        if raw := results.get(CHAR_SERIAL_NUMBER):
            out["serial_number"] = raw.decode("utf-8", "ignore").strip()
        if raw := results.get(CHAR_MANUFACTURER_NAME):
            out["manufacturer_name"] = raw.decode("utf-8", "ignore").strip()

        # Brushing mode is reported by different characteristics with
        # incompatible numbering schemes, gated on the model family:
        #   - HX9996 / HX999X: 0x4022 carries the selected mode-id, decoded
        #     with BRUSHING_MODES.
        #   - every other handle: 0x4080 carries a sequential device-mode
        #     index, decoded per-model via brushing_mode_for_model().
        # On the latter, 0x4022 is instead the (constant) available-id list,
        # NOT the selected mode, so it is ignored here. Decoding 0x4080 with
        # the mode-id table swaps modes 3/4 (tongue_care <-> deep_clean_plus)
        # and mis-shifts models whose list omits an entry (e.g. HX960X has no
        # white mode). Verified on handle captures 2026-06-01
        # (HX999X / HX992X / HX960X).
        routine_id_mode = uses_routine_id_mode(self.model)
        if routine_id_mode and (raw := results.get(CHAR_AVAILABLE_ROUTINE_IDS)):
            mode_value = raw[0]
            mapped = BRUSHING_MODES.get(mode_value)
            if mapped is None:
                _LOGGER.warning(
                    "Unknown routine id on 0x4022: %d (raw: %s)",
                    mode_value, raw.hex(),
                )
            out["brushing_mode_value"] = mode_value
            out["brushing_mode"] = mapped

        if raw := results.get(CHAR_HANDLE_STATE):
            state_byte = raw[0]
            out["handle_state_value"] = state_byte
            mapped = HANDLE_STATES.get(state_byte)
            if mapped is None:
                _LOGGER.warning(
                    "Unknown handle_state value: %d (raw: %s)",
                    state_byte, raw.hex(),
                )
            out["handle_state"] = mapped

        if not routine_id_mode and (raw := results.get(CHAR_BRUSHING_MODE)):
            if len(raw) >= 2:
                mode_value = int.from_bytes(raw[:2], "little")
            else:
                mode_value = raw[0]
            mapped = brushing_mode_for_model(self.model, mode_value)
            if mapped is None:
                _LOGGER.warning(
                    "Unknown brushing_mode index %d for model %s (raw: %s)",
                    mode_value, self.model or "?", raw.hex(),
                )
            out["brushing_mode_value"] = mode_value
            out["brushing_mode"] = mapped

        if raw := results.get(CHAR_BRUSHING_STATE):
            state_value = raw[0]
            out["brushing_state_value"] = state_value
            mapped = BRUSHING_STATES.get(state_value)
            if mapped is None:
                _LOGGER.warning(
                    "Unknown brushing_state value: %d (raw: %s)",
                    state_value, raw.hex(),
                )
            out["brushing_state"] = mapped

        if raw := results.get(CHAR_INTENSITY):
            intensity_value = raw[0]
            out["intensity_value"] = intensity_value
            mapped = INTENSITIES.get(intensity_value)
            if mapped is None:
                _LOGGER.warning(
                    "Unknown intensity value: %d (raw: %s)",
                    intensity_value, raw.hex(),
                )
            out["intensity"] = mapped

        # Uint16 LE counters / timers
        for uuid, key in (
            (CHAR_BRUSHING_TIME, "brushing_time"),
            (CHAR_ROUTINE_LENGTH, "routine_length"),
            (CHAR_SESSION_ID, "session_id"),
            (CHAR_LATEST_SESSION_ID, "latest_session_id"),
            (CHAR_SESSION_COUNT, "session_count"),
            (CHAR_BRUSHHEAD_LIFETIME_LIMIT, "brushhead_lifetime_limit"),
            (CHAR_BRUSHHEAD_LIFETIME_USAGE, "brushhead_lifetime_usage"),
            (CHAR_BRUSHHEAD_NFC_VERSION, "brushhead_nfc_version"),
            (CHAR_BRUSHHEAD_RING_ID, "brushhead_ring_id"),
        ):
            if raw := results.get(uuid):
                out[key] = int.from_bytes(raw[:2], "little")

        # Uint32 LE counters / timers
        for uuid, key in (
            (CHAR_MOTOR_RUNTIME, "motor_runtime"),
            (CHAR_HANDLE_TIME, "handle_time"),
            (CHAR_ERROR_PERSISTENT, "error_persistent"),
            (CHAR_ERROR_VOLATILE, "error_volatile"),
        ):
            if raw := results.get(uuid):
                out[key] = int.from_bytes(raw[:4], "little")

        # Brush head identity and payload. Only publish a real NFC read — an
        # all-zeros serial is the "chip not scanned" placeholder (head removal
        # is handled separately via the serial notification).
        if (raw := results.get(CHAR_BRUSHHEAD_SERIAL)) and any(b != 0 for b in raw):
            out["brushhead_serial"] = ":".join(f"{b:02X}" for b in raw)
        if raw := results.get(CHAR_BRUSHHEAD_DATE):
            out["brushhead_date"] = raw.decode("utf-8", "ignore").strip()
        if raw := results.get(CHAR_BRUSHHEAD_TYPE):
            out["brushhead_type"] = BRUSHHEAD_TYPES.get(
                raw[0], f"unknown_{raw[0]}"
            )
        if raw := results.get(CHAR_BRUSHHEAD_PAYLOAD):
            try:
                text = raw.decode("utf-8")
                out["brushhead_payload"] = text if text.isprintable() else raw.hex()
            except (UnicodeDecodeError, ValueError):
                out["brushhead_payload"] = raw.hex()

        # Settings bitmask is 2 bytes on some firmwares, 4 on others —
        # pad to 4 for a stable uint32.
        if raw := results.get(CHAR_SETTINGS):
            out["settings_bitmask"] = int.from_bytes(
                raw[:4].ljust(4, b"\x00"), "little"
            )

        # Sensor data stream: different frame types share the same
        # characteristic. First 2 bytes identify the frame.
        if raw := results.get(CHAR_SENSOR_DATA):
            if len(raw) >= 4:
                frame_type = struct.unpack("<H", raw[:2])[0]
                if frame_type == SENSOR_FRAME_PRESSURE and len(raw) >= 7:
                    out["pressure"] = struct.unpack("<h", raw[4:6])[0]
                    alarm_value = raw[6]
                    out["pressure_alarm"] = alarm_value
                    out["pressure_state"] = PRESSURE_ALARM_STATES.get(alarm_value)
                elif frame_type == SENSOR_FRAME_TEMPERATURE and len(raw) >= 6:
                    out["temperature"] = round(
                        struct.unpack("<H", raw[4:6])[0] / 256, 1
                    )

        return out

    # --- Writes ------------------------------------------------------------

    async def fetch_stored_session(
        self, session_id: int | None = None,
        timeout: float = STORED_SESSION_TIMEOUT_S,
        with_pressure: bool = False,
        abort: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch the handle's own record of a finished session.

        The handle keeps its sessions rather than only reporting them as they
        happen, which makes this the authoritative version of a session: what
        the handle concluded, still available when nobody was listening at
        the moment it ended.

        Selecting a record and receiving it are separate steps - the kind and
        the session are written first, the transfer is then started, and the
        record arrives as a notification. The subscription is set up per
        fetch and taken down again afterwards, so the characteristic stays
        quiet the rest of the time.

        With ``with_pressure`` the handle is also asked how long the same
        session was brushed too hard, put under ``pressure`` in the result:
        ``{"too_high_seconds": ...}``, ``{"status": "not_kept"}`` where the
        handle said it has nothing, and absent where no answer could be
        trusted. ``pressure_asked`` says whether the request went out at all -
        a reading never asked for is not one the handle failed to give. ``abort`` is asked before each pressure request and stops it
        when it says so: brushing again, for one.

        Returns the decoded record, or ``None`` when the handle did not
        answer or answered with something too short to be one.
        """
        # Why the last fetch came back empty, for a caller that has to tell
        # a handle with nothing under this id from one that stopped talking.
        self.last_fetch_outcome = "error"
        # A session asked for by number must be the one that comes back: a
        # late answer to an earlier request names another.
        asked_by_number = session_id is not None
        if session_id is None:
            raw = await self._transport.read_char(CHAR_LATEST_SESSION_ID)
            if not raw:
                _LOGGER.debug("Stored session: handle did not report a latest id")
                return None
            session_id = int.from_bytes(bytes(raw)[:2], "little")

        if self.direct_session_read:
            return await self._fetch_direct(session_id)

        loop = asyncio.get_running_loop()
        chunks: list[bytes] = []
        header: list[bytes] = []
        pending: asyncio.Future[int] | None = None
        # Whether the handle is in a transfer that nobody has ended yet.
        open_transfer = False
        # Whether a kind other than the routine record is selected. The
        # handle reports its storage counters per selected kind, so leaving
        # another kind selected changes what the session counter says.
        other_kind_selected = False
        # When the current request went out, to tell how long the handle took.
        requested_at: float | None = None

        def _late(what: str) -> None:
            # An answer to a request already given up on: worth seeing in the
            # log, because it means the timeout is shorter than this handle.
            if requested_at is not None:
                _LOGGER.debug(
                    "Stored session %d: %s arrived %.1fs after the request, "
                    "after it was given up", session_id, what,
                    loop.time() - requested_at,
                )

        def _on_record(_uuid: str, data: bytes) -> None:
            # Given up on: the wait ended (and cancelled the future) before
            # anything came, even if the transfer is still being taken back.
            if not open_transfer or (pending is not None and pending.cancelled()):
                _late("a record piece")
            chunks.append(bytes(data))

        def _on_header(_uuid: str, data: bytes) -> None:
            header.append(bytes(data))

        def _on_status(_uuid: str, data: bytes) -> None:
            # Only while a transfer of ours is open. A status outside one is
            # an answer to nothing that is being waited for here - the
            # handle acknowledging a transfer taken back, most likely.
            if not open_transfer:
                _late("a transfer status")
                return
            if pending is not None and not pending.done():
                pending.set_result(bytes(data)[0] if data else SESSION_STATUS_COMPLETE)

        async def _cancel_transfer() -> None:
            """Take back a transfer the handle never finished.

            Without it a handle that went quiet stays in the transfer it was
            in, and every later request on the same link goes unanswered -
            reconnecting does not clear it, because as far as the handle is
            concerned nobody ever ended the last read.
            """
            try:
                await self._transport.write_char(
                    CHAR_SESSION_ACTION, bytes([SESSION_ACTION_CANCEL])
                )
            except Exception as err:  # noqa: BLE001 - nothing left to save
                _LOGGER.debug("Could not cancel the transfer: %s", err)

        async def _request(kind: int, attempts: int = 1,
                           stop: Callable[[], bool] | None = None,
                           ) -> tuple[int, list[bytes]]:
            """`_once`, tried again after a transfer the handle left unfinished.

            A handle that drops a transfer usually answers the next request
            for the same record, so a timeout is taken back and the kind asked
            for again - without selecting the session anew, which still
            stands. Whatever arrives between the cancel and the next request
            belongs to the abandoned transfer and is not listened to.
            """
            for attempt in range(1, attempts + 1):
                try:
                    return await _once(kind)
                except asyncio.TimeoutError:
                    if attempt == attempts or (stop is not None and stop()):
                        raise
                    _LOGGER.debug("Record %d of session %d: no answer, asking "
                                  "again (%d/%d)", kind, session_id, attempt + 1,
                                  attempts)
                    await asyncio.sleep(RETRY_SETTLE_S)
            raise asyncio.TimeoutError  # pragma: no cover - loop always returns

        async def _once(kind: int) -> tuple[int, list[bytes]]:
            """Select a kind, start the transfer, wait for the handle to end it.

            The end of a record is the status the handle notifies on the
            control point, not the first data notification: a record arrives
            in as many pieces as it needs, and asking for the next one while
            the handle is still sending this one is answered with silence.

            Returns the status and every piece that arrived, in order.
            """
            nonlocal pending, open_transfer, other_kind_selected, requested_at
            chunks.clear()
            header.clear()
            pending = loop.create_future()
            open_transfer = True
            other_kind_selected = kind != SESSION_RECORD_ROUTINE
            await self._transport.write_char(CHAR_SESSION_TYPE, bytes([kind]))
            await self._transport.write_char(
                CHAR_SESSION_ACTION, bytes([SESSION_ACTION_START])
            )
            requested_at = loop.time()
            try:
                status = await asyncio.wait_for(pending, timeout)
            except asyncio.TimeoutError:
                await _cancel_transfer()
                open_transfer = False
                raise
            open_transfer = False
            _LOGGER.debug("Record %d of session %d: answered after %.1fs",
                          kind, session_id, loop.time() - requested_at)
            if status not in (SESSION_STATUS_COMPLETE, SESSION_STATUS_PARTIAL):
                _LOGGER.debug("Record %d of session %d ended with status %d",
                              kind, session_id, status)
            return status, list(chunks)

        async def _request_pressure() -> tuple[list[bytes], list[bytes]] | dict[str, Any] | None:
            """The pressure summary of the same session, still undecoded.

            Its own request after the routine record, and its own failure:
            a summary that does not come through must not cost the record
            that did. Returned as the pieces and the header it came with,
            to be checked against the session once that is decoded - or as
            ``{"status": "not_kept"}`` where the handle said it has none.
            """
            nonlocal pressure_asked
            if abort is not None and abort():
                _LOGGER.debug("Stored session %d: pressure request called off",
                              session_id)
                return None
            pressure_asked = True
            try:
                status, pieces = await _request(
                    SESSION_RECORD_PRESSURE_SUMMARY, PRESSURE_ATTEMPTS, abort)
            except asyncio.TimeoutError:
                _LOGGER.debug("Stored session %d: no pressure summary "
                              "within %.0fs", session_id, timeout)
                return None
            # The status can overtake the piece on a relayed link: wait for
            # it briefly, and more briefly where the status said there is
            # nothing to come.
            for tick in range(PRESSURE_STRAGGLER_TICKS):
                if chunks:
                    break
                if status != SESSION_STATUS_COMPLETE and tick >= PRESSURE_NOT_KEPT_TICKS:
                    break
                await asyncio.sleep(PRESSURE_STRAGGLER_S)
            if not chunks:
                if status == SESSION_STATUS_PARTIAL:
                    _LOGGER.debug("Stored session %d: the handle has no "
                                  "pressure summary for it", session_id)
                    return {"status": "not_kept"}
                _LOGGER.debug("Stored session %d: pressure transfer ended "
                              "(status %d) with nothing received",
                              session_id, status)
                return None
            return list(chunks), list(header)

        # The control point is subscribed alongside the data: the handle says
        # there when a record is complete, and without that there is nothing
        # to wait for but the first piece of it. A recording that spans many
        # pieces is checked against the header that announces it, so that
        # one is listened to as well when it is asked for.
        pressure: tuple[list[bytes], list[bytes]] | dict[str, Any] | None = None
        pressure_asked = False
        subscribed: list[str] = []
        try:
            await self._transport.subscribe(CHAR_SESSION_DATA, _on_record)
            subscribed.append(CHAR_SESSION_DATA)
            await self._transport.subscribe(CHAR_SESSION_ACTION, _on_status)
            subscribed.append(CHAR_SESSION_ACTION)
            if with_pressure:
                # The header names the session the summary is for - one of
                # two checks on it. Without it the other still stands.
                try:
                    await self._transport.subscribe(CHAR_ACTIVE_SESSION_ID, _on_header)
                    subscribed.append(CHAR_ACTIVE_SESSION_ID)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Stored session %d: transfer header not "
                                  "available: %s", session_id, err)
            # Which session, once - the kind is what changes per record.
            await self._transport.write_char(
                CHAR_ACTIVE_SESSION_ID, session_id.to_bytes(2, "little")
            )
            _status, pieces = await _request(
                SESSION_RECORD_ROUTINE, ROUTINE_ATTEMPTS, abort)
            record = pieces[0] if pieces else None
            if not record:
                _LOGGER.debug("Stored session %d: the handle sent no record",
                              session_id)
                # Answered, with nothing: it keeps no session under this id.
                self.last_fetch_outcome = "not_kept"
                return None
            if with_pressure:
                try:
                    pressure = await _request_pressure()
                except Exception as err:  # noqa: BLE001 - keep the record
                    _LOGGER.debug("Stored session %d: pressure summary "
                                  "could not be requested: %s", session_id, err)
        except asyncio.TimeoutError:
            _LOGGER.debug("Stored session %d: no answer within %.0fs",
                          session_id, timeout)
            self.last_fetch_outcome = "timeout"
            return None
        except Exception as err:  # noqa: BLE001 - a refused write is not fatal
            _LOGGER.debug("Stored session %d could not be requested: %s",
                          session_id, err)
            return None
        finally:
            # However this ended - a refused write, a link that went away
            # mid-sequence - a transfer left open is one the handle is still
            # in, and it answers nothing else until it is out of it.
            if open_transfer:
                await _cancel_transfer()
            # Put the routine kind back. The handle's session counters
            # describe the selected kind, and it reports them as it changes.
            if other_kind_selected:
                try:
                    await self._transport.write_char(
                        CHAR_SESSION_TYPE, bytes([SESSION_RECORD_ROUTINE])
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Could not reselect the routine kind: %s", err)
            for char in subscribed:
                try:
                    await self._transport.unsubscribe(char)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Could not unsubscribe %s: %s", char, err)

        decoded = await self._decode_fetched(
            record, session_id, chunked=True, verify=asked_by_number)
        self.last_fetch_outcome = "ok" if decoded is not None else "undecodable"
        if decoded is not None:
            if isinstance(pressure, tuple):
                pressure = decode_pressure_summary(
                    *pressure, session_id, decoded["duration"])
            if pressure is not None:
                decoded["pressure"] = pressure
            if pressure_asked:
                decoded["pressure_asked"] = True
        return decoded

    # How long to give a Kids handle before asking for a session again
    # whose read came back with another one.
    DIRECT_REREAD_S = 0.3

    @asynccontextmanager
    async def brushhead_records(
        self, timeout: float = STORED_SESSION_TIMEOUT_S,
    ) -> AsyncIterator[
            Callable[[int], Awaitable[tuple[str, StoredHead | None]]]]:
        """Ask which brush head stored sessions were brushed with.

        Yields a function that takes a session id and returns how it went
        and the head: ``("ok", StoredHead)``, ``("ok", None)`` where
        the handle read no tag, ``("not_kept", None)``, ``("timeout",
        None)`` or ``("undecodable", None)``. Set up once for however many
        sessions are asked for; the routine kind is selected again at the
        end, as the handle's counters describe the kind selected.

        Separate from ``fetch_stored_session``: the head is wanted for
        sessions held already, and nothing that goes wrong here can cost a
        session its record.
        """
        loop = asyncio.get_running_loop()
        chunks: list[bytes] = []
        header: list[bytes] = []
        pending: asyncio.Future[int] | None = None

        def _on_status(_uuid: str, data: bytes) -> None:
            if pending is not None and not pending.done():
                pending.set_result(
                    bytes(data)[0] if data else SESSION_STATUS_COMPLETE)

        async def _fetch(session_id: int) -> tuple[str, StoredHead | None]:
            nonlocal pending
            await self._transport.write_char(
                CHAR_ACTIVE_SESSION_ID, session_id.to_bytes(2, "little"))
            await self._transport.write_char(
                CHAR_SESSION_TYPE, bytes([SESSION_RECORD_BRUSHHEAD]))
            # From here on, what arrives answers this request.
            chunks.clear()
            header.clear()
            pending = loop.create_future()
            open_transfer = True
            try:
                await self._transport.write_char(
                    CHAR_SESSION_ACTION, bytes([SESSION_ACTION_START]))
                status = await asyncio.wait_for(pending, timeout)
                open_transfer = False
            except asyncio.TimeoutError:
                _LOGGER.debug("Stored session %d: no brush head record within "
                              "%.0fs", session_id, timeout)
                return "timeout", None
            finally:
                pending = None
                if open_transfer:
                    # Also when called off or refused: a transfer left open
                    # is one the handle answers nothing else in.
                    try:
                        await self._transport.write_char(
                            CHAR_SESSION_ACTION, bytes([SESSION_ACTION_CANCEL]))
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug("Could not cancel the transfer: %s", err)
            # A relayed link can deliver the status ahead of the rest.
            for tick in range(PRESSURE_STRAGGLER_TICKS):
                if chunks and header:
                    break
                if (not chunks and status != SESSION_STATUS_COMPLETE
                        and tick >= PRESSURE_NOT_KEPT_TICKS):
                    break
                await asyncio.sleep(PRESSURE_STRAGGLER_S)
            if not chunks and status == SESSION_STATUS_PARTIAL:
                return "not_kept", None
            # The record does not say which session it is of; only the header
            # that announces it does. Without that it could be another's.
            if _announced_length(header, session_id) is None:
                _LOGGER.debug("Stored session %d: brush head record without "
                              "a header naming the session", session_id)
                return "undecodable", None
            try:
                return "ok", decode_brushhead_record(chunks)
            except ValueError as err:
                _LOGGER.debug("Stored session %d: %s", session_id, err)
                return "undecodable", None

        subscribed: list[str] = []
        try:
            for char, handler in (
                (CHAR_SESSION_DATA, lambda _u, d: chunks.append(bytes(d))),
                (CHAR_SESSION_ACTION, _on_status),
                (CHAR_ACTIVE_SESSION_ID, lambda _u, d: header.append(bytes(d))),
            ):
                await self._transport.subscribe(char, handler)
                subscribed.append(char)
            yield _fetch
        finally:
            if len(subscribed) == 3:
                try:
                    await self._transport.write_char(
                        CHAR_SESSION_TYPE, bytes([SESSION_RECORD_ROUTINE]))
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Could not reselect the routine kind: %s", err)
            for char in subscribed:
                try:
                    await self._transport.unsubscribe(char)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Could not unsubscribe %s: %s", char, err)

    async def _fetch_direct(self, session_id: int) -> dict[str, Any] | None:
        """A stored session from a handle read directly (the Kids).

        It says nothing when it does not keep a session, so what it answers
        has to say it: nothing or zeros is no session under this id. Another
        session's record may be the selection not having taken yet, and is
        asked for once more; the same other one again is the handle holding
        on to what it had, and nothing under this id either.
        """
        record = await self._read_session_record(session_id)
        if record is None:
            return None
        if not any(record):
            self.last_fetch_outcome = "not_kept"
            return None
        decoded = await self._decode_fetched(record, session_id, verify=True)
        if decoded is not None:
            self.last_fetch_outcome = "ok"
            return decoded
        other = self._record_id(record)
        if other is None:
            return None
        await asyncio.sleep(self.DIRECT_REREAD_S)
        again = await self._read_session_record(session_id)
        if again is None:
            return None
        if not any(again):
            self.last_fetch_outcome = "not_kept"
            return None
        decoded = await self._decode_fetched(again, session_id, verify=True)
        if decoded is not None:
            self.last_fetch_outcome = "ok"
        elif self._record_id(again) == other:
            self.last_fetch_outcome = "not_kept"
        return decoded

    def _record_id(self, record: bytes) -> int | None:
        decoded = decode_session_record(record, self.model)
        return decoded["session_id"] if decoded else None

    async def _read_session_record(self, session_id: int) -> bytes | None:
        """Select a session, then read its record.

        The shorter exchange, for a handle with no kind selector: there is
        only one kind of record to ask for, so choosing the session is the
        whole request.
        """
        try:
            await self._transport.write_char(
                CHAR_ACTIVE_SESSION_ID, session_id.to_bytes(2, "little")
            )
            raw = await self._transport.read_char(CHAR_SESSION_DATA)
        except Exception as err:  # noqa: BLE001 - a refused request is not fatal
            _LOGGER.debug("Stored session %d could not be read: %s", session_id, err)
            return None
        return bytes(raw) if raw else None

    async def _decode_fetched(
        self, record: bytes | None, session_id: int, chunked: bool = False,
        verify: bool = False
    ) -> dict[str, Any] | None:
        """Decode a fetched record and read the clock that dates it."""
        if not record:
            return None
        decoded = decode_session_record(record, self.model, chunked=chunked)
        if decoded is None:
            _LOGGER.debug("Stored session %d: answer too short (%s)",
                          session_id, record.hex())
            return None
        # Reading the record straight after selecting it means nothing
        # confirms the selection took: a handle asked for a session it does
        # not have answers with the one still in its buffer, and says
        # nothing about it. The record names the session it describes, so
        # that is what decides - a mismatch is the previous answer, not this
        # session.
        if verify and decoded["session_id"] != session_id:
            _LOGGER.debug(
                "Asked for stored session %d, got %d — the selection did not "
                "take", session_id, decoded["session_id"],
            )
            return None

        # The handle's running counter, read as close to the record as the
        # link allows. It is the same counter the record is stamped with, so
        # the difference between the two is how long ago the session ended -
        # the only way to place a stored session in real time, since the
        # handle has no notion of the date.
        try:
            raw = await self._transport.read_char(CHAR_HANDLE_TIME)
            if raw and len(raw) >= 4:
                decoded["handle_clock"] = int.from_bytes(bytes(raw)[:4], "little")
        except Exception as err:  # noqa: BLE001 - only costs the anchor
            _LOGGER.debug("Could not read the handle clock: %s", err)
        _LOGGER.info(
            "Stored session %d: %ds of %ds, mode %s",
            decoded["session_id"], decoded["duration"],
            decoded["routine_length"], decoded["brushing_mode"] or "?",
        )
        return decoded

    async def set_brushing_mode(self, mode_key: str) -> None:
        mode_id = _reverse_lookup(BRUSHING_MODES, mode_key)
        if mode_id is None:
            raise ValueError(f"Unknown brushing mode: {mode_key}")
        await self._transport.write_char(
            CHAR_AVAILABLE_ROUTINE_IDS, bytes([mode_id])
        )
        _LOGGER.info("Brushing mode set to %s (id=%d)", mode_key, mode_id)

    async def set_intensity(self, intensity_key: str) -> None:
        intensity_id = _reverse_lookup(INTENSITIES, intensity_key)
        if intensity_id is None:
            raise ValueError(f"Unknown intensity: {intensity_key}")
        await self._transport.write_char(
            CHAR_INTENSITY, bytes([intensity_id])
        )
        _LOGGER.info("Intensity set to %s (id=%d)", intensity_key, intensity_id)

    async def read_settings_bitmask(self) -> int:
        raw = await self._transport.read_char(CHAR_SETTINGS)
        if raw and len(raw) >= 2:
            return int.from_bytes(raw[:4].ljust(4, b"\x00"), "little")
        return 0

    async def write_settings_bit(self, bit_mask: int, enabled: bool) -> None:
        current = await self.read_settings_bitmask()
        new_value = (current | bit_mask) if enabled else (current & ~bit_mask)
        payload = new_value.to_bytes(4, "little")
        await self._transport.write_char(CHAR_SETTINGS, payload)
        _LOGGER.info(
            "Settings updated: bit 0x%04x %s (0x%08x → 0x%08x)",
            bit_mask, "ON" if enabled else "OFF", current, new_value,
        )


def _announced_length(header: list[bytes], session_id: int) -> int | None:
    """The payload length the transfer header announced for this session.

    The header names the session first and the length after it. A header
    for another session is not this transfer's, so it announces nothing.
    """
    for raw in reversed(header):
        if len(raw) >= 6 and int.from_bytes(raw[0:2], "little") == session_id:
            return int.from_bytes(raw[2:6], "little")
    return None


def decode_pressure_summary(
    pieces: list[bytes], header: list[bytes], session_id: int, duration: int
) -> dict[str, Any] | None:
    """Decode how long one stored session was brushed too hard.

    The handle files, beside each session, how long it spent at each of
    three levels of pressure, in hundredths of a second, little-endian: too
    hard at 1:3, then the two lower levels at 3:5 and 5:7 (offsets after the
    byte that numbers the piece). Measured on a handle reporting HX999X: the
    first matches, to a tenth of a second, the time its pressure recording
    flags as too hard - 19.7 s for one session, none for another.

    The record does not say which session it describes, so two things have
    to vouch for it. The transfer header, where one arrives, has to name
    this session; and the three levels have to add up to the session's
    length, which a record left over from another session would not. Either
    failing yields ``None`` - no reading rather than another session's.
    """
    if len(pieces) != 1 or not pieces[0] or pieces[0][0] != 0:
        return None
    record = pieces[0][1:]
    if len(record) < 7:
        _LOGGER.debug("Pressure summary of session %d: %d bytes, too short",
                      session_id, len(record))
        return None
    if header and _announced_length(header, session_id) is None:
        _LOGGER.debug("Pressure summary of session %d: header names another "
                      "session", session_id)
        return None
    high, medium, low = (int.from_bytes(record[i:i + 2], "little")
                         for i in (1, 3, 5))
    accounted = high + medium + low
    if abs(accounted - duration * 100) > max(
            PRESSURE_SUMMARY_SLACK, duration * 100 * PRESSURE_SUMMARY_SLACK_SHARE):
        _LOGGER.debug("Pressure summary of session %d: levels add up to "
                      "%.2f s against a %d s session", session_id,
                      accounted / 100, duration)
        return None
    return {"too_high_seconds": round(high / 100, 1)}


class StoredHead(NamedTuple):
    """The brush head a stored session was brushed with."""

    serial: str
    # How long it had been used by then, that session included, in seconds.
    usage: int
    # Its kind, as in BRUSHHEAD_TYPES; None for one not known there.
    kind: str | None


def decode_brushhead_record(pieces: list[bytes]) -> StoredHead | None:
    """The head a stored session was brushed with.

    Seven bytes, the id of the tag in the head, written as the live serial
    is. ``None`` for all zeros: the handle read no tag. That is not the same
    as no head - on an HX999X the head's usage went on counting through a
    session filed without its id.

    Raises ``ValueError`` for anything that is not such a record.
    """
    if (len(pieces) != 1 or len(pieces[0]) < BRUSHHEAD_RECORD_USAGE.stop
            or pieces[0][0] != 0):
        raise ValueError(f"not a brush head record: {[p.hex() for p in pieces]}")
    serial = pieces[0][BRUSHHEAD_RECORD_SERIAL]
    if not any(serial):
        return None
    return StoredHead(
        ":".join(f"{b:02X}" for b in serial),
        int.from_bytes(pieces[0][BRUSHHEAD_RECORD_USAGE], "little"),
        BRUSHHEAD_TYPES.get(pieces[0][BRUSHHEAD_RECORD_TYPE]),
    )


def decode_session_record(
    record: bytes, model: str | None, chunked: bool = False
) -> dict[str, Any] | None:
    """Decode the routine record of one stored session.

    Layout, verified against the live characteristics of the same session on
    a handle that reported model HX999X (2026-08-16): the session id matched
    ``latest_session_id``, the duration matched the peak of the live brushing
    timer before it was wiped, and the target matched ``routine_length``.

    A record that arrives as a notification is chunked and leads with a byte
    for that, which the announced transfer length does not count - so its
    fields sit one byte later than in a record that was simply read. Same
    record, same order, one byte of framing.

    The two also differ in what their length means. A notified record is as
    long as its own layout fills, so the length is a floor. A read one comes
    off a characteristic of fixed width and is always that size, so there it
    is the shape itself - which is what tells a record apart from whatever
    else a handle might leave in the same buffer.

    Where the mode sits depends on the handle, in the same split the live
    path already makes: the models that report their selected routine as an
    id on 0x4022 carry that id here too, while the others carry the mode
    index that 0x4080 would report. Reading the wrong one yields a plausible
    but wrong mode, so the model decides - as it does for the live value.

    That is also where a record can end. The fields up to the intensity are
    the same on every handle; a routine id, where there is one, comes after
    it. So a handle with no routine id to report sends one byte less, and
    that record is complete rather than truncated.

    ``timestamp`` is the handle's own clock at the moment the session
    *began*, not when it ended - measured against a session that ran from
    14:51:03 to 14:53:13, counting from the stamp landed on its start. It is
    not wall time either: a handle whose clock was never set counts from
    zero, so the value only means something next to another reading of the
    same clock.
    """
    if chunked:
        # A notified record leads with the byte that numbers its chunk, and
        # runs as far as its own layout fills. Every one of them reaches the
        # intensity; anything shorter is not a record.
        base = 1
        if len(record) <= base + SESSION_RECORD_INTENSITY_OFFSET:
            return None
    else:
        # A record that is read instead comes off a characteristic of fixed
        # width, with no chunk byte and the same length every time. Measured
        # as a floor this would accept a neighbouring answer that happens to
        # be longer, so it is measured exactly.
        base = 0
        if len(record) != SESSION_RECORD_READ_LEN:
            return None

    # Which byte the mode comes from follows the handle - except on a record
    # that stops at the intensity, which carries no routine id to read and
    # states its mode as an index whatever the handle usually does.
    routine_id_mode = (
        uses_routine_id_mode(model or "")
        and len(record) > base + SESSION_RECORD_ROUTINE_ID_OFFSET
    )
    if routine_id_mode:
        mode_value = record[base + SESSION_RECORD_ROUTINE_ID_OFFSET]
        mode = BRUSHING_MODES.get(mode_value)
    else:
        mode_value = record[base + SESSION_RECORD_MODE_INDEX_OFFSET]
        mode = brushing_mode_for_model(model or "", mode_value)
    if mode is None:
        _LOGGER.debug(
            "Stored session carries an unmapped mode %d for model %s (raw: %s)",
            mode_value, model or "?", record.hex(),
        )

    routine_length = int.from_bytes(record[base + 8:base + 10], "little")
    duration = int.from_bytes(record[base + 6:base + 8], "little")
    if not 0 < routine_length <= MAX_ROUTINE_SECONDS or (
        duration > routine_length * MAX_DURATION_FACTOR
    ):
        _LOGGER.debug(
            "Stored session does not read as a session (%ds of a %ds routine) "
            "— the handle's record format is not the one this decodes: %s",
            duration, routine_length, record.hex(),
        )
        return None

    return {
        "session_id": int.from_bytes(record[base + 4:base + 6], "little"),
        "duration": duration,
        "routine_length": routine_length,
        "brushing_mode": mode,
        "brushing_mode_value": mode_value,
        "intensity": INTENSITIES.get(record[base + SESSION_RECORD_INTENSITY_OFFSET]),
        "intensity_value": record[base + SESSION_RECORD_INTENSITY_OFFSET],
        "timestamp": int.from_bytes(record[base:base + 4], "little"),
    }


def _reverse_lookup(mapping: dict[int, str], value: str) -> int | None:
    for key, name in mapping.items():
        if name == value:
            return key
    return None
