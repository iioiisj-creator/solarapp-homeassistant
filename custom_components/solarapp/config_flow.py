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
from homeassistant.helpers import entity_registry as er, selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import SolarAppAuthError, SolarAppClient, SolarAppError
from .const import (
    CONF_COMMAND_POLL,
    CONF_CONTROL,
    CONF_CONTROL_ENTITIES,
    CONF_EXTRA_ENTITIES,
    CONF_EXTRA_OTHER,
    CONF_INTERVAL,
    CONF_MAX_AGE,
    CONF_PICKED,
    CONF_QUICK,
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
from .logic import (
    ALLOWED_CONTROL_DOMAINS,
    QUICK_ACTIONS,
    QUICK_KEEP,
    Candidate,
    EntityInfo,
    entity_candidates,
    quick_pick,
)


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
    """
    Two pages. 1: which extra entities to send, as tick boxes, with a quick
    action that ticks the suggested ones (or all / none) and shows the page
    again. 2: how often to send / ask for commands and what SolarApp may control.
    """

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._entry = config_entry
        self._picked: list[str] | None = None     # ticks carried across a quick action
        self._other: list[str] | None = None
        self._extras: list[str] = []

    def _mapped(self) -> list[str]:
        bridge = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
        return list(getattr(bridge, "server_entities", None) or [])

    def _candidates(self) -> list[Candidate]:
        registry = er.async_get(self.hass)
        infos: list[EntityInfo] = []
        for state in self.hass.states.async_all("sensor"):
            reg = registry.async_get(state.entity_id)
            infos.append(EntityInfo(
                entity_id=state.entity_id,
                name=str(state.attributes.get("friendly_name") or state.entity_id),
                state=state.state,
                device_class=state.attributes.get("device_class"),
                unit=state.attributes.get("unit_of_measurement"),
                device_id=reg.device_id if reg else None,
                platform=reg.platform if reg else None,
            ))
        return entity_candidates(infos, self._mapped(), DOMAIN)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        candidates = self._candidates()
        listed = {c.entity_id for c in candidates}
        if user_input is not None:
            picked = [e for e in user_input.get(CONF_PICKED, []) if e in listed]
            other = list(user_input.get(CONF_EXTRA_OTHER, []))
            action = user_input.get(CONF_QUICK, QUICK_KEEP)
            if action != QUICK_KEEP:
                # Tick as asked and show the page again so the ticks can be reviewed.
                self._picked, self._other = quick_pick(action, picked, candidates), other
            else:
                self._extras = list(dict.fromkeys(picked + other))
                return await self.async_step_settings()

        saved = list(self._entry.options.get(CONF_EXTRA_ENTITIES, []))
        picked = self._picked if self._picked is not None else [e for e in saved if e in listed]
        other = self._other if self._other is not None else [e for e in saved if e not in listed]
        schema = vol.Schema({
            vol.Optional(CONF_QUICK, default=QUICK_KEEP): selector.SelectSelector(selector.SelectSelectorConfig(
                options=list(QUICK_ACTIONS), mode=selector.SelectSelectorMode.LIST, translation_key=CONF_QUICK)),
            vol.Optional(CONF_PICKED, default=picked): selector.SelectSelector(selector.SelectSelectorConfig(
                options=[selector.SelectOptionDict(value=c.entity_id, label=c.label) for c in candidates],
                multiple=True, mode=selector.SelectSelectorMode.LIST)),
            vol.Optional(CONF_EXTRA_OTHER, default=other): selector.EntitySelector(
                selector.EntitySelectorConfig(multiple=True)),
        })
        return self.async_show_form(step_id="init", data_schema=schema, description_placeholders={
            "mapped": str(len(self._mapped())),
            "listed": str(len(candidates)),
            "suggested": str(sum(1 for c in candidates if c.suggested)),
            "ticked": str(len(picked)),
        })

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data={**user_input, CONF_EXTRA_ENTITIES: self._extras})
        o = self._entry.options
        schema = vol.Schema({
            vol.Required(CONF_INTERVAL, default=o.get(CONF_INTERVAL, DEFAULT_INTERVAL)): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_INTERVAL, max=MAX_INTERVAL)),
            vol.Required(CONF_MAX_AGE, default=o.get(CONF_MAX_AGE, DEFAULT_MAX_AGE)): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=1440)),
            vol.Required(CONF_CONTROL, default=o.get(CONF_CONTROL, True)): bool,
            vol.Required(CONF_COMMAND_POLL, default=o.get(CONF_COMMAND_POLL, DEFAULT_COMMAND_POLL)): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_COMMAND_POLL, max=MAX_COMMAND_POLL)),
            vol.Optional(CONF_CONTROL_ENTITIES, default=o.get(CONF_CONTROL_ENTITIES, [])): selector.EntitySelector(
                selector.EntitySelectorConfig(multiple=True, domain=sorted(ALLOWED_CONTROL_DOMAINS))),
        })
        return self.async_show_form(step_id="settings", data_schema=schema)
