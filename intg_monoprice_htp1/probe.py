"""WebSocket connectivity probe for the Monoprice HTP-1."""

import asyncio

import websockets

PROBE_TIMEOUT = 5.0


async def probe_htp1(
    host: str, timeout: float = PROBE_TIMEOUT, *, port: int = 80
) -> str | None:
    """Open a WebSocket to the HTP-1, request its state and close again.

    :return: None on success, otherwise a short human readable error.
    """
    url = f"ws://{host}:{port}/ws/controller"

    async def _probe() -> None:
        async with websockets.connect(url, ping_interval=None, close_timeout=2) as ws:
            await ws.send("getmso")
            while True:
                message = await ws.recv()
                if isinstance(message, str) and message.startswith("mso "):
                    return

    try:
        await asyncio.wait_for(_probe(), timeout=timeout)
        return None
    except asyncio.TimeoutError:
        return f"No response from {host}:{port} within {int(timeout)} seconds"
    except Exception as err:  # pylint: disable=broad-exception-caught
        return f"Could not connect to {host}:{port}: {err}"
