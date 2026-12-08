"""The SolarApp integration in a real Home Assistant, with SolarApp's HTTP API mocked."""
import json
from datetime import timedelta

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.solarapp.const import DOMAIN

URL = "https://solar.example"
TOKEN = "sag_test_token"
PING = {"ok": True, "site": "บ้านทดสอบ", "gateway": "HA", "entities": ["sensor.pv_power", "sensor.soc"]}


def _mock_ping(aioclient_mock, status=200, body=PING):
    aioclient_mock.get(f"{URL}/api/ingest/v1/ping", status=status, json=body)


async def test_setup_from_the_ui_checks_the_token(hass: HomeAssistant, aioclient_mock) -> None:
    _mock_ping(aioclient_mock)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": "solar.example/", "token": f"Bearer {TOKEN}"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "SolarApp · บ้านทดสอบ"
    assert result["data"] == {"url": URL, "token": TOKEN}
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(("status", "error"), [(401, "invalid_auth"), (500, "cannot_connect")])
async def test_a_refused_or_unreachable_server_is_reported(hass: HomeAssistant, aioclient_mock, status, error) -> None:
    _mock_ping(aioclient_mock, status=status, body={"error": "x"})
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"url": URL, "token": TOKEN})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def _setup(hass, aioclient_mock, options=None):
    _mock_ping(aioclient_mock)
    aioclient_mock.post(f"{URL}/api/ingest/v1/telemetry", status=202, json={"accepted": 2, "unmappedEntities": []})
    aioclient_mock.get(f"{URL}/api/ingest/v1/commands", json={"command": None})
    entry = MockConfigEntry(domain=DOMAIN, data={"url": URL, "token": TOKEN}, options=options or {}, title="SolarApp · บ้านทดสอบ")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _pushes(aioclient_mock):
    return [json.loads(c[2]) if isinstance(c[2], (str, bytes)) else c[2]
            for c in aioclient_mock.mock_calls if str(c[1]).endswith("/telemetry")]


async def test_mapped_entities_are_sent_and_missing_values_left_out(hass: HomeAssistant, aioclient_mock) -> None:
    hass.states.async_set("sensor.pv_power", "1520.5")
    hass.states.async_set("sensor.soc", "unavailable")
    await _setup(hass, aioclient_mock)

    pushes = _pushes(aioclient_mock)
    assert pushes, "a push is made right after setup"
    body = pushes[-1]
    assert body["values"] == {"sensor.pv_power": 1520.5}
    assert "+" in body["ts"] or body["ts"].endswith("Z") or "-" in body["ts"][19:]

    status = hass.states.get("sensor.solarapp_banthdsob_status") or next(
        s for s in hass.states.async_all("sensor") if s.entity_id.endswith("_status"))
    assert status.state == "ok"
    assert status.attributes["site"] == "บ้านทดสอบ"

    # And again on the interval.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert len(_pushes(aioclient_mock)) >= 2


async def test_a_command_is_carried_out_and_reported(hass: HomeAssistant, aioclient_mock) -> None:
    hass.states.async_set("sensor.pv_power", "100")
    hass.states.async_set("number.export_limit", "5000")

    async def set_value(call: ServiceCall) -> None:
        ids = call.data["entity_id"]
        for e in ([ids] if isinstance(ids, str) else ids):
            hass.states.async_set(e, str(call.data["value"]))

    hass.services.async_register("number", "set_value", set_value)
    await _setup(hass, aioclient_mock)

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{URL}/api/ingest/v1/commands", json={"command": {
        "id": 42, "type": "ExportLimit", "entity_id": "number.export_limit", "service": "number.set_value",
        "value": 0, "description": "Export limit = 0 W", "expires_at": "2099-01-01T00:00:00Z"}})
    aioclient_mock.post(f"{URL}/api/ingest/v1/commands/42/result", status=202, json={"accepted": True})
    aioclient_mock.post(f"{URL}/api/ingest/v1/telemetry", status=202, json={"accepted": 1})

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()

    assert hass.states.get("number.export_limit").state == "0"
    reports = [c for c in aioclient_mock.mock_calls if str(c[1]).endswith("/commands/42/result")]
    assert reports, "the result is reported to SolarApp"
    body = reports[0][2]
    assert body["success"] is True
    assert body["read_back"] == "0"


async def test_control_can_be_switched_off(hass: HomeAssistant, aioclient_mock) -> None:
    hass.states.async_set("sensor.pv_power", "100")
    await _setup(hass, aioclient_mock, options={"control": False})
    aioclient_mock.clear_requests()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()
    assert not [c for c in aioclient_mock.mock_calls if str(c[1]).endswith("/commands")]


async def test_unload(hass: HomeAssistant, aioclient_mock) -> None:
    entry = await _setup(hass, aioclient_mock)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.entry_id not in hass.data.get(DOMAIN, {})


async def test_a_command_for_a_missing_entity_is_reported_as_failed(hass: HomeAssistant, aioclient_mock) -> None:
    hass.states.async_set("sensor.pv_power", "100")
    await _setup(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{URL}/api/ingest/v1/commands", json={"command": {
        "id": 43, "type": "ExportLimit", "entity_id": "number.not_here", "service": "number.set_value",
        "value": 0, "description": "x", "expires_at": "2099-01-01T00:00:00Z"}})
    aioclient_mock.post(f"{URL}/api/ingest/v1/commands/43/result", status=202, json={"accepted": True})
    aioclient_mock.post(f"{URL}/api/ingest/v1/telemetry", status=202, json={"accepted": 1})

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()

    body = next(c[2] for c in aioclient_mock.mock_calls if str(c[1]).endswith("/commands/43/result"))
    assert body["success"] is False
    assert "number.not_here" in body["message"]


async def test_options_tick_the_suggested_entities_then_save(hass: HomeAssistant, aioclient_mock) -> None:
    hass.states.async_set("sensor.pv_power", "1520.5", {"device_class": "power", "unit_of_measurement": "W"})
    hass.states.async_set("sensor.soc", "80", {"device_class": "battery", "unit_of_measurement": "%"})
    hass.states.async_set("sensor.battery_charge_energy", "12.3", {"device_class": "energy", "unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.garden_lux", "5300", {"device_class": "illuminance", "unit_of_measurement": "lx"})
    hass.states.async_set("sensor.bedroom_temp", "26", {"device_class": "temperature", "unit_of_measurement": "°C"})
    entry = await _setup(hass, aioclient_mock, options={"extra_entities": ["sensor.bedroom_temp", "light.porch"]})

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "init"
    assert result["description_placeholders"]["mapped"] == "2"
    schema = {str(k): k for k in result["data_schema"].schema}
    assert schema["picked_entities"].default() == ["sensor.bedroom_temp"]   # saved ticks come back
    assert schema["other_entities"].default() == ["light.porch"]            # not a listed sensor

    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "quick_action": "suggested", "picked_entities": ["sensor.bedroom_temp"], "other_entities": ["light.porch"]})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "init"   # shown again to review
    schema = {str(k): k for k in result["data_schema"].schema}
    assert set(schema["picked_entities"].default()) == {
        "sensor.bedroom_temp", "sensor.battery_charge_energy", "sensor.garden_lux"}

    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "quick_action": "keep", "picked_entities": schema["picked_entities"].default(), "other_entities": ["light.porch"]})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "settings"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "interval": 60, "max_age_minutes": 30, "control": True, "command_poll": 30})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert set(entry.options["extra_entities"]) == {
        "sensor.bedroom_temp", "sensor.battery_charge_energy", "sensor.garden_lux", "light.porch"}
