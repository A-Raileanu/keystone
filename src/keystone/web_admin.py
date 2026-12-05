"""Password-protected changes in the otherwise read-only status dashboard.

Viewing the dashboard needs no login. Changes (for now: adding and removing AI Ports) need a
password the operator sets the first time they make one. Sessions live in memory, so a
restart signs everyone out.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from pathlib import Path

from .auth import AuthRateLimiter, hash_password_sync
from .control import write_private_json

LOG = logging.getLogger(__name__)

SESSION_COOKIE = "keystone_admin"
SESSION_SECONDS = 12 * 3600
MIN_PASSWORD_LENGTH = 8
_MAX_SESSIONS = 32
_USERNAME = "admin"


class DashboardAdmin:
    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / "dashboard-admin.json"
        self._limiter = AuthRateLimiter()
        self._sessions: dict[str, float] = {}
        self._setup_lock = asyncio.Lock()

    def _credential(self) -> dict[str, str] | None:
        try:
            cred = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return cred if isinstance(cred, dict) and cred.get("hash") else None

    @property
    def configured(self) -> bool:
        return self._credential() is not None

    def _new_session(self) -> str:
        now = time.monotonic()
        self._sessions = {token: until for token, until in self._sessions.items() if until > now}
        while len(self._sessions) >= _MAX_SESSIONS:
            self._sessions.pop(min(self._sessions, key=self._sessions.__getitem__))
        token = secrets.token_urlsafe(32)
        self._sessions[token] = now + SESSION_SECONDS
        return token

    def session_valid(self, token: str | None) -> bool:
        until = self._sessions.get(token or "")
        return until is not None and until > time.monotonic()

    def logout(self, token: str | None) -> None:
        self._sessions.pop(token or "", None)

    async def set_initial_password(self, password: str) -> str:
        """Set the password once and sign in; raises ValueError if it is set or too short."""
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"Use at least {MIN_PASSWORD_LENGTH} characters")
        async with self._setup_lock:
            if self.configured:
                raise ValueError("A password is already set; sign in instead")
            cred = await asyncio.to_thread(hash_password_sync, _USERNAME, password)
            await asyncio.to_thread(write_private_json, self.path, cred)
        LOG.info("Dashboard password set; changes now require it")
        return self._new_session()

    async def login(self, remote: str | None, password: str) -> tuple[str | None, float]:
        """Return ``(session_token, retry_after)``; the token is None on a wrong password."""
        matched, retry_after = await self._limiter.verify_password(
            remote,
            _USERNAME,
            password,
            stored_cred=self._credential(),
            adopted=True,  # Never accept factory credentials.
            config_username="",
            config_password="",
        )
        return (self._new_session() if matched else None), retry_after
