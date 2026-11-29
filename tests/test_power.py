"""Regression tests for the legacy VIDAA broadcast and power path."""

import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from vidaa.client import VidaaTV

from custom_components.vidaa_tv.power import PowerState, PowerStateError


class PowerTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.power = PowerState()
        self.tv = Mock(is_connected=True)
        self.tv.async_get_state = AsyncMock(return_value={"statetype": "app"})
        self.tv.async_send_key = AsyncMock(return_value=True)

    def broadcast(self, kind):
        def reply(timeout):
            self.power.on_state_change({"statetype": kind})
            return {"statetype": kind}
        self.tv.async_get_state.side_effect = reply

    async def test_stale_cache_cannot_authorize_toggle(self):
        self.power.on_state_change({"statetype": "app"})
        with self.assertRaises(PowerStateError):
            await self.power.set_power(self.tv, turn_on=False)
        self.tv.async_send_key.assert_not_awaited()

    async def test_identical_new_broadcast_is_fresh(self):
        self.broadcast("app")
        for _ in range(2):
            self.assertEqual(await self.power.read(self.tv), {"statetype": "app"})

    async def test_already_asleep(self):
        self.broadcast("fake_sleep_0")
        await self.power.set_power(self.tv, turn_on=False)
        self.tv.async_send_key.assert_not_awaited()

    async def test_failed_publish_reported_once(self):
        self.broadcast("app")
        self.tv.async_send_key.return_value = False
        with self.assertRaises(PowerStateError):
            await self.power.set_power(self.tv, turn_on=False)
        self.tv.async_send_key.assert_awaited_once_with("KEY_POWER")

    async def test_confirmed_standby_can_wake(self):
        self.broadcast("fake_sleep_0")
        await self.power.set_power(self.tv, turn_on=True)
        self.tv.async_send_key.assert_awaited_once_with("KEY_POWER")

    async def test_offline_wake_uses_only_wol(self):
        self.tv.is_connected = False
        wake = AsyncMock()
        await self.power.set_power(self.tv, turn_on=True, wake=wake)
        wake.assert_awaited_once()
        self.tv.async_send_key.assert_not_awaited()

    async def test_authentication_prompt_cannot_authorize_toggle(self):
        self.broadcast("authentication")
        with self.assertRaisesRegex(PowerStateError, "authentication"):
            await self.power.set_power(self.tv, turn_on=False)
        self.tv.async_send_key.assert_not_awaited()

    async def test_observed_remote_sequence_between_polls(self):
        client = object.__new__(VidaaTV)
        client.on_state_change = self.power.on_state_change
        for state in (
            {"statetype": "app", "name": "YouTube"},
            {"statetype": "sourceswitch", "sourcename": "HDMI1"},
            {"statetype": "fake_sleep_0"},
            {"statetype": "sourceswitch", "sourcename": "HDMI1"},
            {"statetype": "app", "name": "YouTube"},
        ):
            message = SimpleNamespace(topic='/remoteapp/mobile/broadcast/ui_service/state',
                                      payload=json.dumps(state).encode())
            client._on_message(None, None, message)
            self.power.on_state_change({})
            for _ in range(3):
                self.assertEqual(await self.power.read(self.tv), state)

    async def test_disconnect_invalidates_old_session(self):
        self.broadcast("app")
        self.assertIsNotNone(await self.power.read(self.tv))
        self.tv.is_connected = False
        self.assertIsNone(await self.power.read(self.tv))
        self.tv.is_connected = True
        self.tv.async_get_state.side_effect = None
        self.assertIsNone(await self.power.read(self.tv))

    async def test_quiet_hdmi_replay_then_duplicate_command(self):
        hdmi = {"statetype": "sourceswitch", "displayname": "HDMI1"}
        self.power.on_state_change(hdmi)
        self.power._mqtt = Mock()
        self.power._mqtt.subscribe.side_effect = lambda topic: self.power.on_state_change(
            hdmi, retained=True
        )
        await self.power.set_power(self.tv, turn_on=False)
        with self.assertRaises(PowerStateError):
            await self.power.set_power(self.tv, turn_on=False)
        self.tv.async_send_key.assert_awaited_once_with("KEY_POWER")

    async def test_standby_supersedes_replayed_hdmi(self):
        hdmi = {"statetype": "sourceswitch", "displayname": "HDMI1"}
        self.power._standby_listener = Mock()
        self.power.on_state_change(hdmi)
        self.power.on_state_change({"statetype": "fake_sleep_0"})
        self.power.on_state_change({"statetype": "fake_sleep_0"})
        self.power.on_state_change(hdmi, retained=True)
        self.assertTrue(self.power.in_standby())
        self.power._standby_listener.assert_called_once()
        with self.assertRaises(PowerStateError):
            await self.power.set_power(self.tv, turn_on=False)
        self.tv.async_send_key.assert_not_awaited()

    async def test_reconnect_during_check_invalidates_reply(self):
        def reconnect(timeout):
            self.power.clear_session()
            self.power.on_state_change({"statetype": "app"})
        self.tv.async_get_state.side_effect = reconnect
        with self.assertRaises(PowerStateError):
            await self.power.set_power(self.tv, turn_on=False)
        self.tv.async_send_key.assert_not_awaited()

    async def test_unknown_type_cannot_authorize_off(self):
        self.broadcast("unexpected")
        with self.assertRaises(PowerStateError):
            await self.power.set_power(self.tv, turn_on=False)
        self.tv.async_send_key.assert_not_awaited()

    async def test_paired_transport_routes_replay_and_disconnect(self):
        from vidaa.topics import TOPIC_STATE_RESPONSE

        client = object.__new__(VidaaTV)
        client.on_state_change = None
        client._client = Mock()
        client._client.on_disconnect = client._on_disconnect
        notify = Mock()
        self.power.attach(Mock(_ensure_client=Mock(return_value=client)), notify)
        topic, receive = client._client.message_callback_add.call_args.args
        self.assertEqual(topic, TOPIC_STATE_RESPONSE)
        message = SimpleNamespace(topic=topic, retain=False,
                                  payload=b'{"statetype":"fake_sleep_0"}')
        receive(client._client, None, message)
        notify.assert_called_once()
        self.assertEqual(client._state, {"statetype": "fake_sleep_0"})
        self.assertTrue(self.power.in_standby())
        client._client.on_disconnect(client._client, None, 1)
        self.assertFalse(client._connected)
        self.assertFalse(self.power.in_standby())

    async def test_replayed_only_after_reconnect_cannot_authorize_key(self):
        state = {"statetype": "sourceswitch", "displayname": "HDMI1"}
        self.power.on_state_change(state)
        self.power.clear_session()
        self.power.on_state_change(state, retained=True)
        self.power._mqtt = Mock()
        self.power._mqtt.subscribe.side_effect = lambda topic: self.power.on_state_change(
            state, retained=True
        )
        with self.assertRaises(PowerStateError):
            await self.power.set_power(self.tv, turn_on=False)
        self.tv.async_send_key.assert_not_awaited()
