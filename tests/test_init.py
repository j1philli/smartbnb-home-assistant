"""Config entry setup and unload (__init__.py)."""

from __future__ import annotations

import unittest
from unittest import mock

import ha_fakes
from ha_fakes import ConfigEntry, HomeAssistant

smartbnb = ha_fakes.load_integration()

from smartbnb.const import CONF_ALLOW_LOCKS, CONF_BRIDGE_TOKEN, CONF_CLOUD_URL, CONF_GUEST_ENTITIES, DOMAIN  # noqa: E402

DATA = {CONF_CLOUD_URL: "https://api.smartbnb.app", CONF_BRIDGE_TOKEN: "tok"}


class SetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_starts_a_bridge_and_unload_stops_it(self):
        hass = HomeAssistant()
        entry = ConfigEntry("entry-1", DATA)
        fake_bridge = mock.MagicMock()
        fake_bridge.async_start = mock.AsyncMock()
        fake_bridge.async_stop = mock.AsyncMock()

        with mock.patch.object(smartbnb, "SmartbnbBridge", return_value=fake_bridge) as factory:
            self.assertTrue(await smartbnb.async_setup_entry(hass, entry))
        factory.assert_called_once_with(hass, DATA, {}, entry_id="entry-1")
        fake_bridge.async_start.assert_awaited_once()
        self.assertIs(hass.data[DOMAIN]["entry-1"], fake_bridge)
        self.assertEqual(len(entry.update_listeners), 1)
        self.assertEqual(len(entry._on_unload), 1)

        self.assertTrue(await smartbnb.async_unload_entry(hass, entry))
        fake_bridge.async_stop.assert_awaited_once()
        self.assertNotIn("entry-1", hass.data[DOMAIN])

    async def test_unload_unknown_entry_is_harmless(self):
        hass = HomeAssistant()
        self.assertTrue(await smartbnb.async_unload_entry(hass, ConfigEntry("missing", DATA)))

    async def test_two_entries_get_independent_bridges(self):
        hass = HomeAssistant()
        bridges = []

        def make(hass_arg, data, options=None, **kwargs):
            bridge = mock.MagicMock(async_start=mock.AsyncMock(), async_stop=mock.AsyncMock())
            bridges.append(bridge)
            return bridge

        with mock.patch.object(smartbnb, "SmartbnbBridge", side_effect=make):
            await smartbnb.async_setup_entry(hass, ConfigEntry("a", DATA))
            await smartbnb.async_setup_entry(hass, ConfigEntry("b", DATA))
        await smartbnb.async_unload_entry(hass, ConfigEntry("a", DATA))
        bridges[0].async_stop.assert_awaited_once()
        bridges[1].async_stop.assert_not_awaited()
        self.assertIs(hass.data[DOMAIN]["b"], bridges[1])

    async def test_setup_forwards_entry_options_to_bridge(self):
        hass = HomeAssistant()
        entry = ConfigEntry("entry-locks", DATA, options={CONF_ALLOW_LOCKS: True})
        with mock.patch.object(smartbnb.SmartbnbBridge, "async_start", new=mock.AsyncMock()):
            self.assertTrue(await smartbnb.async_setup_entry(hass, entry))
        bridge = hass.data[DOMAIN]["entry-locks"]
        self.assertTrue(bridge.allow_locks)

    async def test_update_listener_reloads_entry_and_cleans_up_on_unload(self):
        hass = HomeAssistant()
        entry = ConfigEntry("entry-1", DATA, options={CONF_ALLOW_LOCKS: False})
        with mock.patch.object(smartbnb.SmartbnbBridge, "async_start", new=mock.AsyncMock()):
            await smartbnb.async_setup_entry(hass, entry)

        self.assertEqual(len(entry.update_listeners), 1)
        await entry.update_listeners[0](hass, entry)
        hass.config_entries.async_reload.assert_awaited_once_with("entry-1")

        # Home Assistant invokes async_on_unload callbacks when unloading an entry.
        for callback in list(entry._on_unload):
            callback()
        self.assertEqual(entry.update_listeners, [])

    async def test_reload_picks_up_updated_allow_locks_option(self):
        hass = HomeAssistant()
        entry = ConfigEntry("entry-1", DATA, options={CONF_ALLOW_LOCKS: False})
        with (
            mock.patch.object(smartbnb.SmartbnbBridge, "async_start", new=mock.AsyncMock()),
            mock.patch.object(smartbnb.SmartbnbBridge, "async_stop", new=mock.AsyncMock()),
        ):
            await smartbnb.async_setup_entry(hass, entry)
            self.assertFalse(hass.data[DOMAIN]["entry-1"].allow_locks)

            await smartbnb.async_unload_entry(hass, entry)
            for callback in list(entry._on_unload):
                callback()
            entry._on_unload.clear()
            entry.options = {CONF_ALLOW_LOCKS: True}

            await smartbnb.async_setup_entry(hass, entry)
            self.assertTrue(hass.data[DOMAIN]["entry-1"].allow_locks)


    async def test_reload_picks_up_changed_device_picks_without_re_pairing(self):
        hass = HomeAssistant()
        entry = ConfigEntry("entry-1", DATA, options={CONF_GUEST_ENTITIES: ["light.porch"]})
        with (
            mock.patch.object(smartbnb.SmartbnbBridge, "async_start", new=mock.AsyncMock()),
            mock.patch.object(smartbnb.SmartbnbBridge, "async_stop", new=mock.AsyncMock()),
        ):
            await smartbnb.async_setup_entry(hass, entry)
            self.assertEqual(hass.data[DOMAIN]["entry-1"].guest_entities, ["light.porch"])

            await smartbnb.async_unload_entry(hass, entry)
            entry.options = {CONF_GUEST_ENTITIES: ["light.porch", "fan.bedroom"]}
            await smartbnb.async_setup_entry(hass, entry)
            bridge = hass.data[DOMAIN]["entry-1"]
            self.assertEqual(bridge.guest_entities, ["light.porch", "fan.bedroom"])
            self.assertEqual(bridge.bridge_token, "tok")  # same pairing

    async def test_removing_the_entry_deletes_the_stored_schedule(self):
        hass = HomeAssistant()
        hass.storage["smartbnb.entry-1"] = {"stays": [{"checkin": "a", "checkout": "b", "code": "1234"}]}
        hass.storage["smartbnb.entry-2"] = {"stays": []}
        await smartbnb.async_remove_entry(hass, ConfigEntry("entry-1", DATA))
        self.assertEqual(list(hass.storage), ["smartbnb.entry-2"])

if __name__ == "__main__":
    unittest.main()
