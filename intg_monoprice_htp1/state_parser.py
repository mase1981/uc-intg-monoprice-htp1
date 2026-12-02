"""Pure parsing of Monoprice HTP-1 MSO snapshots into integration state."""

import logging
import math
from dataclasses import dataclass
from typing import Any

from intg_monoprice_htp1.displayvalues import sound_mode_display_values

_LOG = logging.getLogger(__name__)


def _as_dict(value: Any) -> dict:
    """Return a nested state object only when it has the expected shape."""
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list:
    """Return a nested state array only when it has the expected shape."""
    return value if isinstance(value, list) else []


def _is_finite_number(value: Any) -> bool:
    """Check a JSON numeric value without accepting booleans or overflow."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _number(value: Any, default: int | float = 0) -> int | float:
    """Read a finite numeric state value without accepting booleans or strings."""
    return value if _is_finite_number(value) else default


@dataclass(frozen=True)
class ParsedHTP1State:
    """Values derived from one receiver snapshot; contains no device or I/O state."""

    power: bool
    muted: bool
    zp: int | float
    vpl: int | float
    vph: int | float
    volume_db: int | float
    ss_mute: str
    ss_preset: int
    ss_trim: int | float
    current_source: str
    source_list: list[str]
    slot_names: list[str]
    slot_index: dict[str, int]
    dirac_slot_name: str
    sound_mode_display: str
    surround_mode: str
    audio_format: str
    output_audio_format: str
    video_mode: str
    beq_active: str
    sensor_data: dict[str, str | int]


def _parse_power_and_volume(state: dict) -> dict:
    cal = _as_dict(state.get("cal"))
    power = state.get("powerIsOn", False)
    muted = state.get("muted", False)
    zp = _number(cal.get("zeroPoint"), 0)
    return {
        "power": power if isinstance(power, bool) else False,
        "muted": muted if isinstance(muted, bool) else False,
        "zp": zp,
        "vpl": _number(cal.get("vpl"), -80),
        "vph": _number(cal.get("vph"), 12),
        "volume_db": _number(state.get("volume"), 0) - zp,
    }


def _parse_seat_shakers(state: dict) -> dict:
    shaker = _as_dict(state.get("shaker"))
    mute = shaker.get("mute", "off")
    active = _number(shaker.get("activePreset"), -1)
    active_index = int(active)
    presets = _as_dict(shaker.get("presets"))
    preset = _as_dict(presets.get(str(active_index)))
    # The top-level shaker trim is the currently applied value. Preset trim is
    # only the saved value for that preset and may lag until saved.
    return {
        "ss_mute": mute if isinstance(mute, str) else "off",
        "ss_preset": active_index + 1 if 0 <= active_index <= 5 else 0,
        "ss_trim": _number(shaker.get("trim"), _number(preset.get("trim"), 0)),
    }


def _is_eligible_input(info: Any) -> bool:
    """Exclude hidden inputs and add-on sources from manual input selection."""
    return (
        isinstance(info, dict)
        and info.get("visible") is True
        and not info.get("addon")
    )


def _parse_inputs(state: dict) -> dict:
    input_id = state.get("input", "")
    source_list = []
    current_source = ""
    for input_id_entry, info in _as_dict(state.get("inputs")).items():
        if not isinstance(info, dict):
            continue
        label = info.get("label", input_id_entry)
        if not isinstance(label, str):
            continue
        has_display_label = (
            isinstance(info.get("label"), str) and bool(info["label"].strip())
        )
        if _is_eligible_input(info) and has_display_label:
            source_list.append(label)
        if input_id_entry == input_id:
            current_source = label
    return {"source_list": source_list, "current_source": current_source}


def _parse_audio_and_dirac(
    state: dict,
    *,
    dirac_display_held: bool,
    current_dirac_slot_name: str,
) -> dict:
    audio = _as_dict(state.get("status"))
    codec = audio.get("DECSourceProgram", "")
    channels = audio.get("DECProgramFormat", "")
    codec = codec if isinstance(codec, str) else ""
    channels = channels if isinstance(channels, str) else ""
    audio_format = f"{channels} {codec}".strip() if codec else (channels or "none")

    out_codec = audio.get("SurroundMode", "")
    out_channels = audio.get("ENCListeningFormat", "")
    out_codec = out_codec if isinstance(out_codec, str) else ""
    out_channels = out_channels if isinstance(out_channels, str) else ""
    output_audio_format = (
        f"{out_channels} {out_codec}".strip() if out_codec else out_channels
    )

    selected = _as_dict(state.get("upmix")).get("select", "")
    surround_mode = selected if isinstance(selected, str) else ""
    sound_mode_display = sound_mode_display_values.get(surround_mode, surround_mode)

    cal = _as_dict(state.get("cal"))
    dirac_status = cal.get("diracactive", False)
    slot_names = []
    slot_index = {}
    slots = _as_list(cal.get("slots"))
    for idx, slot in enumerate(slots):
        if not isinstance(slot, dict) or slot.get("valid") is not True:
            continue
        name = slot.get("name", "")
        if isinstance(name, str) and name:
            slot_names.append(name)
            slot_index.setdefault(name, idx)

    # The receiver changes currentdiracslot before its correction has finished
    # applying. Preserve the last confirmed name until the lifecycle monitor
    # verifies the final receiver snapshot.
    dirac_slot_name = current_dirac_slot_name if dirac_display_held else "Dirac Off"
    if not dirac_display_held:
        slot_idx = cal.get("currentdiracslot", 0)
        if (
            dirac_status == "on"
            and isinstance(slot_idx, int)
            and not isinstance(slot_idx, bool)
        ):
            if 0 <= slot_idx < len(slots):
                name = _as_dict(slots[slot_idx]).get("name", "Unknown")
                dirac_slot_name = name if isinstance(name, str) else "Unknown"
        elif dirac_status == "bypass":
            dirac_slot_name = "Dirac Bypass"

    return {
        "audio_format": audio_format,
        "output_audio_format": output_audio_format,
        "surround_mode": surround_mode,
        "sound_mode_display": sound_mode_display,
        "slot_names": slot_names,
        "slot_index": slot_index,
        "dirac_slot_name": dirac_slot_name,
    }


def _parse_video_stats(state: dict) -> dict:
    video = _as_dict(state.get("videostat"))
    keys = (
        "VideoResolution",
        "HDRstatus",
        "VideoColorSpace",
        "VideoMode",
        "VideoBitDepth",
    )
    parts = [video.get(key, "") for key in keys]
    return {
        "video_mode": " ".join(
            part for part in parts if isinstance(part, str) and part
        )
        or "-----"
    }


def _parse_sensor_data(
    state: dict,
    values: dict,
    *,
    dirac_status_text: str | None,
    is_connected: bool,
) -> dict:
    loudness = state.get("loudness", "off")
    night = state.get("night", "off")
    peq = _as_dict(state.get("peq"))
    active = peq.get("beqActive", "")
    beq_active = active if isinstance(active, str) else ""
    sensor_data = {
        "input": values["current_source"],
        "volume": str(values["volume_db"]),
        "mute": "On" if values["muted"] else "Off",
        "ss_trim": str(values["ss_trim"]),
        "ss_mute": values["ss_mute"].capitalize(),
        "ss_preset": values["ss_preset"],
        "loudness": (
            loudness.capitalize()
            if isinstance(loudness, str)
            else ("On" if loudness is True else "Off")
        ),
        "night_mode": (
            night.capitalize()
            if isinstance(night, str)
            else ("On" if night is True else "Off")
        ),
        "peq": "On" if peq.get("peqsw") is True else "Off",
        "sound_mode": values["sound_mode_display"],
        "audio_format": values["audio_format"],
        "output_audio_format": values["output_audio_format"],
        "dirac_slot": (
            dirac_status_text
            if dirac_status_text is not None
            else (values["dirac_slot_name"] or "Unknown")
        ),
        "video_mode": values["video_mode"],
        "connection": "Connected" if is_connected else "Disconnected",
        "beq_active": beq_active or "None",
    }
    return {"beq_active": beq_active, "sensor_data": sensor_data}


def parse_state(
    state: Any,
    *,
    dirac_display_held: bool = False,
    current_dirac_slot_name: str = "",
    dirac_status_text: str | None = None,
    is_connected: bool = False,
    log_id: str = "HTP-1",
) -> ParsedHTP1State | None:
    """Parse one full MSO snapshot without mutating it or performing device I/O.

    Dirac lifecycle and connection state are supplied by the device because they
    are integration-owned, not fields that can safely be inferred from MSO alone.
    """
    if not isinstance(state, dict) or not state:
        return None

    values = {
        "power": False,
        "muted": False,
        "zp": 0,
        "vpl": -80,
        "vph": 12,
        "volume_db": 0,
        "ss_mute": "off",
        "ss_preset": 0,
        "ss_trim": 0,
        "current_source": "",
        "source_list": [],
        "slot_names": [],
        "slot_index": {},
        "dirac_slot_name": current_dirac_slot_name if dirac_display_held else "Dirac Off",
        "sound_mode_display": "",
        "surround_mode": "",
        "audio_format": "none",
        "output_audio_format": "",
        "video_mode": "-----",
        "beq_active": "",
        "sensor_data": {},
    }

    sections = (
        ("power and volume", lambda: _parse_power_and_volume(state)),
        ("seat shakers", lambda: _parse_seat_shakers(state)),
        ("inputs", lambda: _parse_inputs(state)),
        (
            "audio and Dirac",
            lambda: _parse_audio_and_dirac(
                state,
                dirac_display_held=dirac_display_held,
                current_dirac_slot_name=current_dirac_slot_name,
            ),
        ),
        ("video statistics", lambda: _parse_video_stats(state)),
    )
    for section_name, parser in sections:
        try:
            values.update(parser())
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError) as err:
            _LOG.warning(
                "[%s] Ignoring malformed state section in %s: %s",
                log_id,
                section_name,
                err,
            )

    try:
        values.update(
            _parse_sensor_data(
                state,
                values,
                dirac_status_text=dirac_status_text,
                is_connected=is_connected,
            )
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError) as err:
        _LOG.warning("[%s] Ignoring malformed state section in sensors: %s", log_id, err)

    return ParsedHTP1State(**values)
