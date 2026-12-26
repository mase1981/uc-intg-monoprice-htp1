"""
Monoprice HTP-1 device implementation for Unfolded Circle integration.

:copyright: (c) 2026 by Meir Miyara.
:license: MPL-2.0, see LICENSE for more details.
"""

import asyncio
import copy
import json
import logging
import math
from enum import Enum
import time
from typing import Any

import aiohttp
import websockets

from ucapi_framework import WebSocketDevice, DeviceEvents
from intg_monoprice_htp1.config import HTP1Config
from intg_monoprice_htp1.displayvalues import sound_mode_native_values
from intg_monoprice_htp1.number_specs import NUMBER_CONTROL_SPECS, VALID_SEAT_SHAKER_OUTPUTS
from intg_monoprice_htp1.json_patch import apply_json_patch
from intg_monoprice_htp1.state_parser import parse_state
from intg_monoprice_htp1.transactions import HTP1TransactionCoordinator
from intg_monoprice_htp1.beq import (
    BEQ_SLOT_START,
    build_clear_beq_ops,
    build_load_beq_ops,
    find_empty_peq_slot,
    get_peq_path,
    resolve_beq_channels,
)

_LOG = logging.getLogger(__name__)

KEEPALIVE_INTERVAL = 20
KEEPALIVE_TIMEOUT = 10
STATE_REFRESH_TIMEOUT = 5.0
VOLUME_STATE_MAX_AGE = 0.5
VOLUME_STATE_PATHS = ("/volume", "/cal/vpl", "/cal/vph", "/cal/zeroPoint")
WRITE_CONVERGENCE_TIMEOUT = 2.0
DIRAC_SWITCH_TIMEOUT = 15.0


class DiracLifecycleState(Enum):
    """Integration-owned lifecycle for one receiver Dirac slot request."""

    IDLE = "idle"
    REQUESTED = "requested"
    ACCEPTED = "accepted"
    APPLYING = "applying"
    COMPLETE = "complete"
    FAILED = "failed"


_DIRAC_LIFECYCLE_TRANSITIONS = {
    DiracLifecycleState.IDLE: {DiracLifecycleState.REQUESTED},
    DiracLifecycleState.REQUESTED: {
        DiracLifecycleState.ACCEPTED,
        DiracLifecycleState.FAILED,
    },
    DiracLifecycleState.ACCEPTED: {
        DiracLifecycleState.APPLYING,
        DiracLifecycleState.COMPLETE,
        DiracLifecycleState.FAILED,
    },
    DiracLifecycleState.APPLYING: {
        DiracLifecycleState.COMPLETE,
        DiracLifecycleState.FAILED,
    },
    DiracLifecycleState.COMPLETE: {DiracLifecycleState.REQUESTED},
    DiracLifecycleState.FAILED: {DiracLifecycleState.REQUESTED},
}
def _as_dict(value: Any) -> dict:
    """Return a nested state object only when it has the expected shape."""
    return value if isinstance(value, dict) else {}


def _is_finite_number(value: Any) -> bool:
    """Check a JSON numeric value without leaking conversion overflow."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


class HTP1Device(WebSocketDevice):
    """Monoprice HTP-1 implementation using WebSocketDevice."""

    def __init__(self, device_config: HTP1Config, **kwargs):
        # Keepalive is done by the websockets library (see create_websocket), which
        # closes a dead connection so recv() returns. The framework ping loop would
        # only call a no-op send_ping, so it is disabled.
        super().__init__(device_config, reconnect=True, ping_interval=0, **kwargs)
        self._device_config = device_config
        self._state: dict[str, Any] | None = None
        self._volume_state_timestamps: dict[str, float] = {}
        self._volume_state_max_age = VOLUME_STATE_MAX_AGE
        self._clock = time.monotonic
        self._state_ready = asyncio.Event()
        self._dirac_switch_timeout = DIRAC_SWITCH_TIMEOUT
        self._dirac_request_id: str | None = None
        self._dirac_request_slot: int | None = None
        self._dirac_update_event = asyncio.Event()
        self._dirac_error: str | None = None
        self._dirac_lifecycle_state = DiracLifecycleState.IDLE
        self._dirac_target_slot_name: str | None = None
        self._dirac_failure_reason: str | None = None
        self._dirac_acceptance_timeout = 2.0
        self._dirac_operation_lock = asyncio.Lock()
        self._dirac_task: asyncio.Task | None = None
        self._dirac_volume_capture_active = False
        self._dirac_volume_snapshot: dict[str, float] | None = None
        self._dirac_volume_delta = 0
        self._dirac_volume_absolute_db: float | None = None
        self._ws: Any | None = None
        self._send_lock = asyncio.Lock()
        self._transactions = HTP1TransactionCoordinator(
            self,
            state_refresh_timeout=STATE_REFRESH_TIMEOUT,
            write_convergence_timeout=WRITE_CONVERGENCE_TIMEOUT,
        )
        self._state_update_event = self._transactions.state_update_event
        self._state_update_paths = self._transactions.state_update_paths
        self._transaction_lock = self._transactions.lock
        self._connection_generation = 0

        self.events.on(DeviceEvents.CONNECTED, self._on_connected)
        self.events.on(DeviceEvents.DISCONNECTED, self._on_disconnected)

        self._sensor_data: dict[str, str] = {}
        self.current_source: str = ""
        self.source_list: list[str] = []
        self.slot_names: list[str] = []
        self._slot_index: dict[str, int] = {}
        self.dirac_slot_name: str = ""
        self.sound_mode_display: str = ""
        self.surround_mode: str = ""
        self.volume_db: int = -30
        self.muted: bool = False
        self.power: bool = False
        self.vpl: int = -80
        self.vph: int = 12
        self.zp: int = 0
        self.ss_mute = "off"
        self.ss_preset = 0
        self.ss_trim = 0
        self.beq_active: str = ""

    async def _on_connected(self, identifier: str) -> None:
        _LOG.info("[%s] WebSocket connected", self.log_id)
        self._connection_generation += 1
        self._state = None
        self._volume_state_timestamps.clear()
        self._state_ready.clear()
        await asyncio.sleep(0.1)
        await self.send_message("getmso")
        try:
            await asyncio.wait_for(self._state_ready.wait(), timeout=5.0)
            _LOG.info("[%s] Initial state received", self.log_id)
            self._parse_state()
            self.push_update()
        except asyncio.TimeoutError:
            _LOG.warning("[%s] Timeout waiting for initial state", self.log_id)


    async def _on_disconnected(self, identifier: str) -> None:
        _LOG.info("[%s] WebSocket disconnected", self.log_id)
        self._connection_generation += 1
        self._state = None
        self._volume_state_timestamps.clear()
        self._state_ready.set()
        self._transactions.wake_waiters()
        self._dirac_update_event.set()
        self._sensor_data = {}
        self.push_update()

    @property
    def identifier(self) -> str:
        return self._device_config.identifier

    @property
    def name(self) -> str:
        return self._device_config.name

    @property
    def address(self) -> str:
        return self._device_config.host

    @property
    def log_id(self) -> str:
        return f"{self.name} ({self.address})"

    @property
    def websocket_url(self) -> str:
        return f"ws://{self._device_config.host}:{self._device_config.port}/ws/controller"

    def get_sensor_value(self, key: str) -> str:
        return self._sensor_data.get(key, "")

    async def create_websocket(self) -> Any:
        _LOG.info("[%s] Creating WebSocket connection to %s", self.log_id, self.websocket_url)
        logging.getLogger("websockets").setLevel(logging.INFO)
        self._ws = await websockets.connect(
            self.websocket_url,
            ping_interval=KEEPALIVE_INTERVAL,
            ping_timeout=KEEPALIVE_TIMEOUT,
            close_timeout=5,
        )
        return self._ws

    async def close_websocket(self) -> None:
        if self._ws:
            await self._ws.close()

    async def receive_message(self) -> str | None:
        if not self._ws:
            return None
        while True:
            try:
                message = await self._ws.recv()
            except websockets.ConnectionClosed:
                _LOG.info("[%s] WebSocket connection closed", self.log_id)
                self._on_connection_lost()
                return None
            except Exception as err:
                _LOG.error("[%s] Error receiving message: %s", self.log_id, err)
                self._on_connection_lost()
                return None
            if isinstance(message, str):
                return message

    def _on_connection_lost(self) -> None:
        """Mark the device offline right away so entities show UNAVAILABLE."""
        self._is_connected = False
        self._connection_generation += 1
        self._state = None
        self._volume_state_timestamps.clear()
        # Wake in-flight state, transaction, and Dirac lifecycle waiters.
        self._state_ready.set()
        self._transactions.wake_waiters()
        self._dirac_update_event.set()
        self._sensor_data = {}
        self.push_update()

    async def handle_message(self, message: str) -> None:
        if " " not in message:
            return

        cmd, payload = message.split(" ", 1)

        # The receiver uses plain-text error frames for rejected commands.
        # Handle these before JSON decoding so the actual reason is retained.
        if cmd == "error":
            error = payload.strip() or "HTP-1 rejected the command"
            if self._dirac_lifecycle_state is DiracLifecycleState.REQUESTED:
                self._dirac_error = error
                self._dirac_update_event.set()
            else:
                self._transactions.notify_receiver_error(error)
            _LOG.warning("[%s] HTP-1 command error: %s", self.log_id, error)
            return

        try:
            data = json.loads(payload)
        except json.JSONDecodeError as err:
            _LOG.error("[%s] Failed to decode JSON payload: %s", self.log_id, err)
            if cmd in {"mso", "msoupdate"}:
                self._invalidate_state("malformed JSON payload")
                await self.send_message("getmso")
            return

        if cmd == "mso":
            if not isinstance(data, dict):
                _LOG.error("[%s] Ignoring invalid full-state payload (%s)", self.log_id, type(data).__name__)
                self._invalidate_state("invalid full-state payload")
                await self.send_message("getmso")
                return
            self._state = data
            self._record_volume_state_observation()
            self._state_ready.set()
            self._dirac_update_event.set()
            _LOG.debug("[%s] Received full state", self.log_id)
            self._parse_state()
            self.push_update()

        elif cmd == "msoupdate":
            if self._state is None:
                # getmso is sent once on connect; the full state replaces these anyway
                _LOG.debug("[%s] Ignoring msoupdate before initial state", self.log_id)
                return
            if not isinstance(data, list):
                data = [data]

            # Apply the whole update to a copy so malformed batches cannot
            # leave a partially-mutated live receiver snapshot.
            candidate_state = copy.deepcopy(self._state)
            try:
                for piece in data:
                    if not isinstance(piece, dict):
                        raise ValueError("patch entry must be an object")
                    op = piece.get("op")
                    path_str = piece.get("path", "")
                    if not isinstance(op, str) or not isinstance(path_str, str):
                        raise ValueError("patch operation and path must be strings")
                    apply_json_patch(candidate_state, op, path_str, piece.get("value"))
            except (KeyError, IndexError, TypeError, ValueError) as err:
                _LOG.error("[%s] Rejecting incomplete msoupdate; requesting fresh state: %s", self.log_id, err)
                self._invalidate_state("malformed msoupdate patch batch")
                await self.send_message("getmso")
                return

            # Preserve the receiver-generated request ID even if a later
            # update in the same receive burst restores the previous switch
            # snapshot (as happens for a standby refusal).
            for piece in data:
                if not isinstance(piece, dict) or piece.get("path") != "/cal/diracSwitch":
                    continue
                switch = piece.get("value")
                if (
                    isinstance(switch, dict)
                    and switch.get("state") == "requested"
                    and isinstance(switch.get("id"), str)
                    and isinstance(switch.get("slot"), int)
                    and not isinstance(switch.get("slot"), bool)
                ):
                    self._dirac_request_id = switch["id"]
                    self._dirac_request_slot = switch["slot"]

            self._state = candidate_state
            self._record_volume_state_observation(
                piece["path"]
                for piece in data
                if isinstance(piece, dict) and isinstance(piece.get("path"), str)
            )
            update_paths = [
                piece["path"]
                for piece in data
                if isinstance(piece, dict) and isinstance(piece.get("path"), str)
            ]
            self._transactions.notify_state_update(update_paths)
            self._dirac_update_event.set()
            self._parse_state()
            self.push_update()

    @property
    def transaction_state(self) -> dict[str, Any] | None:
        """Expose the current receiver snapshot through the transaction boundary."""
        return self._state

    @property
    def transaction_commands_blocked(self) -> bool:
        """Expose the device's Dirac write gate to the transaction coordinator."""
        return self._dirac_commands_blocked()

    async def refresh_transaction_state(self, timeout: float) -> bool:
        """Refresh and validate the receiver snapshot without exposing transport internals."""
        if not self._ws or not self.is_connected:
            self._invalidate_state("cannot refresh while disconnected")
            return False

        generation = self._connection_generation
        self._state_ready.clear()
        if not await self.send_message("getmso"):
            self._invalidate_state("failed to request fresh receiver state")
            return False
        waiter = asyncio.create_task(self._state_ready.wait())
        try:
            done, _pending = await asyncio.wait({waiter}, timeout=timeout)
            if not done:
                _LOG.warning(
                    "[%s] Timed out waiting for fresh HTP-1 state", self.log_id
                )
                self._invalidate_state("timed out waiting for fresh receiver state")
                return False
            await waiter
        finally:
            if not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)

        refreshed = (
            self.is_connected
            and self._connection_generation == generation
            and isinstance(self._state, dict)
        )
        if not refreshed:
            self._invalidate_state("connection changed during state refresh")
        return refreshed

    def _invalidate_state(self, reason: str) -> None:
        """Discard an untrustworthy snapshot until a new full mso arrives."""
        if self._state is not None:
            _LOG.warning("[%s] Invalidating cached HTP-1 state: %s", self.log_id, reason)
        self._state = None
        self._volume_state_timestamps.clear()
        self._state_ready.clear()
        # Wake waiters so they can observe that the current snapshot is no
        # longer usable instead of continuing with stale cached values.
        self._transactions.wake_waiters()
        self._dirac_update_event.set()

    def _record_volume_state_observation(self, paths=None) -> None:
        """Record monotonic observation times for volume dependencies only."""
        now = self._clock()
        if paths is None:
            for path in VOLUME_STATE_PATHS:
                self._volume_state_timestamps[path] = now
            return

        calibration_paths = {"/cal/vpl", "/cal/vph", "/cal/zeroPoint"}
        for path in paths:
            if path == "/volume":
                self._volume_state_timestamps["/volume"] = now
            elif path == "/cal":
                for dependency in calibration_paths:
                    self._volume_state_timestamps[dependency] = now
            elif path in calibration_paths:
                self._volume_state_timestamps[path] = now

    def _volume_state_is_fresh(self) -> bool:
        """Require every relative-volume dependency to have a recent observation."""
        if any(path not in self._volume_state_timestamps for path in VOLUME_STATE_PATHS):
            return False
        now = self._clock()
        return all(
            0 <= now - self._volume_state_timestamps[path] < self._volume_state_max_age
            for path in VOLUME_STATE_PATHS
        )

    def _volume_state_is_valid(self) -> bool:
        """Return whether the full snapshot contains safe relative-volume inputs."""
        state = self._state
        if not isinstance(state, dict):
            return False
        volume = state.get("volume")
        cal = state.get("cal")
        if (
            isinstance(volume, bool)
            or not isinstance(volume, int)
            or not isinstance(cal, dict)
        ):
            return False
        values = (cal.get("vpl"), cal.get("vph"), cal.get("zeroPoint"))
        if not all(_is_finite_number(value) for value in values):
            return False
        return cal["vpl"] < cal["vph"]

    @staticmethod
    def _is_eligible_input(info: Any) -> bool:
        """Return whether an input can be selected directly by the user.

        Add-on audio sources are started by their owning player and are
        intentionally hidden from manual input selection, even if malformed
        or older state reports them as visible.
        """
        return (
            isinstance(info, dict)
            and info.get("visible") is True
            and not info.get("addon")
        )

    def _parse_inputs(self) -> None:
        """Refresh input selection state through the shared pure state parser.

        Retained as a compatibility entry point for existing callers and tests;
        the parsing rules remain centralized in state_parser.py.
        """
        if not self._state:
            return
        parsed = parse_state(
            self._state,
            dirac_display_held=self._dirac_display_held,
            current_dirac_slot_name=self.dirac_slot_name,
            dirac_status_text=(
                None
                if self._dirac_lifecycle_state
                in {DiracLifecycleState.IDLE, DiracLifecycleState.COMPLETE}
                else self.dirac_status_text
            ),
            is_connected=self.is_connected,
            log_id=self.log_id,
        )
        if parsed is None:
            return
        self.current_source = parsed.current_source
        self.source_list = parsed.source_list

    def _parse_state(self) -> None:
        """Parse the current MSO snapshot and publish its derived device values."""
        if not self._state:
            return

        parsed = parse_state(
            self._state,
            dirac_display_held=self._dirac_display_held,
            current_dirac_slot_name=self.dirac_slot_name,
            dirac_status_text=(
                None
                if self._dirac_lifecycle_state
                in {DiracLifecycleState.IDLE, DiracLifecycleState.COMPLETE}
                else self.dirac_status_text
            ),
            is_connected=self.is_connected,
            log_id=self.log_id,
        )
        if parsed is None:
            return

        self.power = parsed.power
        self.muted = parsed.muted
        self.zp = parsed.zp
        self.vpl = parsed.vpl
        self.vph = parsed.vph
        self.volume_db = parsed.volume_db
        self.ss_mute = parsed.ss_mute
        self.ss_preset = parsed.ss_preset
        self.ss_trim = parsed.ss_trim
        self.current_source = parsed.current_source
        self.source_list = parsed.source_list
        self.slot_names = parsed.slot_names
        self._slot_index = parsed.slot_index
        self.dirac_slot_name = parsed.dirac_slot_name
        self.sound_mode_display = parsed.sound_mode_display
        self.surround_mode = parsed.surround_mode
        self.audio_format = parsed.audio_format
        self.output_audio_format = parsed.output_audio_format
        self.video_mode = parsed.video_mode
        self.beq_active = parsed.beq_active
        self._sensor_data = parsed.sensor_data

    async def send_message(self, message: str) -> bool:
        """Send one complete WebSocket message without overlapping other writes."""
        try:
            async with self._send_lock:
                if self._ws and self.is_connected:
                    await self._ws.send(message)
                    _LOG.debug("[%s] Sent: %s", self.log_id, message[:200])
                    return True
                return False
        except websockets.ConnectionClosed:
            _LOG.warning("[%s] Send failed: WebSocket connection is closed", self.log_id)
            return False
        except Exception as err:
            _LOG.error("[%s] Send error: %s", self.log_id, err)
            return False

    def _ensure_transactions(self) -> HTP1TransactionCoordinator:
        """Lazily initialize the coordinator for lightweight test/device instances."""
        transactions = getattr(self, "_transactions", None)
        if transactions is None:
            transactions = HTP1TransactionCoordinator(
                self,
                state_refresh_timeout=STATE_REFRESH_TIMEOUT,
                write_convergence_timeout=WRITE_CONVERGENCE_TIMEOUT,
            )
            if hasattr(self, "_transaction_lock"):
                transactions.lock = self._transaction_lock
            if hasattr(self, "_state_update_event"):
                transactions.state_update_event = self._state_update_event
            if hasattr(self, "_state_update_paths"):
                transactions.state_update_paths = self._state_update_paths
            self._transactions = transactions
            self._transaction_lock = transactions.lock
            self._state_update_event = transactions.state_update_event
            self._state_update_paths = transactions.state_update_paths
        return transactions

    @property
    def _write_convergence_timeout(self) -> float:
        return self._ensure_transactions().write_convergence_timeout

    @_write_convergence_timeout.setter
    def _write_convergence_timeout(self, value: float) -> None:
        self._ensure_transactions().write_convergence_timeout = value

    @property
    def _transaction_error(self) -> str | None:
        return self._ensure_transactions().error

    @_transaction_error.setter
    def _transaction_error(self, value: str | None) -> None:
        self._ensure_transactions().error = value

    _MISSING = HTP1TransactionCoordinator.MISSING

    async def _refresh_state_locked(self) -> bool:
        return await self._ensure_transactions().refresh_state_locked()

    @staticmethod
    def _json_pointer_value(state: Any, path: str) -> Any:
        return HTP1TransactionCoordinator.json_pointer_value(state, path)

    # Retained as compatibility helpers for existing device-level tests and
    # callers. The coordinator deliberately calls its own implementations.
    def _transaction_mismatch_path(
        self, expected_state: dict[str, Any], operations: list[dict[str, Any]]
    ) -> str | None:
        return self._ensure_transactions().mismatch_path(expected_state, operations)

    def _transaction_matches_state(
        self, expected_state: dict[str, Any], operations: list[dict[str, Any]]
    ) -> bool:
        return self._ensure_transactions().matches_state(expected_state, operations)

    @staticmethod
    def _paths_overlap(first: str, second: str) -> bool:
        return HTP1TransactionCoordinator.paths_overlap(first, second)

    async def _execute_transaction_locked(
        self,
        operations: list[dict[str, Any]],
        *,
        allow_during_dirac: bool = False,
        refresh_after_update: bool = True,
    ) -> bool:
        return await self._ensure_transactions().execute_locked(
            operations,
            allow_during_dirac=allow_during_dirac,
            refresh_after_update=refresh_after_update,
        )

    def _set_dirac_lifecycle_state(self, state: DiracLifecycleState) -> None:
        """Apply a legal lifecycle transition and publish visible status changes."""
        current = getattr(self, "_dirac_lifecycle_state", DiracLifecycleState.IDLE)
        if state is current:
            return
        if state not in _DIRAC_LIFECYCLE_TRANSITIONS[current]:
            raise ValueError(
                f"Invalid Dirac lifecycle transition: {current.value} -> {state.value}"
            )

        previous_text = self.dirac_status_text
        if state is DiracLifecycleState.REQUESTED:
            self._dirac_failure_reason = None
        elif state is DiracLifecycleState.COMPLETE:
            self._dirac_failure_reason = None
            self._dirac_target_slot_name = None
        elif state is DiracLifecycleState.FAILED and not self._dirac_failure_reason:
            self._dirac_failure_reason = "Dirac slot change failed"

        self._dirac_lifecycle_state = state
        status_text = self.dirac_status_text
        if status_text != previous_text:
            self._sensor_data["dirac_slot"] = status_text
            self.push_update()

    @property
    def dirac_status_text(self) -> str:
        """Return the user-facing status for the existing Dirac slot sensor."""
        state = getattr(self, "_dirac_lifecycle_state", DiracLifecycleState.IDLE)
        if state in {
            DiracLifecycleState.REQUESTED,
            DiracLifecycleState.ACCEPTED,
            DiracLifecycleState.APPLYING,
        }:
            target = getattr(self, "_dirac_target_slot_name", None)
            return f"Loading {target}" if target else "Loading calibration"
        if state is DiracLifecycleState.FAILED:
            reason = getattr(self, "_dirac_failure_reason", None) or "unknown error"
            normalized = reason.lower()
            if "standby" in normalized or "processor starts" in normalized:
                reason = "standby"
            elif "busy" in normalized or "applying a correction" in normalized:
                reason = "busy"
            elif "timed out" in normalized or "timeout" in normalized:
                reason = "timeout"
            else:
                reason = reason.strip().rstrip(".")
                if len(reason) > 80:
                    reason = f"{reason[:77]}..."
            return f"Not applied: {reason}"
        return self.dirac_slot_name or "Unknown"

    @property
    def _dirac_display_held(self) -> bool:
        """Keep the last confirmed slot visible until success is read back."""
        return getattr(self, "_dirac_lifecycle_state", DiracLifecycleState.IDLE) in {
            DiracLifecycleState.REQUESTED,
            DiracLifecycleState.ACCEPTED,
            DiracLifecycleState.APPLYING,
            DiracLifecycleState.FAILED,
        }

    def _dirac_commands_blocked(self) -> bool:
        """Return whether ordinary state mutations must wait for Dirac."""
        return getattr(self, "_dirac_lifecycle_state", DiracLifecycleState.IDLE) in {
            DiracLifecycleState.REQUESTED,
            DiracLifecycleState.ACCEPTED,
            DiracLifecycleState.APPLYING,
        }

    def _discard_dirac_volume_capture(self) -> None:
        """Discard volume requests captured for a Dirac operation."""
        self._dirac_volume_capture_active = False
        self._dirac_volume_snapshot = None
        self._dirac_volume_delta = 0
        self._dirac_volume_absolute_db = None

    def _begin_dirac_volume_capture(self) -> None:
        """Capture the confirmed volume coordinate system before a Dirac apply."""
        state = _as_dict(self._state)
        cal = _as_dict(state.get("cal"))
        volume = state.get("volume")
        values = {"volume": volume, "vpl": cal.get("vpl"), "vph": cal.get("vph"), "zp": cal.get("zeroPoint")}
        valid = (
            isinstance(volume, int) and not isinstance(volume, bool)
            and all(_is_finite_number(values[key]) for key in ("vpl", "vph", "zp"))
            and values["vpl"] < values["vph"]
            and values["vpl"] <= volume <= values["vph"]
        )
        self._dirac_volume_snapshot = {key: float(value) for key, value in values.items()} if valid else None
        self._dirac_volume_delta = 0
        self._dirac_volume_absolute_db = None
        self._dirac_volume_capture_active = True
        if not valid:
            _LOG.warning(
                "[%s] Cannot safely defer volume during Dirac: initial volume calibration state is invalid",
                self.log_id,
            )

    def _capture_dirac_volume_step(self, delta: int) -> bool | None:
        """Capture a relative volume request; None means no Dirac capture is active."""
        if not self._dirac_volume_capture_active:
            return None
        snapshot = self._dirac_volume_snapshot
        if snapshot is None:
            return False
        base_db = (
            self._dirac_volume_absolute_db
            if self._dirac_volume_absolute_db is not None
            else snapshot["volume"] - snapshot["zp"]
        )
        minimum_db = snapshot["vpl"] - snapshot["zp"]
        maximum_db = snapshot["vph"] - snapshot["zp"]
        target_db = max(minimum_db, min(maximum_db, base_db + self._dirac_volume_delta + delta))
        self._dirac_volume_delta = int(round(target_db - base_db))
        _LOG.debug(
            "[%s] Captured volume step %+d during Dirac (pending delta %+d dB)",
            self.log_id,
            delta,
            self._dirac_volume_delta,
        )
        return True

    def _capture_dirac_volume_raw(self, volume: int) -> bool | None:
        """Capture an absolute receiver-coordinate volume request during Dirac."""
        if not self._dirac_volume_capture_active:
            return None
        snapshot = self._dirac_volume_snapshot
        if snapshot is None or not snapshot["vpl"] <= volume <= snapshot["vph"]:
            return False
        return self._capture_dirac_volume_absolute(volume - snapshot["zp"])

    def _capture_dirac_volume_level(self, level: float) -> bool | None:
        """Capture a normalized absolute volume request during Dirac."""
        if not self._dirac_volume_capture_active:
            return None
        snapshot = self._dirac_volume_snapshot
        if snapshot is None:
            return False
        normalized = max(0.0, min(1.0, level))
        target_raw = int(round(snapshot["vpl"] + normalized * (snapshot["vph"] - snapshot["vpl"])))
        return self._capture_dirac_volume_absolute(target_raw - snapshot["zp"])

    def _capture_dirac_volume_absolute(self, target_db: float) -> bool | None:
        """Capture an absolute displayed-dB target during Dirac."""
        if not self._dirac_volume_capture_active:
            return None
        snapshot = self._dirac_volume_snapshot
        if snapshot is None:
            return False
        minimum_db = snapshot["vpl"] - snapshot["zp"]
        maximum_db = snapshot["vph"] - snapshot["zp"]
        if not minimum_db <= target_db <= maximum_db:
            return False
        self._dirac_volume_absolute_db = target_db
        self._dirac_volume_delta = 0
        _LOG.debug("[%s] Captured absolute volume target %.1f dB during Dirac", self.log_id, target_db)
        return True

    async def _set_volume_level_locked(
        self, level: float, *, allow_during_dirac: bool = False
    ) -> bool:
        """Apply a normalized volume target while the transaction lock is held."""
        if isinstance(level, bool) or not _is_finite_number(level) or not self._state or "cal" not in self._state:
            return False
        span = self.vph - self.vpl
        if span <= 0:
            return False
        level = max(0.0, min(1.0, level))
        target_db = int(round(self.vpl + (level * span)))
        target_db = max(int(self.vpl), min(int(self.vph), target_db))
        current_volume = self._state.get("volume")
        if isinstance(current_volume, bool) or not isinstance(current_volume, int):
            return False
        volume_delta = abs(target_db - current_volume)
        max_safe_jump = 5
        if volume_delta > max_safe_jump:
            target_db = current_volume + max_safe_jump if target_db > current_volume else current_volume - max_safe_jump
            _LOG.warning("[%s] Volume jump clamped to %d dB", self.log_id, target_db)
        operations = [{"op": "replace", "path": "/volume", "value": target_db}]
        if allow_during_dirac:
            return await self._execute_transaction_locked(
                operations, allow_during_dirac=True
            )
        return await self._execute_transaction_locked(operations)

    async def _apply_deferred_dirac_volume_locked(self) -> bool:
        """Apply aggregated volume intent after Dirac confirmation, under the transaction lock."""
        snapshot = self._dirac_volume_snapshot
        pending_delta = self._dirac_volume_delta
        absolute_db = self._dirac_volume_absolute_db
        self._dirac_volume_capture_active = False
        try:
            if snapshot is None or not isinstance(self._state, dict):
                return False
            if absolute_db is None and pending_delta == 0:
                return True
            target_display_db = (
                absolute_db
                if absolute_db is not None
                else snapshot["volume"] - snapshot["zp"] + pending_delta
            )
            if not all(_is_finite_number(value) for value in (self.zp, self.vpl, self.vph)) or self.vph <= self.vpl:
                return False
            # Preserve displayed dB across a calibration zero-point change.
            target_raw = int(round(target_display_db + self.zp))
            target_raw = max(int(self.vpl), min(int(self.vph), target_raw))
            current_volume = self._state.get("volume")
            if isinstance(current_volume, bool) or not isinstance(current_volume, int):
                return False
            if target_raw == current_volume:
                return True
            level = (target_raw - self.vpl) / (self.vph - self.vpl)
            return await self._set_volume_level_locked(level, allow_during_dirac=True)
        finally:
            self._discard_dirac_volume_capture()

    async def _send_transaction(self, operations: list[dict[str, Any]]) -> bool:
        """Serialize, refresh, send, and verify one receiver state transaction."""
        if self._dirac_commands_blocked():
            _LOG.warning("[%s] Rejecting state change while Dirac is applying", self.log_id)
            return False
        async with self._transaction_lock:
            if self._dirac_commands_blocked():
                return False
            if not await self._refresh_state_locked():
                return False
            return await self._execute_transaction_locked(operations)

    async def turn_on(self) -> bool:
        _LOG.info("[%s] Turning on", self.log_id)
        return await self._send_transaction([
            {"op": "replace", "path": "/powerIsOn", "value": True}
        ])

    async def turn_off(self) -> bool:
        _LOG.info("[%s] Turning off", self.log_id)
        return await self._send_transaction([
            {"op": "replace", "path": "/powerIsOn", "value": False}
        ])
    
    async def toggle_power(self) -> bool:
        if self._dirac_commands_blocked():
            return False
        _LOG.info("[%s] Toggling power", self.log_id)
        async with self._transaction_lock:
            if self._dirac_commands_blocked():
                return False
            if not await self._refresh_state_locked():
                return False
            new_state = not self.power
            return await self._execute_transaction_locked([
                {"op": "replace", "path": "/powerIsOn", "value": new_state}
            ])

    async def set_volume(self, volume: int) -> bool:
        if isinstance(volume, bool) or not isinstance(volume, int):
            _LOG.warning("[%s] Rejecting invalid volume value: %r", self.log_id, volume)
            return False
        captured = self._capture_dirac_volume_raw(volume)
        if captured is not None:
            return captured
        async with self._transaction_lock:
            captured = self._capture_dirac_volume_raw(volume)
            if captured is not None:
                return captured
            if self._dirac_commands_blocked():
                return False
            if not await self._refresh_state_locked() or not isinstance(self._state, dict):
                return False
            cal = _as_dict(self._state.get("cal"))
            vpl = cal.get("vpl")
            vph = cal.get("vph")
            if not _is_finite_number(vpl) or not _is_finite_number(vph) or vpl > vph or not vpl <= volume <= vph:
                _LOG.warning("[%s] Rejecting out-of-range volume value: %r", self.log_id, volume)
                return False
            _LOG.info("[%s] Setting volume to %d", self.log_id, volume)
            return await self._execute_transaction_locked([{"op": "replace", "path": "/volume", "value": volume}])

    async def set_volume_level(self, level: float) -> bool:
        if isinstance(level, bool) or not _is_finite_number(level):
            return False
        captured = self._capture_dirac_volume_level(level)
        if captured is not None:
            return captured
        async with self._transaction_lock:
            captured = self._capture_dirac_volume_level(level)
            if captured is not None:
                return captured
            if self._dirac_commands_blocked():
                return False
            if not await self._refresh_state_locked():
                return False
            return await self._set_volume_level_locked(level)

    async def volume_up(self) -> bool:
        captured = self._capture_dirac_volume_step(1)
        if captured is not None:
            return captured
        async with self._transaction_lock:
            captured = self._capture_dirac_volume_step(1)
            if captured is not None:
                return captured
            if self._dirac_commands_blocked():
                return False
            if not self._volume_state_is_valid() or not self._volume_state_is_fresh():
                if not await self._refresh_state_locked():
                    return False
            if not self._volume_state_is_valid() or not self._volume_state_is_fresh():
                return False
            current = self._state["volume"]
            if not _is_finite_number(self.vph):
                return False
            if current >= self.vph:
                return True
            return await self._execute_transaction_locked([{"op": "replace", "path": "/volume", "value": current + 1}])

    async def volume_down(self) -> bool:
        captured = self._capture_dirac_volume_step(-1)
        if captured is not None:
            return captured
        async with self._transaction_lock:
            captured = self._capture_dirac_volume_step(-1)
            if captured is not None:
                return captured
            if self._dirac_commands_blocked():
                return False
            if not self._volume_state_is_valid() or not self._volume_state_is_fresh():
                if not await self._refresh_state_locked():
                    return False
            if not self._volume_state_is_valid() or not self._volume_state_is_fresh():
                return False
            current = self._state["volume"]
            if not _is_finite_number(self.vpl) or not _is_finite_number(self.zp):
                return False
            limit = self.vpl - self.zp
            if current - self.zp <= limit:
                return True
            return await self._execute_transaction_locked([{"op": "replace", "path": "/volume", "value": current - 1}])

    async def mute_toggle(self, muted: bool) -> bool:
        if not isinstance(muted, bool):
            return False
        _LOG.info("[%s] Setting mute to %s", self.log_id, muted)
        return await self._send_transaction([
            {"op": "replace", "path": "/muted", "value": muted}
        ])

    async def ss_mute_toggle(self, muted: bool) -> bool:
        if not isinstance(muted, bool):
            return False
        _LOG.info("[%s] Setting seat shaker mute to %s", self.log_id, muted)
        status = "on" if muted else "off"
        return await self._send_transaction([
            {"op": "replace", "path": "/shaker/mute", "value": status}
        ])
    
    def get_number_value(self, control: str) -> int | float | None:
        """Return a Number control's live MSO value without preset fallbacks."""
        spec = NUMBER_CONTROL_SPECS.get(control)
        if spec is None or not isinstance(self._state, dict):
            return None
        value = self._json_pointer_value(self._state, spec["path"])
        return value if _is_finite_number(value) else None

    def _number_output_is_active(self, control: str, spec: dict[str, Any]) -> bool:
        """Allow shaker writes only when MSO reports a valid, non-off output."""
        if not spec["requires_shaker_output"]:
            return True
        shaker = _as_dict(self._state.get("shaker"))
        output = shaker.get("output")
        normalized_output = output.strip().lower() if isinstance(output, str) else ""
        if normalized_output not in VALID_SEAT_SHAKER_OUTPUTS:
            _LOG.warning(
                "[%s] Rejecting %s write while seat shaker output is off or invalid: %r",
                self.log_id,
                control,
                output,
            )
            return False
        return True

    async def _write_number_value_locked(
        self, control: str, spec: dict[str, Any], value: int | float
    ) -> bool:
        """Write a validated Number target while the transaction lock is held."""
        path = spec["path"]
        current = self._json_pointer_value(self._state, path)
        if not _is_finite_number(current):
            _LOG.warning(
                "[%s] Cannot set %s without a valid live MSO value", self.log_id, control
            )
            return False

        if not self._number_output_is_active(control, spec):
            return False

        _LOG.info("[%s] Setting %s to %s dB", self.log_id, control, value)
        return await self._execute_transaction_locked(
            [{"op": "replace", "path": path, "value": value}],
            refresh_after_update=False,
        )

    async def set_number_value(self, control: str, value: int | float) -> bool:
        """Set an absolute Number value using live state and out-of-band confirmation."""
        spec = NUMBER_CONTROL_SPECS.get(control)
        if spec is None or not _is_finite_number(value):
            return False

        minimum = spec["min"]
        maximum = spec["max"]
        step = spec["step"]
        if not minimum <= value <= maximum:
            _LOG.warning(
                "[%s] Rejecting out-of-range %s value: %r", self.log_id, control, value
            )
            return False
        step_position = (value - minimum) / step
        if not math.isclose(
            step_position, round(step_position), rel_tol=0, abs_tol=1e-8
        ):
            _LOG.warning("[%s] Rejecting off-step %s value: %r", self.log_id, control, value)
            return False

        if self._dirac_commands_blocked():
            return False
        async with self._transaction_lock:
            if self._dirac_commands_blocked() or not self.is_connected:
                return False
            if not isinstance(self._state, dict):
                return False
            return await self._write_number_value_locked(control, spec, value)

    async def adjust_number_value(
        self, control: str, direction: int, step: int | float | None = None
    ) -> bool:
        """Increment or decrement a Number using its latest cached live MSO value."""
        spec = NUMBER_CONTROL_SPECS.get(control)
        if (
            spec is None
            or isinstance(direction, bool)
            or not isinstance(direction, int)
            or direction not in (-1, 1)
        ):
            return False

        increment = spec["step"] if step is None else step
        _LOG.info(
            "[%s] Number adjustment entered: control=%s direction=%s step=%r",
            self.log_id,
            control,
            "increment" if direction == 1 else "decrement",
            increment,
        )
        if not _is_finite_number(increment) or increment <= 0:
            return False
        step_multiple = increment / spec["step"]
        valid_step = (
            step_multiple >= 1
            and math.isclose(
                step_multiple, round(step_multiple), rel_tol=0, abs_tol=1e-8
            )
            if _is_finite_number(step_multiple)
            else math.isclose(
                math.fmod(increment, spec["step"]), 0, rel_tol=0, abs_tol=1e-8
            )
        )
        if not valid_step:
            _LOG.warning(
                "[%s] Rejecting incompatible %s adjustment step: %r",
                self.log_id,
                control,
                increment,
            )
            return False

        if self._dirac_commands_blocked():
            return False
        async with self._transaction_lock:
            if self._dirac_commands_blocked() or not self.is_connected:
                return False
            if not isinstance(self._state, dict):
                return False

            current = self._json_pointer_value(self._state, spec["path"])
            if not _is_finite_number(current):
                _LOG.warning(
                    "[%s] Cannot adjust %s without a valid live MSO value",
                    self.log_id,
                    control,
                )
                return False

            minimum = spec["min"]
            maximum = spec["max"]
            base_step = spec["step"]
            current_position = (current - minimum) / base_step
            if (
                not minimum <= current <= maximum
                or not math.isclose(
                    current_position, round(current_position), rel_tol=0, abs_tol=1e-8
                )
            ):
                _LOG.warning(
                    "[%s] Cannot adjust %s from invalid or off-step live value: %r",
                    self.log_id,
                    control,
                    current,
                )
                return False

            if not self._number_output_is_active(control, spec):
                return False

            target = min(maximum, max(minimum, current + direction * increment))
            target = round(
                minimum + round((target - minimum) / base_step) * base_step, 10
            )
            if math.isclose(target, current, rel_tol=0, abs_tol=1e-10):
                _LOG.info(
                    "[%s] Number adjustment is already at its limit: control=%s current=%s direction=%s",
                    self.log_id,
                    control,
                    current,
                    "increment" if direction == 1 else "decrement",
                )
                return True

            _LOG.info(
                "[%s] Number adjustment calculated: control=%s current=%s target=%s step=%s",
                self.log_id,
                control,
                current,
                target,
                increment,
            )
            success = await self._write_number_value_locked(control, spec, target)
            _LOG.info(
                "[%s] Number adjustment write finished: control=%s target=%s success=%s",
                self.log_id,
                control,
                target,
                success,
            )
            return success

    async def set_ss_trim(self, trim: int) -> bool:
        if (
            isinstance(trim, bool)
            or not isinstance(trim, int)
            or not NUMBER_CONTROL_SPECS["seat_shaker_trim"]["min"] <= trim <= NUMBER_CONTROL_SPECS["seat_shaker_trim"]["max"]
        ):
            _LOG.warning("[%s] Rejecting invalid seat shaker trim: %r", self.log_id, trim)
            return False
        _LOG.info("[%s] Setting seat shaker trim to %d", self.log_id, trim)
        return await self._send_transaction([
            {"op": "replace", "path": "/shaker/trim", "value": trim}
        ])

    async def select_source(self, source: str) -> bool:
        if not isinstance(source, str) or not source.strip() or self._dirac_commands_blocked():
            return False
        _LOG.info("[%s] Selecting source: %s", self.log_id, source)
        async with self._transaction_lock:
            if self._dirac_commands_blocked():
                return False
            if not await self._refresh_state_locked():
                return False
            inputs = _as_dict(self._state.get("inputs"))
            for inp_id, inp_info in inputs.items():
                if (
                    self._is_eligible_input(inp_info)
                    and inp_info.get("label") == source
                ):
                    return await self._execute_transaction_locked([
                        {"op": "replace", "path": "/input", "value": inp_id}
                    ])
        _LOG.warning("[%s] Source not found in fresh receiver state: %s", self.log_id, source)
        return False

    async def select_sound_mode(self, sound_mode: str) -> bool:
        _LOG.info("[%s] Selecting sound mode: %s", self.log_id, sound_mode)
        native = sound_mode_native_values.get(sound_mode)
        if native is None:
            _LOG.warning("[%s] Unsupported sound mode: %s", self.log_id, sound_mode)
            return False
        return await self._send_transaction([
            {"op": "replace", "path": "/upmix/select", "value": native}
        ])
    
    async def select_ss_preset(self, preset_index: int) -> bool:
        if isinstance(preset_index, bool) or not isinstance(preset_index, int):
            return False
        if not 0 <= preset_index <= 5 or self._dirac_commands_blocked():
            return False
        _LOG.info("[%s] Selecting seat shaker preset: %d", self.log_id, preset_index)
        async with self._transaction_lock:
            if self._dirac_commands_blocked():
                return False
            if not await self._refresh_state_locked():
                return False
            if not isinstance(self._state.get("shaker"), dict):
                return False
            return await self._execute_transaction_locked([
                {"op": "replace", "path": "/shaker/activePreset", "value": preset_index}
            ])

    def _dirac_refusal(
        self, request_id: str, previous_reply_id: str | None
    ) -> str | None:
        """Return a refusal message correlated to this Dirac request."""
        cal = _as_dict(_as_dict(self._state).get("cal"))
        switch = _as_dict(cal.get("diracSwitch"))
        if switch.get("id") == request_id and switch.get("state") in {
            "refused", "failed", "error"
        }:
            return str(switch.get("message") or "The HTP-1 refused the Dirac slot change")

        reply = _as_dict(cal.get("diracSwitchReply"))
        reply_id = reply.get("id")
        if (
            reply.get("state") in {"refused", "failed", "error"}
            and reply_id == request_id
            and reply_id != previous_reply_id
        ):
            return str(reply.get("message") or "The HTP-1 refused the Dirac slot change")
        return None

    async def _wait_for_dirac_acceptance(
        self,
        previous_id: str | None,
        previous_reply_id: str | None,
        slot_idx: int,
        connection_generation: int,
    ) -> tuple[str | None, str | None]:
        """Wait only until the receiver accepts this request, not for DSP completion."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._dirac_acceptance_timeout
        while True:
            if self._connection_generation != connection_generation:
                return None, "HTP-1 connection was lost before Dirac accepted the slot change"

            request_id = (
                self._dirac_request_id
                if self._dirac_request_slot == slot_idx
                and self._dirac_request_id != previous_id
                else None
            )
            cal = _as_dict(_as_dict(self._state).get("cal"))
            switch = _as_dict(cal.get("diracSwitch"))
            switch_id = switch.get("id")
            if request_id is None and (
                isinstance(switch_id, str)
                and switch_id
                and switch_id != previous_id
                and switch.get("slot") == slot_idx
            ):
                request_id = switch_id

            if request_id is not None:
                refusal = self._dirac_refusal(request_id, previous_reply_id)
                if refusal:
                    return None, refusal
                if switch.get("id") == request_id and switch.get("state") in {
                    "requested", "running", "complete"
                }:
                    return request_id, None

            if self._dirac_error:
                return None, self._dirac_error

            remaining = deadline - loop.time()
            if remaining <= 0:
                return None, "Timed out waiting for the HTP-1 to accept the Dirac slot change"

            self._dirac_update_event.clear()
            # Recheck after clearing so a receiver update cannot be lost at the wait boundary.
            cal = _as_dict(_as_dict(self._state).get("cal"))
            switch = _as_dict(cal.get("diracSwitch"))
            if self._dirac_error or (
                self._dirac_request_id is not None
                and self._dirac_request_slot == slot_idx
                and self._dirac_request_id != previous_id
            ) or (
                isinstance(switch.get("id"), str)
                and switch.get("id") != previous_id
                and switch.get("slot") == slot_idx
                and switch.get("state") in {"requested", "running", "complete", "refused", "failed", "error"}
            ):
                continue
            try:
                await asyncio.wait_for(self._dirac_update_event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return None, "Timed out waiting for the HTP-1 to accept the Dirac slot change"

    async def _wait_for_dirac_completion(
        self,
        request_id: str,
        previous_reply_id: str | None,
        connection_generation: int,
    ) -> str | None:
        """Monitor the accepted request independently of ordinary device transactions."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._dirac_switch_timeout
        while True:
            if (
                not self.is_connected
                or self._connection_generation != connection_generation
            ):
                return "HTP-1 connection was lost while applying the Dirac correction"

            cal = _as_dict(_as_dict(self._state).get("cal"))
            switch = _as_dict(cal.get("diracSwitch"))
            refusal = self._dirac_refusal(request_id, previous_reply_id)
            if refusal:
                return refusal
            if switch.get("id") == request_id:
                if switch.get("state") == "complete":
                    return None
                if switch.get("state") == "running":
                    self._set_dirac_lifecycle_state(DiracLifecycleState.APPLYING)
                if switch.get("state") in {"refused", "failed", "error"}:
                    return str(switch.get("message") or "The HTP-1 refused the Dirac slot change")

            remaining = deadline - loop.time()
            if remaining <= 0:
                return "Timed out waiting for the HTP-1 to complete the Dirac slot change"

            self._dirac_update_event.clear()
            # Recheck terminal state after clearing the event.
            cal = _as_dict(_as_dict(self._state).get("cal"))
            switch = _as_dict(cal.get("diracSwitch"))
            refusal = self._dirac_refusal(request_id, previous_reply_id)
            if refusal:
                return refusal
            if switch.get("id") == request_id and switch.get("state") == "complete":
                return None
            if switch.get("id") == request_id and switch.get("state") == "running":
                self._set_dirac_lifecycle_state(DiracLifecycleState.APPLYING)
            try:
                await asyncio.wait_for(self._dirac_update_event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return "Timed out waiting for the HTP-1 to complete the Dirac slot change"

    async def _monitor_dirac_switch(
        self,
        request_id: str,
        slot_idx: int,
        previous_reply_id: str | None,
        connection_generation: int,
    ) -> None:
        """Finish a receiver-accepted Dirac operation without blocking other commands."""
        verified = False
        try:
            failure = await self._wait_for_dirac_completion(
                request_id, previous_reply_id, connection_generation
            )
            if failure:
                self._dirac_failure_reason = failure
                _LOG.warning("[%s] Dirac slot change failed: %s", self.log_id, failure)
                return

            # Serialize only the final snapshot with ordinary writes. The long
            # receiver DSP lifecycle above does not own this transaction lock.
            async with self._transaction_lock:
                if (
                    not self.is_connected
                    or self._connection_generation != connection_generation
                    or not await self._refresh_state_locked()
                ):
                    self._dirac_failure_reason = "Could not confirm the completed Dirac slot change"
                    _LOG.warning(
                        "[%s] Could not confirm the completed Dirac slot change",
                        self.log_id,
                    )
                    return
                cal = _as_dict(_as_dict(self._state).get("cal"))
                switch = _as_dict(cal.get("diracSwitch"))
                verified = (
                    switch.get("id") == request_id
                    and switch.get("state") == "complete"
                    and switch.get("slot") == slot_idx
                    and cal.get("currentdiracslot") == slot_idx
                )
                if not verified:
                    self._dirac_failure_reason = "Final slot readback did not match the requested calibration"
                    _LOG.warning(
                        "[%s] Dirac request %s completed but final slot readback did not match",
                        self.log_id,
                        request_id,
                    )
                    return

                volume_applied = await self._apply_deferred_dirac_volume_locked()
                if not volume_applied:
                    _LOG.warning("[%s] Dirac completed, but deferred volume could not be applied safely", self.log_id)
                # The receiver snapshot and request ID have both been verified;
                # release the held display using the confirmed target name.
                if self._dirac_target_slot_name:
                    self.dirac_slot_name = self._dirac_target_slot_name
                self._set_dirac_lifecycle_state(DiracLifecycleState.COMPLETE)
                self._parse_state()
                self.push_update()
                _LOG.info(
                    "[%s] Dirac slot change to index %d completed and confirmed",
                    self.log_id,
                    slot_idx,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            self._dirac_failure_reason = "Unexpected error while monitoring the Dirac slot change"
            _LOG.exception("[%s] Unexpected error monitoring Dirac slot change", self.log_id)
        finally:
            if verified:
                if self._dirac_lifecycle_state not in {
                    DiracLifecycleState.COMPLETE,
                    DiracLifecycleState.FAILED,
                }:
                    self._set_dirac_lifecycle_state(DiracLifecycleState.COMPLETE)
            else:
                if not self._dirac_failure_reason:
                    self._dirac_failure_reason = "Dirac slot change was not confirmed"
                if self._dirac_lifecycle_state is not DiracLifecycleState.FAILED:
                    self._set_dirac_lifecycle_state(DiracLifecycleState.FAILED)
                self._discard_dirac_volume_capture()
            if self._dirac_operation_lock.locked():
                self._dirac_operation_lock.release()
            self._dirac_task = None

    def _on_dirac_task_done(self, task: asyncio.Task) -> None:
        """Clean up even when a newly-created monitor is cancelled before it starts."""
        if self._dirac_task is not task:
            return
        if self._dirac_lifecycle_state in {
            DiracLifecycleState.REQUESTED,
            DiracLifecycleState.ACCEPTED,
            DiracLifecycleState.APPLYING,
        }:
            self._dirac_failure_reason = "Dirac operation monitoring stopped unexpectedly"
            self._set_dirac_lifecycle_state(DiracLifecycleState.FAILED)
            self._discard_dirac_volume_capture()
        if self._dirac_operation_lock.locked():
            self._dirac_operation_lock.release()
        self._dirac_task = None

    async def select_calibration(self, slot_name: str) -> bool:
        """Start a Dirac slot change and return once the receiver accepts it."""
        if not isinstance(slot_name, str) or not slot_name:
            return False
        if self._dirac_operation_lock.locked():
            _LOG.warning("[%s] Rejecting Dirac selection; another slot change is active", self.log_id)
            return False

        await self._dirac_operation_lock.acquire()
        handed_off = False
        try:
            async with self._transaction_lock:
                if not await self._refresh_state_locked():
                    return False
                slot_idx = self._slot_index.get(slot_name)
                if slot_idx is None:
                    return False

                cal = _as_dict(_as_dict(self._state).get("cal"))
                current_switch = _as_dict(cal.get("diracSwitch"))
                if current_switch.get("locked") is True or cal.get("diracApplying") is True:
                    _LOG.warning(
                        "[%s] Cannot change Dirac slot while the receiver is applying a correction",
                        self.log_id,
                    )
                    return False

                previous_id = current_switch.get("id")
                previous_id = previous_id if isinstance(previous_id, str) else None
                current_reply = _as_dict(cal.get("diracSwitchReply"))
                previous_reply_id = current_reply.get("id")
                previous_reply_id = previous_reply_id if isinstance(previous_reply_id, str) else None

                self._dirac_update_event.clear()
                self._dirac_error = None
                self._dirac_target_slot_name = slot_name
                self._dirac_failure_reason = None
                self._dirac_request_id = None
                self._dirac_request_slot = None
                self._begin_dirac_volume_capture()
                connection_generation = self._connection_generation
                self._set_dirac_lifecycle_state(DiracLifecycleState.REQUESTED)
                operation = {
                    "op": "replace",
                    "path": "/cal/currentdiracslot",
                    "value": slot_idx,
                }
                payload = json.dumps([operation], separators=(",", ":"))
                if not await self.send_message(f"changemso {payload}"):
                    self._dirac_failure_reason = "Could not send the Dirac slot change request"
                    self._set_dirac_lifecycle_state(DiracLifecycleState.FAILED)
                    self._discard_dirac_volume_capture()
                    self._parse_state()
                    self.push_update()
                    return False

                request_id, failure = await self._wait_for_dirac_acceptance(
                    previous_id, previous_reply_id, slot_idx, connection_generation
                )
                if failure or request_id is None:
                    _LOG.warning(
                        "[%s] Dirac slot change was not accepted: %s",
                        self.log_id,
                        failure or "No receiver request ID was observed",
                    )
                    self._dirac_failure_reason = failure or "No receiver request ID was observed"
                    self._set_dirac_lifecycle_state(DiracLifecycleState.FAILED)
                    self._discard_dirac_volume_capture()
                    self._parse_state()
                    self.push_update()
                    return False

                self._set_dirac_lifecycle_state(DiracLifecycleState.ACCEPTED)
                self._dirac_task = asyncio.create_task(
                    self._monitor_dirac_switch(
                        request_id,
                        slot_idx,
                        previous_reply_id,
                        connection_generation,
                    )
                )
                self._dirac_task.add_done_callback(self._on_dirac_task_done)
                handed_off = True
                _LOG.info(
                    "[%s] Dirac slot request %s accepted; monitoring completion in background",
                    self.log_id,
                    request_id,
                )
                return True
        finally:
            if not handed_off and self._dirac_operation_lock.locked():
                if self._dirac_lifecycle_state in {
                    DiracLifecycleState.REQUESTED,
                    DiracLifecycleState.ACCEPTED,
                    DiracLifecycleState.APPLYING,
                }:
                    if not self._dirac_failure_reason:
                        self._dirac_failure_reason = "Dirac slot change was not completed"
                    self._set_dirac_lifecycle_state(DiracLifecycleState.FAILED)
                self._discard_dirac_volume_capture()
                self._dirac_operation_lock.release()

    async def send_command(self, command: str) -> bool:
        if self._dirac_commands_blocked():
            return False
        _LOG.info("[%s] Sending menu command: %s", self.log_id, command)
        avcui_commands = {
            "send_avcui: hpe": "send_avcui: hpe",
        }
        htp1_command = avcui_commands.get(command)
        if not htp1_command:
            _LOG.warning("[%s] Unknown menu command: %s", self.log_id, command)
            return False
        return await self.send_message(htp1_command)

    async def send_http_command(self, command: str) -> bool:
        if self._dirac_commands_blocked():
            return False
        if (
            not isinstance(command, str)
            or len(command) != 4
            or any(char not in "0123456789abcdefABCDEF" for char in command)
        ):
            _LOG.warning("[%s] Rejecting invalid IR command code", self.log_id)
            return False
        _LOG.info("[%s] Sending http command: %s", self.log_id, command)
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://{self.address}:{self._device_config.port}/ircmd?code={command}", timeout=5) as response:
                    return response.status == 200
        except asyncio.TimeoutError:
            _LOG.error("[%s] HTTP command timed out", self.log_id)
            return False
        except aiohttp.ClientError as err:
            _LOG.error("[%s] HTTP command connection error: %s", self.log_id, err)
            return False
        except Exception as err:
            _LOG.error("[%s] HTTP command error: %s", self.log_id, err)
            return False

    def _get_sub_channels(self) -> list[str]:
        """Return the currently eligible PEQ channels from receiver state."""
        channels, _ = resolve_beq_channels(self._state)
        return channels or []

    def _find_empty_peq_slot(self, start_slot: int = BEQ_SLOT_START, ch: str | None = None) -> int | None:
        """Compatibility wrapper for the pure BEQ slot-selection helper."""
        return find_empty_peq_slot(self._state, start_slot, ch)

    def _get_peq_path(self, slot_idx: int, channel: str, attribute: str) -> str:
        """Compatibility wrapper for BEQ PEQ JSON Pointer construction."""
        return get_peq_path(slot_idx, channel, attribute)

    def _build_clear_beq_ops(self) -> list[dict[str, Any]] | None:
        """Build cleanup operations without performing receiver I/O."""
        operations = build_clear_beq_ops(self._state)
        if operations is None:
            _LOG.error("[%s] Unable to safely build BEQ cleanup operations", self.log_id)
        return operations

    async def clear_beq(self) -> bool:
        """Clear BEQ-tagged bands across all channels, including legacy tags."""
        if self._dirac_commands_blocked():
            return False
        async with self._transaction_lock:
            if self._dirac_commands_blocked():
                return False
            if not await self._refresh_state_locked():
                return False
            ops = self._build_clear_beq_ops()
            if ops is None:
                return False
            return await self._execute_transaction_locked(ops)

    async def load_beq(self, title: str, filters: list[dict]) -> bool:
        """Refresh, preflight, apply, and verify one complete BEQ transaction."""
        if self._dirac_commands_blocked():
            return False
        async with self._transaction_lock:
            if self._dirac_commands_blocked():
                return False
            if not await self._refresh_state_locked():
                return False
            return await self._load_beq_locked(title, filters)

    async def _load_beq_locked(self, title: str, filters: list[dict]) -> bool:
        """Preflight and apply one complete BEQ transaction under the transaction lock."""
        operations, error = build_load_beq_ops(self._state, title, filters)
        if operations is None:
            _LOG.warning("[%s] BEQ preflight failed: %s", self.log_id, error or "unknown validation error")
            return False

        # Cleanup and replacement remain one atomic transaction. The pure
        # builder preflights every target channel before any receiver writes.
        success = await self._execute_transaction_locked(operations)
        if success:
            self.beq_active = title.strip()
            _LOG.info("[%s] BEQ loaded: %s (%d filters)", self.log_id, title.strip(), len(filters))
        return success
