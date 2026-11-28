"""Read fresh VIDAA broadcasts and guard power toggles."""

import asyncio
from threading import Lock

from .const import STATE_FAKE_SLEEP


class PowerStateError(Exception):
    """Power state or delivery could not be established."""


class PowerState:
    def __init__(self):
        self._command_lock = asyncio.Lock()
        self._broadcast_lock = Lock()
        self._latest = None

    def on_state_change(self, payload):
        """Called by vidaa-control on its MQTT thread."""
        with self._broadcast_lock:
            self._latest = payload

    async def _read(self, tv):
        if not tv.is_connected:
            return None
        with self._broadcast_lock:
            self._latest = None
        # 1.1.0 returns cached data on timeout. Only trust a new broadcast.
        await tv.async_get_state(timeout=3)
        with self._broadcast_lock:
            state = self._latest
        if not isinstance(state, dict) or not state.get("statetype"):
            return None
        if state["statetype"] == "authentication":
            raise PowerStateError("TV authentication required")
        if not tv.is_connected:
            return None
        return state

    async def read(self, tv):
        async with self._command_lock:
            return await self._read(tv)

    async def set_power(self, tv, *, turn_on, wake=None):
        async with self._command_lock:
            state = await self._read(tv)
            if state is None:
                if turn_on and wake is not None:
                    await wake()
                    return
                raise PowerStateError("TV state unknown; no power key sent")
            if (state["statetype"] != STATE_FAKE_SLEEP) == turn_on:
                return
            if not await tv.async_send_key("KEY_POWER"):
                raise PowerStateError("Could not send the TV power key")
