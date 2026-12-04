"""Downloadable diagnostics (Settings → Devices & services → SolarApp → ⋮ → Download diagnostics). The token is redacted."""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_TOKEN, DOMAIN


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    bridge = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    state: dict[str, Any] = {}
    if bridge is not None:
        state = {
            "status": bridge.status,
            "last_error": bridge.last_error,
            "site": bridge.site,
            "gateway": bridge.gateway,
            "entities": bridge.entities,
            "stale_entities": bridge.stale_entities,
            "unmapped_entities": bridge.last_unmapped,
            "last_push": bridge.last_push.isoformat() if bridge.last_push else None,
            "last_accepted": bridge.last_accepted,
            "last_rejected": bridge.last_rejected,
            "last_reject_reasons": bridge.last_reject_reasons,
            "clock_skew_seconds": bridge.clock_skew_seconds,
            "backlog_samples": len(bridge.backlog),
            "backlog_dropped": bridge.backlog_dropped,
            "last_command": bridge.last_command,
        }
    return {
        "entry": {"data": async_redact_data(dict(entry.data), {CONF_TOKEN}), "options": dict(entry.options)},
        "bridge": state,
    }
