"""Regression tests for the legacy VIDAA broadcast and power path."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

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
