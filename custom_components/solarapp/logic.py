"""Pure logic of the SolarApp integration (no Home Assistant imports).

Kept separate so it can be unit-tested with plain Python and so the rules
match the server and the YAML package SolarApp generates:

* telemetry: ``{"ts": <ISO with offset>, "values": {entity_id: number}}``;
  ``on``/``off`` become 1/0, anything that is not a number (``unavailable``,
  ``unknown``, text) is left out — missing is never sent as 0;
* commands: ``{"id", "type", "entity_id", "service", "value", ...}`` from
  ``GET /api/ingest/v1/commands``; the value is already scaled / mapped by
  the server. Number-like services get ``value``, selects get ``option``,
  time entities get ``time`` (a window "HH:mm-HH:mm" sets start/end on two
  entities), ``turn_on`` / ``turn_off`` get no data;
* read-back: the entity must show the commanded value (numbers within
  max(0.01, 1 %), times by HH:MM, text exactly).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

NOT_A_VALUE = {"unavailable", "unknown", "none", ""}
SELECT_DOMAINS = {"select", "input_select"}

# What SolarApp may operate. Matches what its control-mapping page offers
# (number / select / switch / time and their input_* helpers); anything else
# — scripts, locks, covers, homeassistant.* — is refused here, whatever the
# server sends.
ALLOWED_CONTROL_DOMAINS = {"number", "input_number", "select", "input_select", "switch", "input_boolean", "time"}

MAX_SAMPLES_PER_REQUEST = 5000   # server limit (TelemetryIngestService.MaxSamplesPerRequest)


def state_to_number(state: str | None) -> float | None:
    """A HA state as a number for SolarApp, or None when it is not one."""
    if state is None:
        return None
    s = str(state).strip()
    if s.lower() in NOT_A_VALUE:
        return None
    if s == "on":
        return 1.0
    if s == "off":
        return 0.0
    try:
        v = float(s)
    except ValueError:
        return None
    if v != v or v in (float("inf"), float("-inf")):  # NaN / inf
        return None
    return v


def build_payload(states: dict[str, str | None], ts_iso: str,
                  units: dict[str, str | None] | None = None,
                  device_classes: dict[str, str | None] | None = None,
                  platforms: dict[str, str | None] | None = None) -> dict[str, Any]:
    """The snapshot body for ``POST /api/ingest/v1/telemetry``.

    ``units`` / ``device_classes`` (from the entities' attributes) go along for
    the values that are sent, so SolarApp can check a mapping's scale (W vs kW)
    and suggest keys; ``platforms`` (the integration owning each entity:
    modbus, template, utility_meter…) lets it skip forecasts and calculated
    sensors when it suggests maps. Servers that do not know these fields ignore them.
    """
    values: dict[str, float] = {}
    for entity_id, state in states.items():
        v = state_to_number(state)
        if v is not None:
            values[entity_id] = v
    payload: dict[str, Any] = {"ts": ts_iso, "values": values}
    u = {e: units[e] for e in values if units and units.get(e)}
    d = {e: device_classes[e] for e in values if device_classes and device_classes.get(e)}
    if u:
        payload["units"] = u
    if d:
        payload["device_classes"] = d
    p = {e: platforms[e] for e in values if platforms and platforms.get(e)}
    if p:
        payload["platforms"] = p
    return payload


def snapshot_samples(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """A snapshot as ``samples`` entries — the form used to send it later (backlog)."""
    ts = payload["ts"]
    units = payload.get("units") or {}
    out = []
    for e, v in payload["values"].items():
        sample: dict[str, Any] = {"entity_id": e, "ts": ts, "value": v}
        if units.get(e):
            sample["unit"] = units[e]
        out.append(sample)
    return out


def add_to_backlog(backlog: list[dict[str, Any]], samples: list[dict[str, Any]], cap: int) -> int:
    """Append, keeping the newest ``cap`` samples. Returns how many old samples were dropped."""
    backlog.extend(samples)
    over = len(backlog) - cap
    if over > 0:
        del backlog[:over]
        return over
    return 0


def take_batch(backlog: list[dict[str, Any]], size: int = MAX_SAMPLES_PER_REQUEST) -> list[dict[str, Any]]:
    """The oldest samples, at most ``size``, never splitting one snapshot (one ``ts``):
    SolarApp sums several entities mapped to one key per timestamp and refuses an
    incomplete sum. Not removed here — remove only after the server accepted them."""
    if len(backlog) <= size:
        return backlog[:]
    cut = size
    while cut > 0 and backlog[cut - 1]["ts"] == backlog[cut]["ts"]:
        cut -= 1
    return backlog[:cut or size]   # one snapshot larger than a request: send it split rather than never


def is_stale(age_seconds: float | None, max_age_seconds: float) -> bool:
    """A state not reported for longer than ``max_age_seconds`` (0 = never stale)."""
    return max_age_seconds > 0 and age_seconds is not None and age_seconds > max_age_seconds


def control_refusal(plan: "CommandPlan", allowed_entities: list[str] | None) -> str | None:
    """Why SolarApp may not run this plan here, or None."""
    for call in plan.calls:
        if call.domain not in ALLOWED_CONTROL_DOMAINS:
            return f"ไม่อนุญาตให้ SolarApp สั่ง {call.domain}.{call.service}"
        entity_domain = call.entity_id.split(".", 1)[0]
        if entity_domain != call.domain:
            return f"service {call.domain}.{call.service} ใช้กับ {call.entity_id} ไม่ได้"
        if allowed_entities and call.entity_id not in allowed_entities:
            return f"{call.entity_id} ไม่อยู่ในรายการ entity ที่ให้ SolarApp สั่งได้ (ตั้งที่ Configure ของ integration)"
    return None


def entities_to_send(server_entities: list[str] | None, extra: list[str] | None) -> list[str]:
    """Entities mapped on the SolarApp gateway page plus any added in the options, de-duplicated."""
    seen: list[str] = []
    for e in (server_entities or []) + (extra or []):
        e = (e or "").strip().lower()
        if "." in e and e not in seen:
            seen.append(e)
    return seen


@dataclass
class ServiceCall:
    domain: str
    service: str
    entity_id: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class CommandPlan:
    command_id: int
    target: str
    calls: list[ServiceCall]
    expected: str
    domain: str


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def plan_command(cmd: dict[str, Any]) -> tuple[CommandPlan | None, str | None]:
    """How to carry out a SolarApp command, or why it cannot be done."""
    try:
        command_id = int(cmd["id"])
    except (KeyError, TypeError, ValueError):
        return None, "คำสั่งไม่มี id"
    service_full = str(cmd.get("service") or "")
    if "." not in service_full:
        return None, f"service ไม่ถูกต้อง: {service_full!r}"
    domain, verb = service_full.split(".", 1)
    entities = [e.strip() for e in str(cmd.get("entity_id") or "").split(",") if e.strip()]
    if not entities:
        return None, "คำสั่งไม่มี entity"
    target = entities[0]
    value = cmd.get("value")
    text = _as_text(value)

    if verb in ("turn_on", "turn_off"):
        calls = [ServiceCall(domain, verb, target)]
        expected = "on" if verb == "turn_on" else "off"
    elif domain in SELECT_DOMAINS:
        calls = [ServiceCall(domain, verb, target, {"option": text})]
        expected = text
    elif domain == "time":
        if "-" not in text:
            return None, (f"ค่า {text} ใช้กับ time entity ไม่ได้ — การปิดช่วงเวลาต้องผูก switch แยก"
                          if text == "off" else f"ค่า {text} ใช้กับ time entity ไม่ได้")
        start, end = text.split("-", 1)
        calls = [ServiceCall("time", "set_value", target, {"time": start})]
        if len(entities) > 1:
            calls.append(ServiceCall("time", "set_value", entities[1], {"time": end}))
        expected = start
    else:
        calls = [ServiceCall(domain, verb, target, {"value": value})]
        expected = text
    return CommandPlan(command_id, target, calls, expected, domain), None


def read_back_matches(domain: str, expected: str, actual: str | None) -> bool:
    """Does the entity now show the commanded value?"""
    if actual is None:
        return False
    actual = str(actual)
    if domain == "time":
        return actual[:5] == expected[:5]
    a, e = state_to_number(actual), state_to_number(expected)
    if a is not None and e is not None and actual not in ("on", "off"):
        return abs(a - e) <= max(0.01, abs(e) * 0.01)
    return actual == expected


def result_body(success: bool, message: str, read_back: str | None) -> dict[str, Any]:
    """Body for ``POST /api/ingest/v1/commands/{id}/result``."""
    return {"success": bool(success), "message": (message or "")[:900], "read_back": read_back}


# ── choosing extra entities in the options (tick list + "tick suggested") ──

# Sensors worth listing: anything measuring power, energy, the battery, the
# grid or light. Temperature is listed but only suggested by name / device.
LISTED_DEVICE_CLASSES = {
    "power", "energy", "energy_storage", "battery", "voltage", "current", "frequency", "power_factor",
    "apparent_power", "reactive_power", "illuminance", "irradiance", "temperature", "humidity",
}
LISTED_UNITS = {
    "w", "kw", "mw", "wh", "kwh", "mwh", "va", "kva", "var", "kvar", "v", "a", "ma", "hz",
    "lx", "w/m²", "w/m2", "uv index",
}
# Light sensors feed the expected-PV model, so they are suggested on any device.
SUGGESTED_DEVICE_CLASSES = {"illuminance", "irradiance"}
SUGGEST_WORDS = (
    "pv", "solar", "inverter", "battery", "batt", "bms", "soc", "grid", "load", "export", "import",
    "feed", "meter", "consum", "house", "ems", "mppt", "lux", "illuminance", "irradiance", "radiation",
)
MAX_LISTED = 300

QUICK_KEEP = "keep"
QUICK_SUGGESTED = "suggested"
QUICK_ALL = "all"
QUICK_NONE = "none"
QUICK_ACTIONS = (QUICK_KEEP, QUICK_SUGGESTED, QUICK_ALL, QUICK_NONE)


@dataclass(frozen=True)
class EntityInfo:
    """What the options need to know about one sensor (gathered from the state machine and registry)."""
    entity_id: str
    name: str
    state: str | None
    device_class: str | None = None
    unit: str | None = None
    device_id: str | None = None
    platform: str | None = None


@dataclass(frozen=True)
class Candidate:
    entity_id: str
    label: str
    suggested: bool


def _is_listed(info: EntityInfo) -> bool:
    return (info.device_class or "").lower() in LISTED_DEVICE_CLASSES or (info.unit or "").strip().lower() in LISTED_UNITS


# Calculated from other sensors, predicted, or a phone: listed but never suggested
# (SolarApp works from the measured sensors and does its own sums).
NOT_SUGGESTED_PLATFORMS = {
    "utility_meter", "integration", "derivative", "statistics", "min_max", "filter", "history_stats", "trend",
    "open_meteo_solar_forecast", "forecast_solar", "solcast_solar", "solcast", "mobile_app",
}
_NOT_SUGGESTED_NAME = re.compile(r"_(?:hourly|daily|weekly|monthly|quarterly|yearly)$|forecast|tomorrow|_d[1-9]$"
                                 r"|(?:energy|power)_production|dew_point|feels_like|heat_index")


def _is_suggested(info: EntityInfo, mapped_devices: set[str]) -> bool:
    if state_to_number(info.state) is None:
        return False          # not reporting a number now: nothing useful to send
    if (info.platform or "") in NOT_SUGGESTED_PLATFORMS or _NOT_SUGGESTED_NAME.search(info.entity_id):
        return False
    if info.device_id and info.device_id in mapped_devices:
        return True           # on the same device as an entity already mapped in SolarApp
    if (info.device_class or "").lower() in SUGGESTED_DEVICE_CLASSES:
        return True
    text = f"{info.entity_id} {info.name}".lower()
    return any(word in text for word in SUGGEST_WORDS)


def entity_candidates(infos: list[EntityInfo], mapped: list[str] | None, own_platform: str,
                      limit: int = MAX_LISTED) -> list[Candidate]:
    """
    Sensors to offer as tick boxes: power / energy / battery / grid / light
    readings, leaving out what SolarApp's mapping already sends and this
    integration's own sensors. Suggested ones come first, marked ⭐.
    """
    mapped_ids = {m.strip().lower() for m in mapped or []}
    mapped_devices = {i.device_id for i in infos if i.entity_id in mapped_ids and i.device_id}
    out: list[Candidate] = []
    for info in infos:
        if info.entity_id in mapped_ids or info.platform == own_platform or not _is_listed(info):
            continue
        suggested = _is_suggested(info, mapped_devices)
        value = info.state if state_to_number(info.state) is not None else "–"
        unit = f" {info.unit}" if info.unit and value != "–" else ""
        label = f"{'⭐ ' if suggested else ''}{info.name or info.entity_id} · {value}{unit} ({info.entity_id})"
        out.append(Candidate(info.entity_id, label, suggested))
    out.sort(key=lambda c: (not c.suggested, c.label.lstrip("⭐ ").lower()))
    return out[:limit]


def quick_pick(action: str, picked: list[str], candidates: list[Candidate]) -> list[str]:
    """Apply a quick action to the ticked entities: add the suggested ones, tick all, or untick all."""
    if action == QUICK_NONE:
        return []
    if action == QUICK_ALL:
        add = [c.entity_id for c in candidates]
    elif action == QUICK_SUGGESTED:
        add = [c.entity_id for c in candidates if c.suggested]
    else:
        return list(picked)
    return list(dict.fromkeys(list(picked) + add))
