"""Pure BEQ validation and HTP-1 PEQ JSON Patch construction.

Pre placement uses the LFE PEQ channel (sub1) before Dirac. Post placement
replicates filters across every configured subwoofer output, but only while
Dirac is Off or Bypassed. This module performs no receiver I/O.
"""

import math
import re
from typing import Any

FILTER_TYPE_MAP = {"PeakingEQ": 0, "LowShelf": 1, "HighShelf": 2}
BEQ_SLOT_START = 0
BEQ_SLOT_END = 15
NEUTRAL_FILTER = {"Fc": 100, "gaindB": 0, "Q": 1, "FilterType": 0}
_SUB_CHANNEL_PATTERN = re.compile(r"^sub[0-9]+$", re.IGNORECASE)


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _is_finite_number(value: Any) -> bool:
    """Check JSON numeric values without accepting bool or overflowing."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def resolve_beq_channels(state: dict[str, Any] | None) -> tuple[list[str] | None, str | None]:
    """Resolve BEQ target channels from the current receiver state.

    Pre placement uses the LFE PEQ path represented by sub1. Post placement
    duplicates filters across every present subwoofer output and is safe only
    when Dirac is explicitly off or bypassed.
    """
    if not isinstance(state, dict):
        return None, "receiver state is unavailable"

    peq = _as_dict(state.get("peq"))
    location = peq.get("location")
    if location == "pre":
        return ["sub1"], None
    if location != "post":
        return None, f"unknown PEQ placement: {location!r}"

    cal = _as_dict(state.get("cal"))
    dirac_state = cal.get("diracactive")
    if dirac_state not in ("off", "bypass"):
        return None, f"Post PEQ requires Dirac Off or Bypass; current Dirac state is {dirac_state!r}"

    groups = _as_dict(_as_dict(state.get("speakers")).get("groups"))
    channels = sorted(
        (
            name for name, group in groups.items()
            if isinstance(name, str)
            and _SUB_CHANNEL_PATTERN.fullmatch(name)
            and _as_dict(group).get("present") is True
        ),
        key=lambda name: int(name[3:]),
    )
    if not channels:
        return None, "Post PEQ has no configured subwoofer outputs"
    return channels, None


def get_beq_eligibility(state: dict[str, Any] | None) -> tuple[list[str] | None, str | None]:
    """Apply receiver permission and calibration gates, then resolve channels."""
    if not isinstance(state, dict):
        return None, "receiver state is unavailable"

    cal = _as_dict(state.get("cal"))
    allow_beq = cal.get("allowBEQ")
    if "allowBEQ" in cal and allow_beq != "yes":
        return None, "BEQ is disabled by the receiver (cal.allowBEQ is not 'yes')"
    if cal.get("caltoolconnected") is True:
        return None, "BEQ cannot be loaded while the Dirac calibration tool is connected"
    if "caltoolconnected" in cal and cal["caltoolconnected"] is not False:
        return None, "receiver calibration-tool connection state is unknown"

    return resolve_beq_channels(state)


def get_peq_path(slot_idx: int, channel: str, attribute: str) -> str:
    """Construct a JSON Pointer for one HTP-1 PEQ field."""
    return f"/peq/slots/{slot_idx}/channels/{channel}/{attribute}"


def _valid_peq_record(channel_data: dict) -> bool:
    """Require a complete, finite PEQ record with a supported filter type."""
    filter_type = channel_data.get("FilterType")
    return (
        all(key in channel_data for key in NEUTRAL_FILTER)
        and all(_is_finite_number(channel_data.get(key)) for key in ("Fc", "gaindB", "Q"))
        and not isinstance(filter_type, bool)
        and isinstance(filter_type, int)
        and filter_type in FILTER_TYPE_MAP.values()
    )


def _is_unused_peq_record(channel_data: dict) -> bool:
    """Only the exact receiver-default coefficient tuple is considered unused."""
    return all(channel_data.get(key) == value for key, value in NEUTRAL_FILTER.items())


def find_empty_peq_slot(
    state: dict[str, Any] | None,
    start_slot: int = BEQ_SLOT_START,
    channel: str | None = None,
) -> int | None:
    """Find a BEQ-owned or completely neutral PEQ record for one channel."""
    if (
        not isinstance(state, dict)
        or isinstance(start_slot, bool)
        or not isinstance(start_slot, int)
        or not isinstance(channel, str)
    ):
        return None

    peq = _as_dict(state.get("peq"))
    slots = peq.get("slots")
    if not isinstance(slots, list):
        return None

    for index in range(max(0, start_slot), min(BEQ_SLOT_END + 1, len(slots))):
        slot = _as_dict(slots[index])
        channel_data = _as_dict(_as_dict(slot.get("channels")).get(channel))
        if not _valid_peq_record(channel_data):
            continue
        # A bypassed band is not an active PEQ slot and must never be
        # selected for BEQ, even when it is tagged as a previous BEQ band.
        if channel_data.get("bypass"):
            continue
        if channel_data.get("beq") is True or _is_unused_peq_record(channel_data):
            return index

    return None


def build_clear_beq_ops(state: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """Build cleanup operations for all tagged BEQ bands, including legacy tags."""
    if not isinstance(state, dict):
        return None
    peq = state.get("peq")
    if not isinstance(peq, dict):
        return None
    slots = peq.get("slots")
    if not isinstance(slots, list) or not slots:
        return None

    ops: list[dict[str, Any]] = []
    for index, slot in enumerate(slots[: BEQ_SLOT_END + 1]):
        channels = _as_dict(_as_dict(slot).get("channels"))
        for channel, raw_channel_data in channels.items():
            if not isinstance(channel, str):
                continue
            channel_data = _as_dict(raw_channel_data)
            if channel_data.get("beq") is not True:
                continue
            if not _valid_peq_record(channel_data):
                return None
            ops.extend(
                [
                    {"op": "replace", "path": get_peq_path(index, channel, "Fc"), "value": 100},
                    {"op": "replace", "path": get_peq_path(index, channel, "gaindB"), "value": 0},
                    {"op": "replace", "path": get_peq_path(index, channel, "Q"), "value": 1},
                    {"op": "replace", "path": get_peq_path(index, channel, "FilterType"), "value": 0},
                    {"op": "remove", "path": get_peq_path(index, channel, "beq")},
                ]
            )

    if "beqActive" in peq:
        ops.append({"op": "remove", "path": "/peq/beqActive"})
    return ops


def normalize_beq_filters(filters: Any) -> list[dict[str, Any]] | None:
    """Validate filter records and clamp coefficients to HTP-1 processor limits."""
    if not isinstance(filters, list) or not 1 <= len(filters) <= BEQ_SLOT_END + 1:
        return None

    normalized: list[dict[str, Any]] = []
    for filt in filters:
        if not isinstance(filt, dict):
            return None
        filter_type = filt.get("type", "PeakingEQ")
        if not isinstance(filter_type, str) or filter_type not in FILTER_TYPE_MAP:
            return None
        values = {
            key: filt.get(key, default)
            for key, default in (("freq", 100), ("gain", 0), ("q", 1))
        }
        if any(not _is_finite_number(value) for value in values.values()):
            return None
        normalized.append(
            {
                "type": filter_type,
                "freq": min(max(values["freq"], 10), 20000),
                "gain": min(max(values["gain"], -99), 20),
                "q": min(max(values["q"], 0.1), 10),
            }
        )
    return normalized


def build_load_beq_ops(
    state: dict[str, Any] | None,
    title: str,
    filters: Any,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Preflight every target channel and build one atomic BEQ transaction."""
    if not isinstance(state, dict) or not isinstance(title, str) or not title.strip():
        return None, "invalid BEQ state or title"

    normalized_filters = normalize_beq_filters(filters)
    if normalized_filters is None:
        return None, "invalid BEQ filter list"

    peq = state.get("peq")
    if not isinstance(peq, dict) or not isinstance(peq.get("peqsw"), bool):
        return None, "BEQ requires a valid PEQ state"
    slots = peq.get("slots")
    if not isinstance(slots, list) or not slots:
        return None, "BEQ requires PEQ slots"

    channels, eligibility_error = get_beq_eligibility(state)
    if channels is None:
        return None, eligibility_error or "BEQ is unavailable"

    # Plan every channel independently before creating any write operations.
    # PEQ slot records are shared by index but hold independent channel filters.
    next_slot = {channel: BEQ_SLOT_START for channel in channels}
    assignments: list[tuple[dict[str, Any], list[tuple[int, str]]]] = []
    for filt in normalized_filters:
        filter_assignments: list[tuple[int, str]] = []
        for channel in channels:
            slot_idx = find_empty_peq_slot(state, next_slot[channel], channel)
            if slot_idx is None:
                return None, (
                    f"not enough free PEQ slots for BEQ {title!r} on "
                    f"{channel} ({len(normalized_filters)} filters)"
                )
            filter_assignments.append((slot_idx, channel))
            next_slot[channel] = slot_idx + 1
        assignments.append((filt, filter_assignments))

    clear_ops = build_clear_beq_ops(state)
    if clear_ops is None:
        return None, "unable to safely clear existing BEQ filters"

    filter_ops: list[dict[str, Any]] = []
    for filt, filter_assignments in assignments:
        for slot_idx, channel in filter_assignments:
            filter_ops.extend(
                [
                    {"op": "replace", "path": get_peq_path(slot_idx, channel, "Fc"), "value": filt["freq"]},
                    {"op": "replace", "path": get_peq_path(slot_idx, channel, "gaindB"), "value": filt["gain"]},
                    {"op": "replace", "path": get_peq_path(slot_idx, channel, "Q"), "value": filt["q"]},
                    {"op": "replace", "path": get_peq_path(slot_idx, channel, "FilterType"), "value": FILTER_TYPE_MAP[filt["type"]]},
                    {"op": "add", "path": get_peq_path(slot_idx, channel, "beq"), "value": True},
                ]
            )

    operations = clear_ops + filter_ops + [
        {"op": "add", "path": "/peq/beqActive", "value": title.strip()},
        {"op": "replace", "path": "/peq/peqsw", "value": True},
    ]
    return operations, None
