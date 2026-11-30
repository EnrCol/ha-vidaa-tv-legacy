"""Data update coordinator for Vidaa TV."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from vidaa import APPS, AsyncVidaaTV
from vidaa.topics import TOPIC_STATE_RESPONSE
from vidaa.wol import wake_tv
from .const import DOMAIN, SCAN_INTERVAL, STATE_FAKE_SLEEP, CONF_MAC, CONF_HOST, CONF_DEVICE_ID

_LOGGER = logging.getLogger(__name__)

# Seconds to wait for the TV to announce its new state after KEY_POWER.
POWER_CONFIRM_TIMEOUT = 10
# A TV that has just woken ignores KEY_POWER for a few seconds.
POWER_SETTLE_DELAY = 5
POWER_MAX_PRESSES = 3
# Broadcasts that settle the power state. Others, such as fake_sleep_1 seen
# while the TV leaves standby, are transitions.
ACTIVE_STATES = {"app", "sourceswitch", "livetv", "remote_launcher", "remote_setting"}


def _power_of(state: dict[str, Any] | None) -> bool | None:
    statetype = state.get("statetype") if state else None
    if statetype == STATE_FAKE_SLEEP:
        return False
    if statetype in ACTIVE_STATES:
        return True
    return None


class VidaaTVDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator to manage data updates from Vidaa TV."""

    def __init__(
        self,
        hass: HomeAssistant,
        tv: AsyncVidaaTV,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        scan_interval = entry.options.get("scan_interval", SCAN_INTERVAL)

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=scan_interval),
            config_entry=entry,
        )
        self.tv = tv
        self.entry = entry
        self._available = True
        self._device_info_fetched = False
        self._auth_failures = 0
        # Last state the TV broadcast on the current connection. The library
        # cache would survive reconnects and can predate a deep standby.
        self._live_state: dict[str, Any] | None = None
        self._live_count = 0

    @property
    def available(self) -> bool:
        """Return if TV is available."""
        return self._available

    async def _async_update_device_info(self) -> None:
        """Fetch and update device info in the device registry."""
        if self._device_info_fetched:
            return

        try:
            device_info = await self.tv.async_get_device_info(timeout=5)
            _LOGGER.debug("Got device info for %s", self.entry.data.get(CONF_HOST))

            if not device_info:
                return

            # Use MAC from config entry as primary identifier
            mac = self.entry.data.get(CONF_MAC)
            device_id = self.entry.data.get(CONF_DEVICE_ID) or mac

            if not device_id:
                # Fallback: extract from device_info
                network_type = device_info.get("network_type", "")
                device_id = device_info.get(f"{network_type}0") or device_info.get("wlan0") or device_info.get("eth0")

            # Update device registry
            device_registry = dr.async_get(self.hass)
            device_entry = None

            if device_id:
                device_entry = device_registry.async_get_device(
                    identifiers={(DOMAIN, device_id)}
                )

            if not device_entry:
                device_entry = device_registry.async_get_device(
                    identifiers={(DOMAIN, self.entry.entry_id)}
                )

            if device_entry:
                updates = {}
                model = device_info.get("model_name")
                sw_version = device_info.get("tv_version")
                name = device_info.get("tv_name")

                if model and model != device_entry.model:
                    updates["model"] = model
                if sw_version and sw_version != device_entry.sw_version:
                    updates["sw_version"] = sw_version
                if name and name != device_entry.name:
                    updates["name"] = name

                if updates:
                    device_registry.async_update_device(device_entry.id, **updates)
                    device_registry.async_schedule_save()

                    new_data = dict(self.entry.data)
                    if model:
                        new_data["model"] = model
                    if sw_version:
                        new_data["sw_version"] = sw_version
                    if device_id:
                        new_data["device_id"] = device_id
                    self.hass.config_entries.async_update_entry(self.entry, data=new_data)

            self._device_info_fetched = True

        except Exception as err:
            _LOGGER.warning("Error fetching device info: %s", err)

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from TV."""
        start = time.monotonic()

        try:
            if not self.tv.is_connected:
                _LOGGER.debug("TV disconnected, attempting reconnect")
                if not await self.async_connect_tv():
                    self._available = False
                    raise UpdateFailed("Failed to connect to TV")

            self._available = True

            # Update device info on first successful connection
            await self._async_update_device_info()

            # Ask the TV to broadcast its state; the answer is recorded by
            # _on_state_broadcast. HDMI inputs on legacy firmware stay silent.
            await self.tv.async_get_state(timeout=3)
            state = self._live_state

            # Legacy TVs leave the network in standby, so a reachable TV
            # without a live broadcast in this session is treated as on.
            is_on = state is None or state.get("statetype") != STATE_FAKE_SLEEP

            # Get volume (only if TV is on)
            volume = None
            is_muted = False
            if is_on:
                try:
                    volume = await self.tv.async_get_volume(timeout=1)
                    is_muted = self.tv.is_muted
                except Exception as err:
                    _LOGGER.debug("get_volume failed: %s", err)

            # Extract current app or source
            statetype = state.get("statetype") if state else None
            app = None
            source = None
            if state:
                if statetype == "app":
                    app_key = state.get("name", "").lower()
                    if app_key in APPS:
                        app = APPS[app_key].get("name", app_key)
                    else:
                        app = state.get("name", "").capitalize()
                elif statetype == "sourceswitch":
                    source = state.get("displayname") or state.get("sourcename")

            data = {
                "is_on": is_on,
                "state": state,
                "statetype": statetype,
                "volume": volume,
                "is_muted": is_muted,
                "app": app,
                "source": source,
            }

            _LOGGER.debug("State: on=%s, type=%s, vol=%s, app=%s, src=%s (%.2fs)",
                         is_on, statetype, volume, app, source, time.monotonic() - start)
            return data

        except Exception as err:
            self._available = False
            error_str = str(err).lower()
            if "auth" in error_str or "unauthorized" in error_str or "forbidden" in error_str:
                self._auth_failures += 1
                if self._auth_failures >= 3:
                    raise ConfigEntryAuthFailed(
                        "Authentication failed. Please re-pair with the TV."
                    ) from err
            raise UpdateFailed(f"Error communicating with TV: {err}") from err

    async def async_connect_tv(self) -> bool:
        """Open a new MQTT session, discarding state from the previous one."""
        try:
            await self.tv.async_disconnect()
        except Exception:
            pass
        self._live_state = None
        client = self.tv._client
        if client is not None:
            # vidaa-control keeps the last broadcast across reconnects.
            client._state = None
        if not await self.tv.async_connect(timeout=5):
            return False
        mqtt = self.tv._client._client
        mqtt.message_callback_add(TOPIC_STATE_RESPONSE, self._on_state_broadcast)
        library_disconnect = self.tv._client._on_disconnect

        def on_disconnect(*args):
            # paho may reconnect by itself; the TV may have changed meanwhile.
            self._live_state = None
            library_disconnect(*args)

        mqtt.on_disconnect = on_disconnect
        return True

    def _on_state_broadcast(self, mqtt_client, userdata, message) -> None:
        """Record state broadcasts (runs in the MQTT thread)."""
        self.tv._client._on_message(mqtt_client, userdata, message)
        try:
            payload = json.loads(message.payload)
        except (ValueError, UnicodeError):
            return
        if isinstance(payload, dict) and payload.get("statetype"):
            _LOGGER.debug("TV broadcast %s (retain=%s)", payload["statetype"], message.retain)
            self._live_state = payload
            self._live_count += 1

    async def _async_wait_power(self, count: int) -> bool | None:
        """Wait for a broadcast that settles the power state."""
        deadline = time.monotonic() + POWER_CONFIRM_TIMEOUT
        while time.monotonic() < deadline:
            if self._live_count != count:
                power = _power_of(self._live_state)
                if power is not None:
                    return power
            await asyncio.sleep(0.2)
        return None

    async def _async_set_power(self, turn_on: bool) -> None:
        """Toggle KEY_POWER until the TV confirms the requested state."""
        if not self.tv.is_connected:
            mac = self.entry.data.get(CONF_MAC)
            if turn_on and mac:
                host = self.entry.data.get(CONF_HOST, "")
                subnet = host.rsplit(".", 1)[0] if "." in host else None
                _LOGGER.debug("Sending WoL to %s", mac)
                await self.hass.async_add_executor_job(wake_tv, mac, subnet)
            # Unreachable means deep standby: nothing to switch off.
            return

        known = _power_of(self._live_state)
        if known == turn_on:
            return

        # An unknown state may be either one. KEY_POWER is a toggle, so watch
        # the TV's answer: press again if it moved the wrong way from an
        # unknown state, or if it ignored a key while still in the opposite one.
        for press in range(POWER_MAX_PRESSES):
            if press:
                await asyncio.sleep(POWER_SETTLE_DELAY)
            count = self._live_count
            if not await self.tv.async_send_key("KEY_POWER"):
                raise HomeAssistantError("Could not send the TV power key")
            power = await self._async_wait_power(count)
            if power == turn_on:
                break
            if power is None:
                if known is None:
                    _LOGGER.warning("TV did not confirm the power change")
                    break
                _LOGGER.debug("TV ignored the power key; retrying")
                continue
            if known is not None:
                _LOGGER.warning("TV went %s after the power key", "on" if power else "off")
                break
            known = power
            _LOGGER.debug("TV went %s; pressing power again", "on" if power else "off")
        else:
            _LOGGER.warning("TV did not reach the requested power state")

        await self.async_request_refresh()

    async def async_turn_on(self) -> None:
        """Turn the TV on."""
        await self._async_set_power(True)

    async def async_turn_off(self) -> None:
        """Turn the TV off."""
        await self._async_set_power(False)

    async def async_volume_up(self) -> None:
        """Increase volume."""
        await self.tv.async_volume_up()
        await self.async_request_refresh()

    async def async_volume_down(self) -> None:
        """Decrease volume."""
        await self.tv.async_volume_down()
        await self.async_request_refresh()

    async def async_mute(self) -> None:
        """Toggle mute."""
        await self.tv.async_mute()
        await self.async_request_refresh()

    async def async_set_volume(self, volume: int) -> None:
        """Set volume level."""
        await self.tv.async_set_volume(volume)
        await self.async_request_refresh()

    async def async_select_source(self, source: str) -> None:
        """Select input source."""
        await self.tv.async_set_source(source)
        await self.async_request_refresh()

    async def async_send_key(self, key: str) -> None:
        """Send remote key."""
        await self.tv.async_send_key(key)

    async def async_launch_app(self, app_name: str) -> None:
        """Launch app."""
        await self.tv.async_launch_app(app_name)
        await self.async_request_refresh()

    async def async_get_apps(self) -> list[dict] | None:
        """Get available apps."""
        return await self.tv.async_get_apps()

    async def async_get_sources(self) -> list[dict] | None:
        """Get available sources."""
        return await self.tv.async_get_sources()
