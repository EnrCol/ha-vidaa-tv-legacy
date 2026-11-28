"""Coordinator recovery across consecutive missed broadcasts."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.vidaa_tv.coordinator import VidaaTVDataUpdateCoordinator
from custom_components.vidaa_tv.media_player import VidaaTVMediaPlayer


class CoordinatorTests(IsolatedAsyncioTestCase):
    async def test_miss_disconnect_and_recover(self):
        coordinator = object.__new__(VidaaTVDataUpdateCoordinator)
        coordinator.tv = Mock(is_connected=True)
        coordinator.tv.async_disconnect = AsyncMock()
        coordinator.tv.async_connect = AsyncMock(return_value=True)
        coordinator._async_update_device_info = AsyncMock()
        coordinator._available = True
        coordinator._missed_states = 0
        coordinator._auth_failures = 0
        coordinator.data = {"is_on": True, "app": "YouTube"}
        coordinator.power = Mock()
        coordinator.power.read = AsyncMock(side_effect=[
            None, None, {"statetype": "fake_sleep_0"}
        ])
        player = object.__new__(VidaaTVMediaPlayer)
        player.coordinator = coordinator

        self.assertIs(await coordinator._async_update_data(), coordinator.data)
        self.assertEqual(player.state, "on")
        with self.assertRaises(UpdateFailed):
            await coordinator._async_update_data()
        self.assertIsNone(player.state)
        coordinator.data = await coordinator._async_update_data()
        coordinator.tv.async_connect.assert_awaited_once()
        self.assertEqual(player.state, "off")
