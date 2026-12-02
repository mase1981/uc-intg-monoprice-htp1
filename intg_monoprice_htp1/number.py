"""
Monoprice HTP-1 Number entities.

:copyright: (c) 2026 by Meir Miyara.
:license: MPL-2.0, see LICENSE for more details.
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any

from ucapi import StatusCodes
from ucapi.number import Attributes, Commands, DeviceClasses, DisplayMode, Options, States
from ucapi_framework import NumberEntity
from intg_monoprice_htp1.number_specs import NUMBER_CONTROL_SPECS

if TYPE_CHECKING:
    from intg_monoprice_htp1.config import HTP1Config
    from intg_monoprice_htp1.device import HTP1Device

_LOG = logging.getLogger(__name__)


def _is_finite_number(value: Any) -> bool:
    """Validate numeric command values without accepting booleans or overflow."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


class HTP1Number(NumberEntity):
    """Generic HTP-1 Number entity using the sensor/select subscribe pattern."""

    def __init__(
        self,
        entity_id: str,
        name: str,
        device: HTP1Device,
        control: str,
        minimum: int | float,
        maximum: int | float,
        step: int | float,
        decimals: int,
    ):
        super().__init__(
            entity_id,
            name,
            [],
            {
                Attributes.STATE: States.UNKNOWN,
                Attributes.VALUE: None,
            },
            device_class=DeviceClasses.AUDIO_LEVEL,
            options={
                Options.MIN: minimum,
                Options.MAX: maximum,
                Options.STEP: step,
                Options.DECIMALS: decimals,
                Options.UNIT: "dB",
                Options.READABLE: True,
                Options.DISPLAY_MODE: DisplayMode.STEPPER,
            },
            cmd_handler=self._handle_command,
        )
        self._device = device
        self._control = control
        self._minimum = minimum
        self._maximum = maximum
        self._step = step
        self.subscribe_to_device(device)

    async def sync_state(self):
        if not self._device.is_connected:
            self.set_attributes(state=States.UNAVAILABLE, value=None, update=True)
            return

        value = self._device.get_number_value(self._control)
        self.set_attributes(state=States.ON, value=value, update=True)

    async def _handle_command(
        self,
        entity: Any,
        cmd_id: str,
        params: dict[str, Any] | None,
        websocket: Any | None = None,
    ) -> StatusCodes:
        _LOG.info(
            "[%s] Number command received: entity=%s control=%s command=%s params=%r",
            self._device.log_id,
            self.id,
            self._control,
            cmd_id,
            params,
        )
        if cmd_id in (Commands.INCREMENT, Commands.DECREMENT):
            if params is not None and not isinstance(params, dict):
                return StatusCodes.BAD_REQUEST
            step = params.get("step") if isinstance(params, dict) else None
            if step is not None:
                if not _is_finite_number(step) or step <= 0:
                    return StatusCodes.BAD_REQUEST
                step_multiple = step / self._step
                valid_step = (
                    step_multiple >= 1
                    and math.isclose(
                        step_multiple,
                        round(step_multiple),
                        rel_tol=0,
                        abs_tol=1e-8,
                    )
                    if _is_finite_number(step_multiple)
                    else math.isclose(
                        math.fmod(step, self._step),
                        0,
                        rel_tol=0,
                        abs_tol=1e-8,
                    )
                )
                if not valid_step:
                    return StatusCodes.BAD_REQUEST
            if not self._device.is_connected:
                return StatusCodes.SERVER_ERROR
            try:
                direction = 1 if cmd_id == Commands.INCREMENT else -1
                success = await self._device.adjust_number_value(
                    self._control, direction, step
                )
                status = StatusCodes.OK if success else StatusCodes.SERVER_ERROR
                _LOG.info(
                    "[%s] Number command completed: control=%s command=%s success=%s status=%s",
                    self._device.log_id,
                    self._control,
                    cmd_id,
                    success,
                    status,
                )
                return status
            except Exception as err:
                _LOG.error(
                    "[%s] Failed to adjust %s: %s",
                    self._device.log_id,
                    self.name,
                    err,
                )
                return StatusCodes.SERVER_ERROR

        if cmd_id != Commands.SET_VALUE:
            return StatusCodes.NOT_IMPLEMENTED
        value = params.get("value") if isinstance(params, dict) else None
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not _is_finite_number(value)
            or not self._minimum <= value <= self._maximum
        ):
            return StatusCodes.BAD_REQUEST

        step_position = (value - self._minimum) / self._step
        if not math.isclose(step_position, round(step_position), rel_tol=0, abs_tol=1e-8):
            return StatusCodes.BAD_REQUEST
        if not self._device.is_connected:
            return StatusCodes.SERVER_ERROR

        try:
            success = await self._device.set_number_value(self._control, value)
            return StatusCodes.OK if success else StatusCodes.SERVER_ERROR
        except Exception as err:
            _LOG.error("[%s] Failed to set %s to %s: %s", self._device.log_id, self.name, value, err)
            return StatusCodes.SERVER_ERROR


def create_numbers(config: HTP1Config, device: HTP1Device) -> list[HTP1Number]:
    """Create live MSO Number entities for HTP-1 controls."""
    device_id = config.identifier
    name = config.name

    entities = [
        HTP1Number(
            f"number.{device_id}.{control}",
            f"{name} {spec['label']}",
            device,
            control,
            spec["min"],
            spec["max"],
            spec["step"],
            spec["decimals"],
        )
        for control, spec in NUMBER_CONTROL_SPECS.items()
    ]

    _LOG.info("Created %d Number entities for %s", len(entities), name)
    return entities
