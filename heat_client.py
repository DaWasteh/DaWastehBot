"""Heat WebSocket-Client (``wss://heat-api.j38.net/channel/<owner_id>``).

Empfängt Live-Klick-Koordinaten deiner Twitch-Zuschauer von der Heat-Extension
(komplett ohne Admin-/Mod-Rechte!), verknüpft bekannte numerische Twitch-IDs
mit dem lokalen ``UserPortfolioStore`` und merkt sich die letzte Klick-Position
pro Zuschauer für zielgenaues KI-Zeichnen ("PandaBot mal genau da ...").
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import aiohttp

LOGGER = logging.getLogger("pandabot.heat")

HEAT_WS_BASE = "wss://heat-api.j38.net/channel"


@dataclass(frozen=True)
class HeatClickEvent:
    """Validiertes Heat-Klick-Event."""

    raw_id: str
    twitch_user_id: str | None
    x: float
    y: float
    timestamp: float


def parse_heat_message(raw_text: str, *, now: float | None = None) -> HeatClickEvent | None:
    """Parst ein Heat-WebSocket-JSON-Event und clampt Koordinaten auf [0.0, 1.0]."""
    try:
        data = json.loads(raw_text)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("type") != "click":
        return None
    try:
        x = max(0.0, min(1.0, float(data.get("x", 0.5))))
        y = max(0.0, min(1.0, float(data.get("y", 0.5))))
    except (TypeError, ValueError):
        return None
    raw_id = str(data.get("id", "")).strip()
    # Echte Twitch-User-IDs sind rein numerisch; anonyme/opaque IDs starten mit A/U.
    twitch_uid = raw_id if raw_id.isdigit() else None
    ts = time.monotonic() if now is None else now
    return HeatClickEvent(raw_id=raw_id, twitch_user_id=twitch_uid, x=x, y=y, timestamp=ts)


class HeatClient:
    """Reconnecting WebSocket-Client für die Heat-Twitch-Extension."""

    def __init__(
        self,
        channel_id: str,
        *,
        on_click: Callable[[HeatClickEvent], Awaitable[None]] | None = None,
        click_ttl_s: float = 90.0,
        per_user_rate_limit_s: float = 0.25,
    ) -> None:
        self.channel_id = str(channel_id).strip()
        self.on_click = on_click
        self.click_ttl_s = click_ttl_s
        self.per_user_rate_limit_s = per_user_rate_limit_s
        self._task: asyncio.Task[None] | None = None
        self._connected = False
        self._last_click_by_user: dict[str, HeatClickEvent] = {}
        self._last_click_any: HeatClickEvent | None = None
        self._rate_limit_ts: dict[str, float] = {}

    @property
    def ws_url(self) -> str:
        return f"{HEAT_WS_BASE}/{self.channel_id}"

    @property
    def connected(self) -> bool:
        return self._connected

    def get_recent_click(
        self, user_id: str | None = None, *, now: float | None = None
    ) -> tuple[float, float] | None:
        """Gibt die letzte frische Heat-Klick-Koordinate (x, y) dieses Users zurück."""
        ts = time.monotonic() if now is None else now
        if user_id:
            ev = self._last_click_by_user.get(str(user_id))
            if ev is not None and (ts - ev.timestamp) <= self.click_ttl_s:
                return (ev.x, ev.y)
        if self._last_click_any is not None and (ts - self._last_click_any.timestamp) <= 20.0:
            return (self._last_click_any.x, self._last_click_any.y)
        return None

    async def handle_raw_message(self, raw_text: str, *, now: float | None = None) -> bool:
        """Verarbeitet eine eingehende Heat-Nachricht (auch direkt unit-testbar)."""
        ev = parse_heat_message(raw_text, now=now)
        if ev is None:
            return False
        rate_key = ev.raw_id or "anon"
        last_ts = self._rate_limit_ts.get(rate_key, 0.0)
        if ev.timestamp - last_ts < self.per_user_rate_limit_s:
            return False
        self._rate_limit_ts[rate_key] = ev.timestamp
        self._last_click_any = ev
        if ev.twitch_user_id:
            self._last_click_by_user[ev.twitch_user_id] = ev
        if self.on_click is not None:
            await self.on_click(ev)
        return True

    def start(self) -> None:
        if not self.channel_id or not self.channel_id.isdigit():
            LOGGER.info("Heat-Client übersprungen (keine gültige numerische Channel-ID).")
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._connected = False
        if self._task is None:
            return
        task = self._task
        self._task = None
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _run_loop(self) -> None:
        backoff = 2.0
        while True:
            try:
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=10.0)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.ws_connect(self.ws_url, heartbeat=30.0) as ws:
                        self._connected = True
                        backoff = 2.0
                        LOGGER.info("Heat-WebSocket verbunden: %s", self.ws_url)
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                await self.handle_raw_message(msg.data)
                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
            except asyncio.CancelledError:
                self._connected = False
                raise
            except Exception as exc:  # noqa: BLE001
                self._connected = False
                LOGGER.debug("Heat-WebSocket getrennt (%s), Reconnect in %.0fs", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(60.0, backoff * 1.8)
