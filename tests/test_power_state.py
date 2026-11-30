"""Power state across reconnects and verified power toggles."""

import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from custom_components.vidaa_tv import coordinator as coordinator_module
from custom_components.vidaa_tv.coordinator import VidaaTVDataUpdateCoordinator

STANDBY = {"statetype": "fake_sleep_0"}
WAKING = {"statetype": "fake_sleep_1"}
YOUTUBE = {"statetype": "app", "name": "youtube"}
HDMI1 = {"statetype": "sourceswitch", "sourcename": "HDMI1", "displayname": "HDMI1"}


def message(payload, retain=False):
    return SimpleNamespace(payload=json.dumps(payload).encode(), retain=retain)


class FakeTV:
    """AsyncVidaaTV double whose library cache survives reconnects, like 1.1.0."""

    def __init__(self):
        self.is_connected = False
        self.is_muted = False
        self.mqtt = Mock()
        self.library = Mock(_state=None, _client=self.mqtt)
        self.library._on_message.side_effect = self._library_on_message
        self._client = self.library
        self.on_power = None
        self.keys = []

    def _library_on_message(self, client, userdata, msg):
        self.library._state = json.loads(msg.payload)

    async def async_disconnect(self):
        self.is_connected = False

    async def async_connect(self, timeout=5):
        self.is_connected = True
        return True

    async def async_get_state(self, timeout=3):
        return self.library._state

    async def async_get_volume(self, timeout=1):
        return 11

    async def async_send_key(self, key):
        self.keys.append(key)
        if self.on_power:
            self.on_power()
        return True


def make_coordinator(tv):
    coordinator = object.__new__(VidaaTVDataUpdateCoordinator)
    coordinator.tv = tv
    coordinator.entry = Mock(data={})
    coordinator.hass = Mock()
    coordinator._available = True
    coordinator._device_info_fetched = True
    coordinator._auth_failures = 0
    coordinator._live_state = None
    coordinator._live_count = 0
    coordinator.async_request_refresh = AsyncMock()
    return coordinator


class PowerStateTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tv = FakeTV()
        self.coordinator = make_coordinator(self.tv)
        await self.coordinator.async_connect_tv()
        self.tv.mqtt.message_callback_add.assert_called_once()
        self.broadcast = self.tv.mqtt.message_callback_add.call_args.args[1]

    def tv_says(self, payload, retain=False):
        self.broadcast(self.tv.mqtt, None, message(payload, retain))

    async def test_stale_standby_does_not_survive_reconnect(self):
        """28/11: standby at night, TV on in the morning without a new broadcast."""
        self.tv_says(STANDBY)
        self.assertFalse((await self.coordinator._async_update_data())["is_on"])

        self.tv.is_connected = False  # deep standby drops the network
        data = await self.coordinator._async_update_data()  # reconnects

        self.assertTrue(data["is_on"])
        self.assertIsNone(self.tv.library._state)

    async def test_retained_broadcast_counts_in_this_session(self):
        """29/11 21:14: the TV flagged a live HDMI1 broadcast as retained."""
        self.tv_says(HDMI1, retain=True)
        data = await self.coordinator._async_update_data()
        self.assertTrue(data["is_on"])
        self.assertEqual(data["source"], "HDMI1")

    async def test_disconnect_clears_live_state(self):
        self.tv_says(YOUTUBE)
        self.tv.mqtt.on_disconnect(self.tv.mqtt, None, 7)
        self.assertIsNone(self.coordinator._live_state)
        self.tv.library._on_disconnect.assert_called_once_with(self.tv.mqtt, None, 7)

    async def test_off_from_known_on_sends_one_key(self):
        self.tv_says(HDMI1)
        self.tv.on_power = lambda: self.tv_says(STANDBY)
        await self.coordinator.async_turn_off()
        self.assertEqual(self.tv.keys, ["KEY_POWER"])

    async def test_off_from_unknown_when_tv_is_on(self):
        self.tv.on_power = lambda: self.tv_says(STANDBY)
        await self.coordinator.async_turn_off()
        self.assertEqual(self.tv.keys, ["KEY_POWER"])
        self.assertEqual(self.coordinator._live_state, STANDBY)

    async def test_off_from_unknown_when_tv_was_in_standby_presses_again(self):
        answers = iter([YOUTUBE, STANDBY])
        self.tv.on_power = lambda: self.tv_says(next(answers))
        await self.coordinator.async_turn_off()
        self.assertEqual(self.tv.keys, ["KEY_POWER", "KEY_POWER"])
        self.assertEqual(self.coordinator._live_state, STANDBY)

    async def test_off_from_known_on_never_presses_twice(self):
        self.tv_says(YOUTUBE)
        self.tv.on_power = lambda: self.tv_says(HDMI1)
        await self.coordinator.async_turn_off()
        self.assertEqual(self.tv.keys, ["KEY_POWER"])

    async def test_off_when_already_in_standby_sends_nothing(self):
        self.tv_says(STANDBY)
        await self.coordinator.async_turn_off()
        self.assertEqual(self.tv.keys, [])

    async def test_off_when_unreachable_sends_nothing(self):
        self.tv.is_connected = False
        await self.coordinator.async_turn_off()
        self.assertEqual(self.tv.keys, [])

    async def test_unknown_state_without_answer_stops_after_one_key(self):
        with patch.object(coordinator_module, "POWER_CONFIRM_TIMEOUT", 0.3):
            await self.coordinator.async_turn_off()
        self.assertEqual(self.tv.keys, ["KEY_POWER"])

    async def test_on_from_standby(self):
        self.tv_says(STANDBY)
        self.tv.on_power = lambda: self.tv_says(YOUTUBE)
        await self.coordinator.async_turn_on()
        self.assertEqual(self.tv.keys, ["KEY_POWER"])

    async def test_transition_state_is_not_an_answer(self):
        """29/11 21:07: light standby, unknown state, TV answers fake_sleep_1 then HDMI1."""
        answers = iter([[WAKING, HDMI1], [STANDBY]])

        def press():
            for payload in next(answers):
                self.tv_says(payload)

        self.tv.on_power = press
        with patch.object(coordinator_module, "POWER_SETTLE_DELAY", 0):
            await self.coordinator.async_turn_off()
        self.assertEqual(self.tv.keys, ["KEY_POWER", "KEY_POWER"])
        self.assertEqual(self.coordinator._live_state, STANDBY)

    async def test_key_ignored_while_waking_is_retried(self):
        """29/11 21:21: the corrective key, sent while the TV was waking, was ignored."""
        answers = iter([[WAKING, HDMI1], [], [STANDBY]])

        def press():
            for payload in next(answers):
                self.tv_says(payload)

        self.tv.on_power = press
        with patch.object(coordinator_module, "POWER_SETTLE_DELAY", 0), \
                patch.object(coordinator_module, "POWER_CONFIRM_TIMEOUT", 0.3):
            await self.coordinator.async_turn_off()
        self.assertEqual(self.tv.keys, ["KEY_POWER"] * 3)
        self.assertEqual(self.coordinator._live_state, STANDBY)

    async def test_presses_are_capped(self):
        self.tv_says(HDMI1)
        with patch.object(coordinator_module, "POWER_SETTLE_DELAY", 0), \
                patch.object(coordinator_module, "POWER_CONFIRM_TIMEOUT", 0.2):
            await self.coordinator.async_turn_off()
        self.assertEqual(self.tv.keys, ["KEY_POWER"] * 3)

    async def test_only_transition_state_stops_after_one_key(self):
        self.tv.on_power = lambda: self.tv_says(WAKING)
        with patch.object(coordinator_module, "POWER_CONFIRM_TIMEOUT", 0.3):
            await self.coordinator.async_turn_off()
        self.assertEqual(self.tv.keys, ["KEY_POWER"])
