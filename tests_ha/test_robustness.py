"""Version 1.1 behaviour in a real Home Assistant: outages, refused tokens, stuck services, safety, stale data."""
import asyncio
from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState, SOURCE_REAUTH
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.solarapp.const import DOMAIN

URL = "https://solar.example"
TOKEN = "sag_test_token"
PING = {"ok": True, "site": "บ้านทดสอบ", "gateway": "HA", "entities": ["sensor.pv_power"]}
T = f"{URL}/api/ingest/v1/telemetry"
C = f"{URL}/api/ingest/v1/commands"


def _entry(hass, options=None):
    e = MockConfigEntry(domain=DOMAIN, data={"url": URL, "token": TOKEN}, options=options or {}, title="SolarApp · บ้านทดสอบ")
    e.add_to_hass(hass)
    return e


async def _setup(hass, aioclient_mock, options=None, push_status=202, push_json=None):
    aioclient_mock.get(f"{URL}/api/ingest/v1/ping", json=PING)
    aioclient_mock.post(T, status=push_status, json=push_json if push_json is not None else {"accepted": 1})
    aioclient_mock.get(C, json={"command": None})
    entry = _entry(hass, options)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _status(hass):
    return next(s for s in hass.states.async_all("sensor") if s.entity_id.endswith("_status"))


def _queued(hass):
    return next(s for s in hass.states.async_all("sensor") if s.entity_id.endswith("_queued_readings"))


async def test_solarapp_down_at_start_is_retried_not_silently_empty(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(f"{URL}/api/ingest/v1/ping", status=503)
    entry = _entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_a_refused_token_asks_for_a_new_one(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get(f"{URL}/api/ingest/v1/ping", status=401)
    entry = _entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == SOURCE_REAUTH for f in flows)

    # The user enters a new token: it is checked and saved, the unique id stays.
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{URL}/api/ingest/v1/ping", json=PING)
    aioclient_mock.post(T, status=202, json={"accepted": 1})
    aioclient_mock.get(C, json={"command": None})
    flow = next(f for f in flows if f["context"]["source"] == SOURCE_REAUTH)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"token": "sag_new"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.data["token"] == "sag_new"


async def test_readings_during_an_outage_are_queued_and_sent_later(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    hass.states.async_set("sensor.pv_power", "1000", {"unit_of_measurement": "W", "device_class": "power"})
    await _setup(hass, aioclient_mock, push_status=503, push_json={"error": "down"})
    for i in range(3):
        freezer.tick(timedelta(seconds=61))
        hass.states.async_set("sensor.pv_power", str(1001 + i), {"unit_of_measurement": "W", "device_class": "power"})
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert int(_queued(hass).state) == 4          # the first push + 3 more
    assert _status(hass).state == "error"

    aioclient_mock.clear_requests()
    aioclient_mock.post(T, status=202, json={"accepted": 4})
    aioclient_mock.get(C, json={"command": None})
    freezer.tick(timedelta(seconds=61))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    bodies = [c[2] for c in aioclient_mock.mock_calls if str(c[1]) == T]
    backlog = next(b for b in bodies if "samples" in b)
    assert [s["value"] for s in backlog["samples"]] == [1000.0, 1001.0, 1002.0, 1003.0]
    assert len({s["ts"] for s in backlog["samples"]}) == 4, "each queued reading keeps its own time"
    assert backlog["samples"][0]["unit"] == "W"
    assert int(_queued(hass).state) == 0
    assert _status(hass).state == "ok"


async def test_units_and_device_classes_go_with_the_values(hass: HomeAssistant, aioclient_mock) -> None:
    hass.states.async_set("sensor.pv_power", "3.2", {"unit_of_measurement": "kW", "device_class": "power"})
    await _setup(hass, aioclient_mock)
    body = [c[2] for c in aioclient_mock.mock_calls if str(c[1]) == T][-1]
    assert body["units"] == {"sensor.pv_power": "kW"}
    assert body["device_classes"] == {"sensor.pv_power": "power"}


async def test_a_state_that_stopped_updating_is_not_sent_as_fresh(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    hass.states.async_set("sensor.pv_power", "500")
    await _setup(hass, aioclient_mock, options={"max_age_minutes": 2})
    aioclient_mock.clear_requests()
    aioclient_mock.post(T, status=202, json={"accepted": 1})
    aioclient_mock.get(C, json={"command": None})
    freezer.tick(timedelta(minutes=3))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert not [c for c in aioclient_mock.mock_calls if str(c[1]) == T]
    assert _status(hass).state == "no_values"
    assert "sensor.pv_power" in _status(hass).attributes["stale_entities"]


async def test_values_the_server_rejects_are_shown_not_reported_as_sending(hass: HomeAssistant, aioclient_mock) -> None:
    hass.states.async_set("sensor.pv_power", "500")
    await _setup(hass, aioclient_mock, push_json={"accepted": 0, "rejected": 1,
                                                  "rejectReasons": {"ts_out_of_window": 1}})
    st = _status(hass)
    assert st.state == "rejected"
    assert st.attributes["reject_reasons"] == {"ts_out_of_window": 1}


async def _command(hass, aioclient_mock, cmd, after=31):
    aioclient_mock.clear_requests()
    aioclient_mock.get(C, json={"command": cmd})
    aioclient_mock.post(f"{C}/{cmd['id']}/result", status=202, json={"accepted": True})
    aioclient_mock.post(T, status=202, json={"accepted": 1})
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=after))
    await hass.async_block_till_done(wait_background_tasks=True)
    return next(c[2] for c in aioclient_mock.mock_calls if str(c[1]).endswith(f"/commands/{cmd['id']}/result"))


async def test_solarapp_may_not_run_scripts_or_cross_domain_services(hass: HomeAssistant, aioclient_mock) -> None:
    hass.states.async_set("sensor.pv_power", "1")
    hass.states.async_set("script.unlock_front_door", "off")
    called = []
    hass.services.async_register("script", "turn_on", lambda call: called.append(call))
    await _setup(hass, aioclient_mock)
    body = await _command(hass, aioclient_mock, {"id": 50, "service": "script.turn_on",
                                                 "entity_id": "script.unlock_front_door", "value": None})
    assert body["success"] is False and "ไม่อนุญาต" in body["message"]
    assert not called


async def test_a_stuck_service_call_times_out_and_commands_keep_working(hass: HomeAssistant, aioclient_mock, monkeypatch) -> None:
    import custom_components.solarapp.bridge as bridge_mod
    monkeypatch.setattr(bridge_mod, "SERVICE_TIMEOUT_SECONDS", 0.2)
    hass.states.async_set("sensor.pv_power", "1")
    hass.states.async_set("number.export_limit", "5000")

    async def stuck(call: ServiceCall) -> None:
        await asyncio.sleep(3600)

    hass.services.async_register("number", "set_value", stuck)
    await _setup(hass, aioclient_mock)
    body = await _command(hass, aioclient_mock, {"id": 60, "service": "number.set_value",
                                                 "entity_id": "number.export_limit", "value": 0})
    assert body["success"] is False and "ไม่ทราบผล" in body["message"]

    # The next poll still runs.
    body2 = await _command(hass, aioclient_mock, {"id": 61, "service": "number.set_value",
                                                  "entity_id": "number.not_here", "value": 0}, after=62)
    assert body2["success"] is False


async def test_only_listed_entities_can_be_controlled_when_a_list_is_set(hass: HomeAssistant, aioclient_mock) -> None:
    hass.states.async_set("sensor.pv_power", "1")
    hass.states.async_set("number.other", "1")
    await _setup(hass, aioclient_mock, options={"control_entities": ["number.export_limit"]})
    body = await _command(hass, aioclient_mock, {"id": 70, "service": "number.set_value",
                                                 "entity_id": "number.other", "value": 5})
    assert body["success"] is False and "number.other" in body["message"]


async def test_change_address_or_token_without_deleting(hass: HomeAssistant, aioclient_mock) -> None:
    entry = await _setup(hass, aioclient_mock)
    aioclient_mock.get("https://new.example/api/ingest/v1/ping", json=PING)
    aioclient_mock.post("https://new.example/api/ingest/v1/telemetry", status=202, json={"accepted": 1})
    aioclient_mock.get("https://new.example/api/ingest/v1/commands", json={"command": None})
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"url": "new.example"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.data == {"url": "https://new.example", "token": TOKEN}


async def test_send_now_button(hass: HomeAssistant, aioclient_mock) -> None:
    hass.states.async_set("sensor.pv_power", "7")
    await _setup(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.post(T, status=202, json={"accepted": 1})
    button = next(s.entity_id for s in hass.states.async_all("button"))
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    assert [c for c in aioclient_mock.mock_calls if str(c[1]) == T]


async def test_an_address_without_a_scheme_falls_back_to_http_on_the_lan(hass: HomeAssistant, aioclient_mock) -> None:
    aioclient_mock.get("https://192.168.1.20:8080/api/ingest/v1/ping", exc=__import__("aiohttp").ClientConnectionError())
    aioclient_mock.get("http://192.168.1.20:8080/api/ingest/v1/ping", json=PING)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"url": "192.168.1.20:8080", "token": TOKEN})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["url"] == "http://192.168.1.20:8080"
