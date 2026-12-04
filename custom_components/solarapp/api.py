"""HTTP client for the SolarApp ingest API (gateway token, Bearer auth)."""
from __future__ import annotations

import asyncio
from typing import Any

import aiohttp

from .const import COMMANDS_PATH, PING_PATH, TELEMETRY_PATH


class SolarAppAuthError(Exception):
    """The gateway token was refused (wrong, or revoked in SolarApp)."""


class SolarAppError(Exception):
    """SolarApp could not be reached or answered with a server error — worth retrying later."""


class SolarAppRejected(Exception):
    """SolarApp answered but refused the request itself (4xx other than 401/429) — retrying will not help."""


class SolarAppClient:
    def __init__(self, session: aiohttp.ClientSession, base_url: str, token: str) -> None:
        self._session = session
        self._base = base_url.strip().rstrip("/")
        self._token = token.strip()

    @property
    def base_url(self) -> str:
        return self._base

    async def _request(self, method: str, path: str, body: Any | None = None, timeout: float = 20) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {self._token}"}
        try:
            async with asyncio.timeout(timeout):
                async with self._session.request(method, self._base + path, json=body, headers=headers) as resp:
                    try:
                        data = await resp.json(content_type=None)
                    except (aiohttp.ContentTypeError, ValueError):
                        data = None
                    if resp.status == 401:
                        raise SolarAppAuthError("โทเค็นไม่ถูกต้อง หรือเกตเวย์ถูกยกเลิกใน SolarApp")
                    return resp.status, data
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SolarAppError(f"ติดต่อ SolarApp ไม่ได้: {err or type(err).__name__}") from err

    @staticmethod
    def _raise_for(status: int, data: Any, what: str) -> None:
        msg = data.get("error") if isinstance(data, dict) else None
        text = f"{what} (HTTP {status}){': ' + str(msg) if msg else ''}"
        if status == 429 or status >= 500:
            raise SolarAppError(text)
        raise SolarAppRejected(text)

    async def ping(self, timeout: float = 20) -> dict[str, Any]:
        status, data = await self._request("GET", PING_PATH, timeout=timeout)
        if status != 200 or not isinstance(data, dict) or not data.get("ok"):
            raise SolarAppError(f"ping ไม่สำเร็จ (HTTP {status})")
        return data

    async def push(self, payload: dict[str, Any]) -> dict[str, Any]:
        status, data = await self._request("POST", TELEMETRY_PATH, payload, timeout=60)
        if status != 202:
            self._raise_for(status, data, "ส่งข้อมูลไม่สำเร็จ")
        return data if isinstance(data, dict) else {}

    async def next_command(self) -> dict[str, Any] | None:
        status, data = await self._request("GET", COMMANDS_PATH)
        if status != 200 or not isinstance(data, dict):
            self._raise_for(status, data, "ขอคำสั่งไม่สำเร็จ")
        cmd = data.get("command")
        return cmd if isinstance(cmd, dict) else None

    async def report(self, command_id: int, body: dict[str, Any]) -> None:
        status, data = await self._request("POST", f"{COMMANDS_PATH}/{command_id}/result", body)
        if status not in (200, 202):
            self._raise_for(status, data, f"รายงานผลคำสั่ง {command_id} ไม่สำเร็จ")
