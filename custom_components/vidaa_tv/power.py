"""Read fresh VIDAA broadcasts and guard power toggles."""

import asyncio
import json
import logging
import time
from threading import Lock

from vidaa.topics import TOPIC_STATE_RESPONSE

from .const import STATE_FAKE_SLEEP


_LOGGER = logging.getLogger(__name__)


class PowerStateError(Exception):
    """Power state or delivery could not be established."""


class PowerState:
    def __init__(self):
        self._command_lock = asyncio.Lock()
        self._broadcast_lock = Lock()
        self._mqtt = None
        self._standby_listener = None
        self._live_observed = False
        self._session = 0
        self._pending_off = False
        self._latest = None
        self._received_at = None

    def attach(self, tv, standby_listener):
        """Attach to the existing vidaa-control 1.1.0 client before it connects."""
        client = tv._ensure_client()
        mqtt = client._client
        original_disconnect = mqtt.on_disconnect

        def receive(mqtt_client, userdata, message):
            # Preserve the library's cache and authentication handling.
            client._on_message(mqtt_client, userdata, message)
            try:
                payload = json.loads(message.payload)
            except (ValueError, UnicodeError):
                return
            self.on_state_change(payload, retained=message.retain)

        def disconnect(*args, **kwargs):
            self.clear_session()
            return original_disconnect(*args, **kwargs)

        mqtt.message_callback_add(TOPIC_STATE_RESPONSE, receive)
        mqtt.on_disconnect = disconnect
        self._mqtt = mqtt
        self._standby_listener = standby_listener

    def on_state_change(self, payload, *, retained=False):
        if not isinstance(payload, dict) or not payload.get("statetype"):
            return
        with self._broadcast_lock:
            previous = self._latest
            # A replay cannot supersede a different live observation.
            if retained and previous is not None and previous != payload:
                return
            self._latest = payload.copy()
            if not retained:
                self._live_observed = True
            self._received_at = time.monotonic() if self._live_observed else None
            standby = payload["statetype"] == STATE_FAKE_SLEEP
            if standby:
                self._pending_off = False
        if standby and previous != payload and self._standby_listener:
            self._standby_listener()

    def in_standby(self):
        with self._broadcast_lock:
            return self._latest is not None and self._latest["statetype"] == STATE_FAKE_SLEEP

    def clear_session(self):
        """Discard observations when the transport disconnects."""
        with self._broadcast_lock:
            self._session += 1
            self._live_observed = False
            self._latest = None
            self._received_at = None
            self._pending_off = False

    async def _read(self, tv, *, require_new=False):
        if not tv.is_connected:
            self.clear_session()
            return None
        started = time.monotonic()
        with self._broadcast_lock:
            session = self._session
            observed = self._latest
        if require_new and observed is not None and self._mqtt is not None:
            # Request the broker's retained state over the paired connection.
            self._mqtt.subscribe(TOPIC_STATE_RESPONSE)
        # 1.1.0 can return stale cached data. Only the callback records evidence.
        await tv.async_get_state(timeout=3)
        if not tv.is_connected:
            self.clear_session()
            return None
        with self._broadcast_lock:
            if session != self._session:
                return None
            state, received = self._latest, self._received_at
        if state is None:
            _LOGGER.debug("Power unknown: no state broadcast in this session")
            return None
        if state["statetype"] == "authentication":
            raise PowerStateError("TV authentication required")
        if received is None:
            return None if require_new else state
        age = time.monotonic() - received
        _LOGGER.debug("TV state type=%s, age=%.2fs, received during request=%s",
                      state["statetype"], age, received >= started)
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
            if not turn_on:
                if state["statetype"] not in {"app", "sourceswitch", "livetv", "remote_launcher", "remote_setting"}:
                    raise PowerStateError("Unrecognized active TV state; no power key sent")
                with self._broadcast_lock:
                    if self._latest != state or self._pending_off:
                        raise PowerStateError("TV state changed or standby pending; no power key sent")
                    self._pending_off = True
            if not await tv.async_send_key("KEY_POWER"):
                raise PowerStateError("Could not send the TV power key")
