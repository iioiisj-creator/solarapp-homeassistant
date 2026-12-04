"""A "send now" button: push the current readings (and anything queued) immediately."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .bridge import SolarAppBridge
from .const import DOMAIN
from .sensor import device_info


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([SendNowButton(hass.data[DOMAIN][entry.entry_id])])


class SendNowButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "send_now"

    def __init__(self, bridge: SolarAppBridge) -> None:
        self.bridge = bridge
        self._attr_unique_id = f"{bridge.entry.entry_id}_send_now"
        self._attr_device_info = device_info(bridge)

    async def async_press(self) -> None:
        await self.bridge.async_push()
