"""SmartBNB Home Assistant bridge integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .bridge import SmartbnbBridge
from .const import DOMAIN, STORAGE_VERSION

_LOGGER = logging.getLogger(__name__)


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload SmartBNB bridge when config entry options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up SmartBNB bridge from config entry."""
    bridge = SmartbnbBridge(hass, entry.data, entry.options, entry_id=entry.entry_id)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = bridge
    await bridge.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload SmartBNB bridge."""
    bridge: SmartbnbBridge | None = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if bridge:
        await bridge.async_stop()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the stored stay schedule (it holds door codes) when the host removes the integration."""
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}", private=True).async_remove()
