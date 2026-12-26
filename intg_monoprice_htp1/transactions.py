"""Serialized HTP-1 state transaction coordination.

This module owns the shared transaction lock and the confirmation lifecycle for
receiver state writes. HTP1Device remains responsible for WebSocket transport,
connection state, and publishing the receiver snapshot.
"""

import asyncio
import copy
import json
import logging
import re
from typing import Any, Protocol

from intg_monoprice_htp1.json_patch import apply_json_patch

_LOG = logging.getLogger(__name__)

STATE_REFRESH_TIMEOUT = 5.0
WRITE_CONVERGENCE_TIMEOUT = 2.0
POST_READBACK_CONVERGENCE_TIMEOUT = 1.5


class _TransactionDevice(Protocol):
    """Device operations required by transaction coordination.

    Transport lifecycle and receiver snapshot synchronization stay inside the
    device implementation; the coordinator consumes only this narrow contract.
    """

    @property
    def transaction_state(self) -> dict[str, Any] | None: ...

    @property
    def transaction_commands_blocked(self) -> bool: ...

    @property
    def log_id(self) -> str: ...

    async def send_message(self, message: str) -> bool: ...

    async def refresh_transaction_state(self, timeout: float) -> bool: ...


class HTP1TransactionCoordinator:
    """Serialize and verify state-changing operations against the HTP-1."""

    MISSING = object()

    def __init__(
        self,
        device: _TransactionDevice,
        *,
        state_refresh_timeout: float = STATE_REFRESH_TIMEOUT,
        write_convergence_timeout: float = WRITE_CONVERGENCE_TIMEOUT,
        post_readback_convergence_timeout: float = POST_READBACK_CONVERGENCE_TIMEOUT,
    ):
        self.device = device
        self.lock = asyncio.Lock()
        self.state_update_event = asyncio.Event()
        self.state_update_paths: set[str] = set()
        self.state_update_sequence = 0
        self.state_update_path_versions: dict[str, int] = {}
        self.error: str | None = None
        self.state_refresh_timeout = state_refresh_timeout
        self.write_convergence_timeout = write_convergence_timeout
        self.post_readback_convergence_timeout = post_readback_convergence_timeout

    def notify_state_update(self, paths: list[str]) -> None:
        """Record receiver patch paths and wake the active transaction waiter."""
        if paths:
            self.state_update_sequence += 1
            for path in paths:
                self.state_update_paths.add(path)
                self.state_update_path_versions[path] = self.state_update_sequence
        self.state_update_event.set()

    def notify_receiver_error(self, error: str) -> None:
        """Record a receiver command rejection and wake the active transaction."""
        self.error = error
        self.state_update_event.set()

    def wake_waiters(self) -> None:
        """Wake transaction waiters when the receiver snapshot becomes unusable."""
        self.state_update_event.set()

    async def refresh_state_locked(self) -> bool:
        """Request a fresh receiver snapshot through the device boundary."""
        return await self.device.refresh_transaction_state(self.state_refresh_timeout)

    @staticmethod
    def json_pointer_value(state: Any, path: str) -> Any:
        """Read a JSON Pointer path, returning a sentinel when it is absent."""
        missing = HTP1TransactionCoordinator.MISSING
        if not isinstance(path, str) or not path.startswith("/"):
            return missing
        current = state
        for raw_segment in path[1:].split("/"):
            if re.search(r"~(?![01])", raw_segment):
                return missing
            segment = raw_segment.replace("~1", "/").replace("~0", "~")
            if isinstance(current, dict):
                if segment not in current:
                    return missing
                current = current[segment]
            elif isinstance(current, list):
                if not segment.isdecimal():
                    return missing
                index = int(segment)
                if index >= len(current):
                    return missing
                current = current[index]
            else:
                return missing
        return current

    def mismatch_path(
        self, expected_state: dict[str, Any], operations: list[dict[str, Any]]
    ) -> str | None:
        """Return the first touched path that differs, without logging transient state."""
        device = self.device
        if not isinstance(device.transaction_state, dict):
            return "<no state>"
        for path in dict.fromkeys(operation["path"] for operation in operations):
            expected = self.json_pointer_value(expected_state, path)
            actual = self.json_pointer_value(device.transaction_state, path)
            if expected is self.MISSING or actual is self.MISSING:
                if expected is not actual:
                    return path
            elif expected != actual:
                return path
        return None

    def matches_state(
        self, expected_state: dict[str, Any], operations: list[dict[str, Any]]
    ) -> bool:
        """Quiet predicate used while waiting for live receiver-state convergence."""
        return self.mismatch_path(expected_state, operations) is None

    @staticmethod
    def paths_overlap(first: str, second: str) -> bool:
        """Return whether two JSON Pointer paths refer to overlapping state."""
        return (
            first == second
            or first.startswith(second.rstrip("/") + "/")
            or second.startswith(first.rstrip("/") + "/")
        )

    async def wait_for_update_locked(
        self, expected_state: dict[str, Any], operations: list[dict[str, Any]]
    ) -> None:
        """Wait briefly for a relevant live patch; full snapshot remains authoritative."""
        device = self.device
        paths = [operation["path"] for operation in operations]
        if self.matches_state(expected_state, operations):
            return

        deadline = asyncio.get_running_loop().time() + self.write_convergence_timeout
        while True:
            if self.error:
                return
            relevant_update = any(
                self.paths_overlap(updated, target)
                for updated in self.state_update_paths
                for target in paths
            )
            if relevant_update and self.matches_state(expected_state, operations):
                return

            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                _LOG.warning(
                    "[%s] Timed out waiting for live state convergence; confirming with getmso",
                    device.log_id,
                )
                return

            self.state_update_event.clear()
            try:
                await asyncio.wait_for(
                    self.state_update_event.wait(), timeout=remaining
                )
            except asyncio.TimeoutError:
                _LOG.warning(
                    "[%s] Timed out waiting for live state convergence; confirming with getmso",
                    device.log_id,
                )
                return

    @staticmethod
    def _is_volume_only_transaction(operations: list[dict[str, Any]]) -> bool:
        """Limit late post-readback confirmation to direct master-volume writes."""
        return bool(operations) and all(
            operation.get("path") == "/volume" for operation in operations
        )

    async def wait_for_late_convergence_locked(
        self,
        expected_state: dict[str, Any],
        operations: list[dict[str, Any]],
        *,
        after_sequence: int,
        timeout: float,
    ) -> bool:
        """Accept only a matching state observed after the stale full readback."""
        device = self.device
        target_paths = [operation["path"] for operation in operations]
        deadline = asyncio.get_running_loop().time() + timeout

        while True:
            if self.error or not isinstance(device.transaction_state, dict):
                return False

            relevant_late_update = any(
                version > after_sequence
                and self.paths_overlap(updated_path, target_path)
                for updated_path, version in self.state_update_path_versions.items()
                for target_path in target_paths
            )
            if relevant_late_update and self.matches_state(expected_state, operations):
                _LOG.info(
                    "[%s] Receiver volume state converged after stale getmso readback",
                    device.log_id,
                )
                return True

            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False

            self.state_update_event.clear()
            # Recheck after clearing to avoid losing an update at the wait boundary.
            if self.error or not isinstance(device.transaction_state, dict):
                return False
            relevant_late_update = any(
                version > after_sequence
                and self.paths_overlap(updated_path, target_path)
                for updated_path, version in self.state_update_path_versions.items()
                for target_path in target_paths
            )
            if relevant_late_update and self.matches_state(expected_state, operations):
                continue

            try:
                await asyncio.wait_for(self.state_update_event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return False

    async def execute_locked(
        self,
        operations: list[dict[str, Any]],
        *,
        allow_during_dirac: bool = False,
        refresh_after_update: bool = True,
    ) -> bool:
        """Write and confirm via live updates, with an optional full-state fallback."""
        device = self.device
        if not operations:
            return True
        if device.transaction_commands_blocked and not allow_during_dirac:
            _LOG.warning("[%s] Rejecting state write while Dirac is applying", device.log_id)
            return False
        if not isinstance(device.transaction_state, dict):
            return False

        expected_state = copy.deepcopy(device.transaction_state)
        try:
            for operation in operations:
                apply_json_patch(
                    expected_state,
                    operation["op"],
                    operation["path"],
                    operation.get("value"),
                )
        except (KeyError, IndexError, TypeError, ValueError) as err:
            _LOG.error("[%s] Cannot prepare transaction readback: %s", device.log_id, err)
            return False

        payload = json.dumps(operations, separators=(",", ":"))
        self.state_update_paths.clear()
        self.state_update_event.clear()
        self.error = None
        if not await device.send_message(f"changemso {payload}"):
            return False

        await self.wait_for_update_locked(expected_state, operations)
        if self.error:
            _LOG.warning(
                "[%s] Receiver rejected state transaction: %s",
                device.log_id,
                self.error,
            )
            return False
        # Number controls can trust a matching out-of-band patch as confirmation.
        # Keep the full getmso fallback when no matching update arrived.
        update_sequence_before_refresh = None
        if not (
            not refresh_after_update
            and self.matches_state(expected_state, operations)
        ):
            # A live patch received after this point but after a stale mso response
            # can confirm convergence; earlier patches cannot.
            update_sequence_before_refresh = self.state_update_sequence
            if not await self.refresh_state_locked():
                return False
        if self.error:
            _LOG.warning(
                "[%s] Receiver rejected state transaction: %s",
                device.log_id,
                self.error,
            )
            return False
        mismatch_path = self.mismatch_path(expected_state, operations)
        if mismatch_path is None:
            return True
        if (
            update_sequence_before_refresh is not None
            and self._is_volume_only_transaction(operations)
            and await self.wait_for_late_convergence_locked(
                expected_state,
                operations,
                after_sequence=update_sequence_before_refresh,
                timeout=self.post_readback_convergence_timeout,
            )
        ):
            return True
        if mismatch_path == "<no state>":
            _LOG.error("[%s] Receiver did not apply transaction path: no state returned", device.log_id)
        else:
            expected = self.json_pointer_value(expected_state, mismatch_path)
            actual = self.json_pointer_value(device.transaction_state, mismatch_path)
            if expected is self.MISSING or actual is self.MISSING:
                _LOG.error(
                    "[%s] Receiver did not apply transaction path %s",
                    device.log_id,
                    mismatch_path,
                )
            else:
                _LOG.error(
                    "[%s] Receiver state mismatch after transaction at %s",
                    device.log_id,
                    mismatch_path,
                )
        return False
