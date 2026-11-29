"""Read fresh VIDAA broadcasts and guard power toggles."""

import asyncio
import logging
import time
from threading import Lock

from .const import STATE_FAKE_SLEEP


_LOGGER = logging.getLogger(__name__)


class PowerStateError(Exception):
    """Power state or delivery could not be established."""


class PowerState:
    def __init__(self):
        self._command_lock = asyncio.Lock()
        self._broadcast_lock = Lock()
        self._latest = None
        self._received_at = None

    def on_state_change(self, payload):
        """Called by vidaa-control on its MQTT thread."""
        if not isinstance(payload, dict) or not payload.get("statetype"):
            return
        with self._broadcast_lock:
            self._latest = payload.copy()
            self._received_at = time.monotonic()
        _LOGGER.debug("Received TV state broadcast: type=%s", payload["statetype"])

    def clear_session(self):
        """Discard observations when the transport disconnects."""
        with self._broadcast_lock:
            self._latest = None
            self._received_at = None

    async def _read(self, tv, *, require_new=False):
        if not tv.is_connected:
            self.clear_session()
            return None
        started = time.monotonic()
        # 1.1.0 can return stale cached data. Only the callback records evidence.
        await tv.async_get_state(timeout=3)
        if not tv.is_connected:
            self.clear_session()
            return None
        with self._broadcast_lock:
            state, received = self._latest, self._received_at
        if state is None:
            _LOGGER.debug("Power unknown: no state broadcast in this session")
            return None
        age = time.monotonic() - received
        _LOGGER.debug("TV state type=%s, age=%.2fs, received during request=%s",
                      state["statetype"], age, received >= started)
        if state["statetype"] == "authentication":
            raise PowerStateError("TV authentication required")
        if require_new and received < started:
            return None
        return state

    async def read(self, tv):
        async with self._command_lock:
            return await self._read(tv)

    async def set_power(self, tv, *, turn_on, wake=None):
        async with self._command_lock:
            state = await self._read(tv, require_new=True)
            if state is None:
                if turn_on and wake is not None:
                    await wake()
                    return
                raise PowerStateError("TV state unknown; no power key sent")
            if (state["statetype"] != STATE_FAKE_SLEEP) == turn_on:
                return
            if not await tv.async_send_key("KEY_POWER"):
                raise PowerStateError("Could not send the TV power key")
