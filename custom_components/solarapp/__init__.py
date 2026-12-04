"""SolarApp: send Home Assistant readings to SolarApp and carry out its commands.

Set up from the UI (Settings → Devices & services → Add integration →
SolarApp) with the SolarApp address and a gateway token created on the
site's "เชื่อมต่อ Home Assistant / Local API" page. Which entities are sent
is decided by the mapping on that page; nothing else is needed here.
"""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import SolarAppAuthError, SolarAppClient, SolarAppError
from .bridge import SolarAppBridge
from .const import CONF_TOKEN, CONF_URL, DOMAIN

PLATFORMS = [Platform.SENSOR, Platform.BUTTON]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    client = SolarAppClient(async_get_clientsession(hass), entry.data[CONF_URL], entry.data[CONF_TOKEN])
    # SolarApp unreachable at start: Home Assistant retries the setup with
    # back-off; a refused token opens the re-authentication flow.
    try:
        ping = await client.ping(timeout=10)
    except SolarAppAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except SolarAppError as err:
        raise ConfigEntryNotReady(str(err)) from err

    bridge = SolarAppBridge(hass, entry, client, ping)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = bridge
    await bridge.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    bridge: SolarAppBridge = hass.data[DOMAIN][entry.entry_id]
    bridge.async_stop()
    await bridge.async_flush_store()
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        hass.data[DOMAIN].pop(entry.entry_id)
    return ok


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
