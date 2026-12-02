"""Pure BEQ validation and HTP-1 PEQ JSON Patch construction.

This module deliberately does not perform receiver I/O. BEQ is applied to the
pre-Dirac LFE path only: on the HTP-1 that path is represented by PEQ channel
sub1. Legacy BEQ tags on other channels are still cleared safely.
"""

import math
from typing import Any

FILTER_TYPE_MAP = {"PeakingEQ": 0, "LowShelf": 1, "HighShelf": 2}
BEQ_SLOT_START = 0
BEQ_SLOT_END = 15
BEQ_CHANNELS = ("sub1",)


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


def get_peq_path(slot_idx: int, channel: str, attribute: str) -> str:
    """Construct a JSON Pointer for one HTP-1 PEQ field."""
    return f"/peq/slots/{slot_idx}/channels/{channel}/{attribute}"


def find_empty_peq_slot(
    state: dict[str, Any] | None,
    start_slot: int = BEQ_SLOT_START,
    channel: str | None = None,
) -> int | None:
    """Find a reusable complete PEQ record for the requested channel."""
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
    required = ("Fc", "gaindB", "Q", "FilterType")

    for index in range(max(0, start_slot), min(BEQ_SLOT_END + 1, len(slots))):
        slot = _as_dict(slots[index])
        channel_data = _as_dict(_as_dict(slot.get("channels")).get(channel))
        if not all(key in channel_data for key in required):
            continue

        freq = channel_data.get("Fc")
        gain = channel_data.get("gaindB")
        q_value = channel_data.get("Q")
        filter_type = channel_data.get("FilterType")
        if (
            not _is_finite_number(freq)
            or not _is_finite_number(gain)
            or not _is_finite_number(q_value)
            or isinstance(filter_type, bool)
            or not isinstance(filter_type, int)
            or filter_type not in FILTER_TYPE_MAP.values()
        ):
            continue
        if gain == 0 or channel_data.get("beq") is True:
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
    required = ("Fc", "gaindB", "Q", "FilterType")
    for index, slot in enumerate(slots[: BEQ_SLOT_END + 1]):
        channels = _as_dict(_as_dict(slot).get("channels"))
        for channel, raw_channel_data in channels.items():
            if not isinstance(channel, str):
                continue
            channel_data = _as_dict(raw_channel_data)
            if channel_data.get("beq") is not True:
                continue
            filter_type = channel_data.get("FilterType")
            if (
                not all(key in channel_data for key in required)
                or any(
                    not _is_finite_number(channel_data.get(key))
                    for key in ("Fc", "gaindB", "Q")
                )
                or isinstance(filter_type, bool)
                or not isinstance(filter_type, int)
                or filter_type not in FILTER_TYPE_MAP.values()
            ):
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
        values = {key: filt.get(key, default) for key, default in (
            ("freq", 100), ("gain", 0), ("q", 1)
        )}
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
    """Preflight state and build one atomic clear-and-replace BEQ transaction.

    Newly loaded filters are intentionally allocated only on sub1. Cleanup
    remains broader so stale BEQ tags from historical versions on other
    channels can be removed without leaving orphaned filters behind.
    """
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
    if peq.get("location") != "pre":
        return None, f"BEQ requires PEQ Location to be Pre-Dirac; current placement is {peq.get('location')!r}"

    next_slot = BEQ_SLOT_START
    filter_ops: list[dict[str, Any]] = []
    for filt in normalized_filters:
        last_slot = None
        for channel in BEQ_CHANNELS:
            slot_idx = find_empty_peq_slot(state, next_slot, channel)
            if slot_idx is None:
                return None, (
                    f"not enough free PEQ slots for BEQ {title!r} on "
                    f"{channel} ({len(normalized_filters)} filters)"
                )
            filter_ops.extend(
                [
                    {"op": "replace", "path": get_peq_path(slot_idx, channel, "Fc"), "value": filt["freq"]},
                    {"op": "replace", "path": get_peq_path(slot_idx, channel, "gaindB"), "value": filt["gain"]},
                    {"op": "replace", "path": get_peq_path(slot_idx, channel, "Q"), "value": filt["q"]},
                    {"op": "replace", "path": get_peq_path(slot_idx, channel, "FilterType"), "value": FILTER_TYPE_MAP[filt["type"]]},
                    {"op": "add", "path": get_peq_path(slot_idx, channel, "beq"), "value": True},
                ]
            )
            last_slot = slot_idx if last_slot is None else max(last_slot, slot_idx)
        if last_slot is None:
            return None, "no BEQ channel available"
        next_slot = last_slot + 1

    clear_ops = build_clear_beq_ops(state)
    if clear_ops is None:
        return None, "unable to safely clear existing BEQ filters"

    ops = clear_ops + filter_ops + [
        {"op": "add", "path": "/peq/beqActive", "value": title.strip()},
        {"op": "replace", "path": "/peq/peqsw", "value": True},
    ]
    return ops, None
