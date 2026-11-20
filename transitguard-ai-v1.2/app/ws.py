"""WebSocket connection manager for real-time alerts.

Sync request handlers (run in FastAPI's thread pool) call `push_*` which
schedules the async send on the main event loop.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict

from fastapi import WebSocket

log = logging.getLogger("transitguard.ws")


class ConnectionManager:
    def __init__(self) -> None:
        self.by_user: dict[int, set[WebSocket]] = defaultdict(set)
        self.roles: dict[int, str] = {}
        self.loop: asyncio.AbstractEventLoop | None = None

    async def connect(self, ws: WebSocket, user_id: int, role: str) -> None:
        await ws.accept()
        self.by_user[user_id].add(ws)
        self.roles[user_id] = role

    def disconnect(self, ws: WebSocket, user_id: int) -> None:
        self.by_user[user_id].discard(ws)
        if not self.by_user[user_id]:
            self.by_user.pop(user_id, None)
            self.roles.pop(user_id, None)

    async def _send(self, user_ids: list[int], message: dict) -> None:
        data = json.dumps(message, default=str)
        for uid in user_ids:
            for ws in list(self.by_user.get(uid, ())):
                try:
                    await ws.send_text(data)
                except Exception:  # connection dropped
                    self.disconnect(ws, uid)

    def _schedule(self, coro) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            running.create_task(coro)
        elif self.loop is not None and self.loop.is_running():
            asyncio.run_coroutine_threadsafe(coro, self.loop)
        else:
            coro.close()

    def push_to_users(self, user_ids: list[int], message: dict) -> None:
        self._schedule(self._send(list(user_ids), message))

    def push_to_roles(self, roles: tuple[str, ...], message: dict) -> None:
        uids = [uid for uid, r in self.roles.items() if r in roles]
        self._schedule(self._send(uids, message))

    def online_count(self) -> int:
        return len(self.by_user)


manager = ConnectionManager()
