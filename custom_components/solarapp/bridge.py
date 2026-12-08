"""The running link between one Home Assistant and one SolarApp gateway."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import SolarAppAuthError, SolarAppClient, SolarAppError, SolarAppRejected
from .const import (
    BACKLOG_BATCHES_PER_TICK,
    BACKLOG_CAP,
    CLOCK_SKEW_WARN_SECONDS,
    COMMANDS_PER_POLL,
    CONF_COMMAND_POLL,
    CONF_CONTROL,
    CONF_CONTROL_ENTITIES,
    CONF_EXTRA_ENTITIES,
    CONF_INTERVAL,
    CONF_MAX_AGE,
    DEFAULT_COMMAND_POLL,
    DEFAULT_INTERVAL,
    DEFAULT_MAX_AGE,
    DOMAIN,
    PING_REFRESH_SECONDS,
    PLATFORMS_EVERY_SECONDS,
    PING_RETRY_SECONDS,
    READ_BACK_WAIT_SECONDS,
    REPORT_RETRY_MINUTES,
    SERVICE_TIMEOUT_SECONDS,
    SIGNAL_UPDATE,
    STORAGE_VERSION,
)
from .logic import (
    add_to_backlog,
    build_payload,
    control_refusal,
    entities_to_send,
    is_stale,
    plan_command,
    read_back_matches,
    result_body,
    snapshot_samples,
    take_batch,
)

_LOGGER = logging.getLogger(__name__)


class SolarAppBridge:
    """Pushes mapped entities every interval, keeps what could not be sent, and carries out SolarApp commands."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: SolarAppClient, ping: dict[str, Any]) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.site: str | None = None
        self.gateway: str | None = None
        self.server_entities: list[str] = []
        self.status = "starting"
        self.last_error: str | None = None
        self.last_push: datetime | None = None
        self.last_accepted = 0
        self.last_rejected = 0
        self.last_reject_reasons: dict[str, Any] = {}
        self.last_unmapped: list[str] = []
        self.stale_entities: list[str] = []
        self._platforms_sent_at: datetime | None = None
        self.clock_skew_seconds: float | None = None
        self.last_command: str | None = None
        self.backlog: list[dict[str, Any]] = []
        self.backlog_dropped = 0
        self._store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.backlog.{entry.entry_id}")
        self._pending_reports: list[tuple[int, dict[str, Any], datetime]] = []
        self._ping_ok = False
        self._last_ping_try: datetime | None = None
        self._reauth_started = False
        self._unavailable_logged = False
        self._unsubs: list[Any] = []
        self._push_lock = asyncio.Lock()
        self._command_lock = asyncio.Lock()
        self._apply_ping(ping)

    # ── options ────────────────────────────────────────────────────────
    @property
    def interval(self) -> int:
        return int(self.entry.options.get(CONF_INTERVAL, DEFAULT_INTERVAL))

    @property
    def command_poll(self) -> int:
        return int(self.entry.options.get(CONF_COMMAND_POLL, DEFAULT_COMMAND_POLL))

    @property
    def max_age_seconds(self) -> int:
        return int(self.entry.options.get(CONF_MAX_AGE, DEFAULT_MAX_AGE)) * 60

    @property
    def control_enabled(self) -> bool:
        return bool(self.entry.options.get(CONF_CONTROL, True))

    @property
    def control_entities(self) -> list[str]:
        return list(self.entry.options.get(CONF_CONTROL_ENTITIES, []) or [])

    @property
    def entities(self) -> list[str]:
        return entities_to_send(self.server_entities, self.entry.options.get(CONF_EXTRA_ENTITIES, []))

    # ── lifecycle ──────────────────────────────────────────────────────
    async def async_start(self) -> None:
        stored = await self._store.async_load()
        if isinstance(stored, dict) and isinstance(stored.get("samples"), list):
            self.backlog = [s for s in stored["samples"] if isinstance(s, dict)]
        self._unsubs.append(async_track_time_interval(self.hass, self._push_tick, timedelta(seconds=self.interval)))
        self._unsubs.append(async_track_time_interval(self.hass, self._ping_tick, timedelta(seconds=PING_REFRESH_SECONDS)))
        if self.control_enabled:
            self._unsubs.append(async_track_time_interval(self.hass, self._command_tick, timedelta(seconds=self.command_poll)))
        self._push_tick(dt_util.utcnow())

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    async def async_flush_store(self) -> None:
        await self._store.async_save({"samples": self.backlog})

    def _spawn(self, coro, name: str) -> None:
        # Entry background tasks are cancelled when the entry unloads or reloads.
        self.entry.async_create_background_task(self.hass, coro, name)

    def _notify(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE.format(self.entry.entry_id))

    def _fail(self, err: Exception) -> None:
        if isinstance(err, SolarAppAuthError):
            self.status = "auth_error"
            if not self._reauth_started:
                self._reauth_started = True
                self.entry.async_start_reauth(self.hass)
        else:
            self.status = "error"
        self.last_error = str(err)
        if not self._unavailable_logged:
            _LOGGER.warning("SolarApp unavailable: %s", err)
            self._unavailable_logged = True
        self._notify()

    def _recovered(self) -> None:
        if self._unavailable_logged:
            _LOGGER.info("SolarApp reachable again")
            self._unavailable_logged = False

    # ── mapping ────────────────────────────────────────────────────────
    def _apply_ping(self, info: dict[str, Any]) -> None:
        self.site = info.get("site")
        self.gateway = info.get("gateway")
        ents = info.get("entities")
        self.server_entities = [e for e in ents if isinstance(e, str)] if isinstance(ents, list) else []
        self._ping_ok = True

    async def _refresh_mapping(self) -> None:
        self._last_ping_try = dt_util.utcnow()
        try:
            info = await self.client.ping()
        except (SolarAppError, SolarAppAuthError) as err:
            self._ping_ok = False
            self._fail(err)
            return
        self._apply_ping(info)
        self._notify()

    @callback
    def _ping_tick(self, _now: datetime) -> None:
        self._spawn(self._refresh_mapping(), "solarapp ping")

    # ── telemetry ──────────────────────────────────────────────────────
    @callback
    def _push_tick(self, _now: datetime) -> None:
        if not self._push_lock.locked():
            self._spawn(self.async_push(), "solarapp push")

    def _snapshot(self) -> dict[str, Any]:
        now = dt_util.utcnow()
        states: dict[str, str | None] = {}
        units: dict[str, str | None] = {}
        classes: dict[str, str | None] = {}
        stale: list[str] = []
        for entity_id in self.entities:
            st = self.hass.states.get(entity_id)
            if st is None:
                continue
            reported = getattr(st, "last_reported", None) or st.last_updated
            if is_stale((now - reported).total_seconds(), self.max_age_seconds):
                stale.append(entity_id)
                continue
            states[entity_id] = st.state
            units[entity_id] = st.attributes.get("unit_of_measurement")
            classes[entity_id] = st.attributes.get("device_class")
        self.stale_entities = stale
        # Which integration owns each entity: sent every PLATFORMS_EVERY_SECONDS
        # (SolarApp keeps the last one), not on every push.
        platforms: dict[str, str | None] = {}
        if self._platforms_sent_at is None or (now - self._platforms_sent_at).total_seconds() >= PLATFORMS_EVERY_SECONDS:
            registry = er.async_get(self.hass)
            for entity_id in states:
                entry = registry.async_get(entity_id)
                platforms[entity_id] = entry.platform if entry else None
            self._platforms_sent_at = now
        return build_payload(states, dt_util.now().replace(microsecond=0).isoformat(), units, classes, platforms)

    async def async_push(self) -> None:
        """Send queued readings (oldest first), then the current snapshot. Public: the "send now" button."""
        async with self._push_lock:
            # A failed ping at start-up (or later) is retried soon, not in 10 minutes.
            if not self._ping_ok and (self._last_ping_try is None
                                      or (dt_util.utcnow() - self._last_ping_try).total_seconds() >= PING_RETRY_SECONDS):
                await self._refresh_mapping()
            if not self.entities:
                if self._ping_ok:
                    self.status = "no_entities"
                    self.last_error = "ยังไม่ได้จับคู่ entity — จับคู่ในหน้า \"เชื่อมต่อ Home Assistant\" ของไซต์ใน SolarApp"
                self._notify()
                return
            payload = self._snapshot()

            if self.backlog and not await self._flush_backlog():
                self._queue(payload)
                return
            if not payload["values"]:
                self.status = "no_values"
                self.last_error = ("entity ที่จับคู่ไว้ไม่มีค่าตัวเลขที่สด (unavailable / unknown / ไม่อัปเดตนานเกินกำหนด)"
                                   + (f": {', '.join(self.stale_entities[:5])}" if self.stale_entities else ""))
                self._notify()
                return
            try:
                result = await self.client.push(payload)
            except SolarAppRejected as err:
                self.status, self.last_error = "rejected", str(err)
                self._notify()
                return
            except (SolarAppError, SolarAppAuthError) as err:
                self._queue(payload)
                self._fail(err)
                return
            self._accepted(result)

    def _queue(self, payload: dict[str, Any]) -> None:
        if payload.get("values"):
            self.backlog_dropped += add_to_backlog(self.backlog, snapshot_samples(payload), BACKLOG_CAP)
            self._store.async_delay_save(lambda: {"samples": self.backlog}, 30)
        self._notify()

    async def _flush_backlog(self) -> bool:
        """Send queued samples in batches. False when SolarApp is still unreachable."""
        for _ in range(BACKLOG_BATCHES_PER_TICK):
            if not self.backlog:
                break
            batch = take_batch(self.backlog)
            try:
                result = await self.client.push({"samples": batch})
            except SolarAppRejected as err:
                # The server will never take these (e.g. older than it keeps): drop, don't loop.
                _LOGGER.warning("SolarApp refused %s queued samples: %s", len(batch), err)
                del self.backlog[:len(batch)]
                continue
            except (SolarAppError, SolarAppAuthError) as err:
                self._fail(err)
                return False
            del self.backlog[:len(batch)]
            self._recovered()
            _LOGGER.info("SolarApp: sent %s queued samples (%s accepted)", len(batch), result.get("accepted"))
        self._store.async_delay_save(lambda: {"samples": self.backlog}, 5)
        return True

    def _accepted(self, result: dict[str, Any]) -> None:
        self._recovered()
        self.last_push = dt_util.utcnow()
        self.last_accepted = int(result.get("accepted") or 0)
        self.last_rejected = int(result.get("rejected") or 0)
        reasons = result.get("rejectReasons")
        self.last_reject_reasons = reasons if isinstance(reasons, dict) else {}
        unmapped = result.get("unmappedEntities")
        self.last_unmapped = [u for u in unmapped if isinstance(u, str)] if isinstance(unmapped, list) else []
        self.clock_skew_seconds = None
        server_time = dt_util.parse_datetime(str(result.get("serverTimeUtc") or ""))
        if server_time is not None:
            if server_time.tzinfo is None:
                server_time = server_time.replace(tzinfo=dt_util.UTC)
            self.clock_skew_seconds = round((dt_util.utcnow() - server_time).total_seconds())
        if self.last_accepted == 0 and self.last_rejected > 0:
            self.status = "rejected"
            self.last_error = f"SolarApp ไม่รับค่า: {self.last_reject_reasons or self.last_rejected}"
        elif self.clock_skew_seconds is not None and abs(self.clock_skew_seconds) > CLOCK_SKEW_WARN_SECONDS:
            self.status = "ok"
            self.last_error = f"นาฬิกาของ Home Assistant ต่างจากเซิร์ฟเวอร์ {self.clock_skew_seconds} วินาที — ตรวจการตั้งเวลา"
        else:
            self.status = "ok"
            self.last_error = None
        self._notify()

    # ── control ────────────────────────────────────────────────────────
    @callback
    def _command_tick(self, _now: datetime) -> None:
        if not self._command_lock.locked():
            self._spawn(self._poll_commands(), "solarapp commands")

    async def _poll_commands(self) -> None:
        async with self._command_lock:
            await self._retry_reports()
            for _ in range(COMMANDS_PER_POLL):     # queued commands back to back
                try:
                    cmd = await self.client.next_command()
                except (SolarAppError, SolarAppAuthError, SolarAppRejected) as err:
                    _LOGGER.debug("SolarApp command poll failed: %s", err)
                    return
                if cmd is None:
                    return
                await self._run_command(cmd)

    async def _run_command(self, cmd: dict[str, Any]) -> None:
        plan, problem = plan_command(cmd)
        command_id = cmd.get("id")
        if plan is None:
            if isinstance(command_id, int):
                await self._report(command_id, False, problem or "ทำคำสั่งไม่ได้", None)
            return
        refusal = control_refusal(plan, self.control_entities)
        if refusal:
            await self._report(plan.command_id, False, refusal, self._state_of(plan.target))
            return
        expires = dt_util.parse_datetime(str(cmd.get("expires_at") or ""))
        if expires is not None and expires < dt_util.utcnow():
            await self._report(plan.command_id, False, "คำสั่งหมดอายุก่อนถึง Home Assistant — ไม่สั่ง", None)
            return

        state = self.hass.states.get(plan.target)
        if state is None or state.state in ("unavailable", "unknown"):
            await self._report(plan.command_id, False,
                               f"ไม่พบ {plan.target} หรือสถานะเป็น {state.state if state else 'ไม่มี'}", None)
            return

        try:
            async with asyncio.timeout(SERVICE_TIMEOUT_SECONDS):
                for call in plan.calls:
                    await self.hass.services.async_call(
                        call.domain, call.service, call.data or None, blocking=True,
                        target={"entity_id": call.entity_id},
                    )
        except TimeoutError:
            await self._report(plan.command_id, False,
                               f"Home Assistant สั่ง {plan.target} ไม่เสร็จใน {SERVICE_TIMEOUT_SECONDS} วินาที — ไม่ทราบผลแน่ชัด",
                               self._state_of(plan.target))
            return
        except Exception as err:  # noqa: BLE001 — the reason goes back to SolarApp
            await self._report(plan.command_id, False, f"Home Assistant สั่ง {plan.target} ไม่สำเร็จ: {err}",
                               self._state_of(plan.target))
            return

        for _ in range(READ_BACK_WAIT_SECONDS):
            if read_back_matches(plan.domain, plan.expected, self._state_of(plan.target)):
                break
            await asyncio.sleep(1)
        actual = self._state_of(plan.target)
        ok = read_back_matches(plan.domain, plan.expected, actual)
        message = (f"Home Assistant: {plan.target} = {actual}" if ok else
                   f"{plan.target} ยังไม่เป็น {plan.expected} หลังรอ {READ_BACK_WAIT_SECONDS} วินาที (อ่านได้ {actual}) — คำสั่งอาจไม่สำเร็จ")
        await self._report(plan.command_id, ok, message, actual)
        self.last_command = f"{cmd.get('description') or plan.target}: {'สำเร็จ' if ok else 'ไม่สำเร็จ'}"
        self._notify()

    def _state_of(self, entity_id: str) -> str | None:
        st = self.hass.states.get(entity_id)
        return st.state if st is not None else None

    async def _report(self, command_id: int, ok: bool, message: str, read_back: str | None) -> None:
        body = result_body(ok, message, read_back)
        try:
            await self.client.report(command_id, body)
        except (SolarAppError, SolarAppAuthError) as err:
            # SolarApp still accepts the result for 30 minutes: keep it and retry.
            _LOGGER.warning("SolarApp: result of command %s not delivered, will retry: %s", command_id, err)
            self._pending_reports.append((command_id, body, dt_util.utcnow()))
        except SolarAppRejected as err:
            _LOGGER.warning("SolarApp refused the result of command %s: %s", command_id, err)

    async def _retry_reports(self) -> None:
        keep: list[tuple[int, dict[str, Any], datetime]] = []
        for command_id, body, since in self._pending_reports:
            if dt_util.utcnow() - since > timedelta(minutes=REPORT_RETRY_MINUTES):
                continue
            try:
                await self.client.report(command_id, body)
            except (SolarAppError, SolarAppAuthError):
                keep.append((command_id, body, since))
            except SolarAppRejected:
                pass
        self._pending_reports = keep
