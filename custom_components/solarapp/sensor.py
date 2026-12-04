"""Status sensors: is the link working, when did it last send, what did SolarApp accept, what is queued."""
from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .bridge import SolarAppBridge
from .const import DOMAIN, SIGNAL_UPDATE

STATUS_OPTIONS = ["starting", "ok", "no_entities", "no_values", "rejected", "error", "auth_error"]


def device_info(bridge: SolarAppBridge) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, bridge.entry.entry_id)},
        name=bridge.entry.title,
        manufacturer="SolarApp",
        entry_type=DeviceEntryType.SERVICE,
        configuration_url=bridge.client.base_url,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    bridge: SolarAppBridge = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([StatusSensor(bridge), LastPushSensor(bridge), AcceptedSensor(bridge), QueuedSensor(bridge)])


class _Base(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, bridge: SolarAppBridge, key: str) -> None:
        self.bridge = bridge
        self._attr_unique_id = f"{bridge.entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = device_info(bridge)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(
            self.hass, SIGNAL_UPDATE.format(self.bridge.entry.entry_id), self._updated))

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()


class StatusSensor(_Base):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STATUS_OPTIONS
    # Lists can be long (hundreds of entities): shown, but not written to the recorder.
    _unrecorded_attributes = frozenset({"entities", "unmapped_entities", "stale_entities", "reject_reasons"})

    def __init__(self, bridge: SolarAppBridge) -> None:
        super().__init__(bridge, "status")

    @property
    def native_value(self) -> str:
        return self.bridge.status

    @property
    def extra_state_attributes(self) -> dict:
        b = self.bridge
        return {
            "site": b.site,
            "gateway": b.gateway,
            "entity_count": len(b.entities),
            "entities": b.entities[:100],
            "unmapped_entities": b.last_unmapped[:100],
            "stale_entities": b.stale_entities[:100],
            "rejected": b.last_rejected,
            "reject_reasons": b.last_reject_reasons,
            "clock_skew_seconds": b.clock_skew_seconds,
            "queued_samples": len(b.backlog),
            "dropped_samples": b.backlog_dropped,
            "last_error": b.last_error,
            "last_command": b.last_command,
            "control_enabled": b.control_enabled,
        }


class LastPushSensor(_Base):
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, bridge: SolarAppBridge) -> None:
        super().__init__(bridge, "last_push")

    @property
    def native_value(self):
        return self.bridge.last_push


class AcceptedSensor(_Base):
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, bridge: SolarAppBridge) -> None:
        super().__init__(bridge, "accepted")

    @property
    def native_value(self) -> int:
        return self.bridge.last_accepted


class QueuedSensor(_Base):
    """Readings kept while SolarApp is unreachable, sent when it is back."""
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, bridge: SolarAppBridge) -> None:
        super().__init__(bridge, "queued")

    @property
    def native_value(self) -> int:
        return len(self.bridge.backlog)
