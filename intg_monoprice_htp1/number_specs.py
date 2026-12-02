"""
Shared specifications for HTP-1 Number controls.

Keep entity presentation and device-side validation backed by this single
source of truth.
"""

NUMBER_CONTROL_SPECS = {
    "seat_shaker_trim": {
        "label": "Seat Shaker Trim",
        "path": "/shaker/trim",
        "min": -24,
        "max": 6,
        "step": 1,
        "decimals": 0,
        "requires_shaker_output": True,
    },
    "seat_shaker_lfe_gain": {
        "label": "Seat Shaker LFE Gain",
        "path": "/shaker/lfegain",
        "min": 0,
        "max": 12,
        "step": 0.5,
        "decimals": 1,
        "requires_shaker_output": True,
    },
    "center_channel_trim": {
        "label": "Center Channel Trim",
        "path": "/channeltrim/channels/c",
        "min": -12,
        "max": 12,
        "step": 0.25,
        "decimals": 2,
        "requires_shaker_output": False,
    },
    "main_lfe_channel_trim": {
        "label": "Main LFE Channel Trim",
        "path": "/channeltrim/channels/lfe",
        "min": -12,
        "max": 12,
        "step": 0.25,
        "decimals": 2,
        "requires_shaker_output": False,
    },
}

# MSO exposes 16 XLR outputs and the Mix Out as mono1 through mono17.
VALID_SEAT_SHAKER_OUTPUTS = frozenset(f"mono{index}" for index in range(1, 18))
