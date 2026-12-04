"""UI setup: SolarApp address + gateway token, checked against SolarApp before saving.

Also: re-authentication when SolarApp refuses the token, "Reconfigure" to
change the address or token without deleting the entry, and options.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import SolarAppAuthError, SolarAppClient, SolarAppError
from .const import (
    CONF_COMMAND_POLL,
    CONF_CONTROL,
    CONF_CONTROL_ENTITIES,
    CONF_EXTRA_ENTITIES,
    CONF_INTERVAL,
    CONF_MAX_AGE,
    CONF_TOKEN,
    CONF_URL,
    DEFAULT_COMMAND_POLL,
    DEFAULT_INTERVAL,
    DEFAULT_MAX_AGE,
    DOMAIN,
    MAX_COMMAND_POLL,
    MAX_INTERVAL,
    MIN_COMMAND_POLL,
    MIN_INTERVAL,
)
from .logic import ALLOWED_CONTROL_DOMAINS


def _normalise_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "https://" + url
    return url


def _normalise_token(token: str) -> str:
    token = (token or "").strip()
    return token[7:].strip() if token.lower().startswith("bearer ") else token


def _token_field() -> selector.TextSelector:
    return selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))


class SolarAppConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _check(self, url: str, token: str) -> tuple[dict[str, Any] | None, dict[str, str]]:
        client = SolarAppClient(async_get_clientsession(self.hass), url, token)
        try:
            return await client.ping(), {}
        except SolarAppAuthError:
            return None, {"base": "invalid_auth"}
        except SolarAppError:
            return None, {"base": "cannot_connect"}

    async def _check_typed(self, typed: str, token: str) -> tuple[str, dict[str, Any] | None, dict[str, str]]:
        """An address typed without http(s):// is tried as https first, then http (a server on the LAN)."""
        url = _normalise_url(typed)
        info, errors = await self._check(url, token)
        if info is None and errors.get("base") == "cannot_connect" and "://" not in (typed or ""):
            http = "http://" + url.split("://", 1)[1]
            info2, errors2 = await self._check(http, token)
            if info2 is not None or errors2.get("base") != "cannot_connect":
                return http, info2, errors2
        return url, info, errors

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            token = _normalise_token(user_input[CONF_TOKEN])
            url, info, errors = await self._check_typed(user_input[CONF_URL], token)
            if info is not None:
                # One entry per gateway token (kept when the token is later replaced).
                await self.async_set_unique_id(hashlib.sha256(token.encode()).hexdigest()[:16])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=f"SolarApp · {info.get('site') or 'ไซต์'}",
                                               data={CONF_URL: url, CONF_TOKEN: token})
        schema = vol.Schema({
            vol.Required(CONF_URL, default=(user_input or {}).get(CONF_URL, "https://")): str,
            vol.Required(CONF_TOKEN): _token_field(),
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    def _entry(self) -> ConfigEntry | None:
        entry_id = self.context.get("entry_id")
        return self.hass.config_entries.async_get_entry(entry_id) if entry_id else None

    async def _save(self, entry: ConfigEntry, url: str, token: str, title: str | None, reason: str) -> ConfigFlowResult:
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_URL: url, CONF_TOKEN: token}, title=title or entry.title)
        await self.hass.config_entries.async_reload(entry.entry_id)
        return self.async_abort(reason=reason)

    # ── token refused by SolarApp ──────────────────────────────────────
    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._entry()
        errors: dict[str, str] = {}
        if entry is not None and user_input is not None:
            token = _normalise_token(user_input[CONF_TOKEN])
            info, errors = await self._check(entry.data[CONF_URL], token)
            if info is not None:
                return await self._save(entry, entry.data[CONF_URL], token, None, "reauth_successful")
        return self.async_show_form(step_id="reauth_confirm", errors=errors,
                                    data_schema=vol.Schema({vol.Required(CONF_TOKEN): _token_field()}))

    # ── change address / token without deleting ────────────────────────
    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._entry()
        errors: dict[str, str] = {}
        if entry is None:
            return self.async_abort(reason="unknown_entry")
        if user_input is not None:
            token = _normalise_token(user_input.get(CONF_TOKEN) or "") or entry.data[CONF_TOKEN]
            url, info, errors = await self._check_typed(user_input[CONF_URL], token)
            if info is not None:
                return await self._save(entry, url, token, f"SolarApp · {info.get('site') or 'ไซต์'}",
                                        "reconfigure_successful")
        schema = vol.Schema({
            vol.Required(CONF_URL, default=entry.data[CONF_URL]): str,
            vol.Optional(CONF_TOKEN): _token_field(),   # blank = keep the current token
        })
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return SolarAppOptionsFlow(config_entry)


class SolarAppOptionsFlow(OptionsFlow):
    """How often to send / ask for commands, what to send besides the SolarApp mapping, and what SolarApp may control."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        o = self._entry.options
        schema = vol.Schema({
            vol.Required(CONF_INTERVAL, default=o.get(CONF_INTERVAL, DEFAULT_INTERVAL)): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_INTERVAL, max=MAX_INTERVAL)),
            vol.Required(CONF_MAX_AGE, default=o.get(CONF_MAX_AGE, DEFAULT_MAX_AGE)): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=1440)),
            vol.Optional(CONF_EXTRA_ENTITIES, default=o.get(CONF_EXTRA_ENTITIES, [])): selector.EntitySelector(
                selector.EntitySelectorConfig(multiple=True)),
            vol.Required(CONF_CONTROL, default=o.get(CONF_CONTROL, True)): bool,
            vol.Required(CONF_COMMAND_POLL, default=o.get(CONF_COMMAND_POLL, DEFAULT_COMMAND_POLL)): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_COMMAND_POLL, max=MAX_COMMAND_POLL)),
            vol.Optional(CONF_CONTROL_ENTITIES, default=o.get(CONF_CONTROL_ENTITIES, [])): selector.EntitySelector(
                selector.EntitySelectorConfig(multiple=True, domain=sorted(ALLOWED_CONTROL_DOMAINS))),
        })
        return self.async_show_form(step_id="init", data_schema=schema)
