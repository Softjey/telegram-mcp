"""Live Telegram connections: opened by a request, closed when idle.

A connection's credentials are decrypted with the request's token and exist only in
memory. Its files live in a temporary directory that disappears with it.
"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import logging
import shutil
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from telethon import TelegramClient
from telethon.errors import AuthKeyError, UnauthorizedError
from telethon.sessions import StringSession

from telegram_mcp.client_identity import client_identity_kwargs
from telegram_mcp.identity import Identity, PerAccountDict, signed_in
from telegram_mcp.multiuser import vault
from telegram_mcp.multiuser.store import Grant, Store

logger = logging.getLogger("telegram_mcp.multiuser")

CONNECT_SECONDS = 25.0


class SignedOut(Exception):
    """The grant or its Telegram session is gone: the user has to connect again."""


class Busy(Exception):
    """Every connection slot is in use."""


def telegram_client(session: str, api_id: int, api_hash: str) -> TelegramClient:
    kwargs = {"device_model": "Telegram MCP", "receive_updates": False}
    kwargs.update(client_identity_kwargs())
    return TelegramClient(StringSession(session), api_id, api_hash, **kwargs)


@dataclass
class _Live:
    grant_id: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    identity: Optional[Identity] = None
    home: Optional[Path] = None
    users: int = 0
    last_used: float = 0.0


class SessionPool:
    def __init__(
        self,
        store: Store,
        idle_seconds: float = 300.0,
        max_live: int = 40,
        connect: Callable[[str, int, str], Any] = telegram_client,
    ):
        self._store = store
        self._idle = idle_seconds
        self._max = max_live
        self._connect = connect
        self._live: dict[str, _Live] = {}

    def __len__(self) -> int:
        return len(self._live)

    @asynccontextmanager
    async def signed_in(self, token: str):
        """Run a request as the owner of ``token``."""
        found = await self._store.token(vault.fingerprint(token), "access")
        grant = found and await self._store.grant(found.grant_id)
        if not grant:
            raise SignedOut
        try:
            key = vault.unwrap(token, found.key, grant.id)
            secret = vault.unseal(key, grant.secret, grant.id)
        except vault.VaultError as e:
            raise SignedOut from e

        live = self._live.get(grant.id)
        if live is None:
            await self._make_room()
            live = self._live.setdefault(grant.id, _Live(grant.id))
        live.users += 1
        try:
            async with live.lock:
                if live.identity is None:
                    await self._open(live, grant, secret)
            with signed_in(live.identity) as identity:
                yield identity
        finally:
            live.users -= 1
            live.last_used = time.monotonic()
            if live.identity is None and live.users == 0:
                self._live.pop(grant.id, None)

    async def _open(self, live: _Live, grant: Grant, secret: dict) -> None:
        client = self._connect(secret["session"], secret["api_id"], secret["api_hash"])
        try:
            async with asyncio.timeout(CONNECT_SECONDS):
                await client.connect()
                # Not is_user_authorized(): it also answers False for passing server
                # errors, and "no" here deletes the grant.
                me = await client.get_me()
                if me is None or me.id != grant.telegram_id:
                    raise SignedOut
        except (SignedOut, UnauthorizedError, AuthKeyError) as e:
            # Ended from Telegram's list of devices: nothing left to keep.
            await _quietly(client.disconnect())
            await self._store.drop_grant(grant.id)
            raise SignedOut from e
        except BaseException:
            await _quietly(client.disconnect())
            raise
        home = Path(tempfile.mkdtemp(prefix="telegram-mcp-")).resolve()
        for name in ("files", "cache"):
            (home / name).mkdir(mode=0o700)
        live.home = home
        live.identity = Identity(
            label=f"tg{grant.telegram_id}",
            client=client,
            mode=grant.mode,
            files=home / "files",
            cache=home / "cache",
        )

    async def _make_room(self) -> None:
        if len(self._live) < self._max:
            return
        idle = [live for live in self._live.values() if live.users == 0]
        if not idle:
            raise Busy
        await self._close(min(idle, key=lambda live: live.last_used))

    async def _close(self, live: _Live) -> None:
        self._live.pop(live.grant_id, None)
        identity, live.identity = live.identity, None
        if identity is None:
            return
        await _quietly(identity.client.disconnect())
        if live.home is not None:
            shutil.rmtree(live.home, ignore_errors=True)
        if not any(
            other.identity and other.identity.label == identity.label
            for other in self._live.values()
        ):
            PerAccountDict.forget(identity.label)

    async def close_idle(self) -> int:
        """Disconnect connections nobody used for a while; returns how many."""
        limit = time.monotonic() - self._idle
        idle = [live for live in self._live.values() if not live.users and live.last_used < limit]
        for live in idle:
            await self._close(live)
        if idle:
            release_memory()
        return len(idle)

    async def drop(self, grant_id: str) -> None:
        live = self._live.get(grant_id)
        if live is not None:
            await self._close(live)

    async def close(self) -> None:
        for live in list(self._live.values()):
            await self._close(live)


def release_memory() -> None:
    """Give freed memory back to the system; glibc otherwise keeps it."""
    gc.collect()
    if sys.platform == "linux":
        try:
            ctypes.CDLL(None).malloc_trim(0)
        except (AttributeError, OSError):
            pass  # musl returns memory by itself


async def _quietly(awaitable) -> None:
    try:
        await asyncio.wait_for(awaitable, 10)
    except Exception as e:
        logger.info("Disconnecting failed: %s", type(e).__name__)
