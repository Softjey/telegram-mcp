"""Persistence. Everything that knows about SQL is in this file.

To move to another database, implement Store for it, add its scheme to open_store and
run ``python -m telegram_mcp.multiuser copy OLD_URL NEW_URL``.
"""

from __future__ import annotations

import sqlite3
import time
from abc import ABC, abstractmethod
from dataclasses import astuple, dataclass, fields
from pathlib import Path
from typing import Iterable, Optional


@dataclass
class Client:
    """An OAuth client registration (one installation of an MCP client)."""

    id: str
    data: str
    created: float


@dataclass
class Invite:
    code_hash: str
    expires: float


@dataclass
class Member:
    telegram_id: int
    joined: float


@dataclass
class Grant:
    """One connection: a person, an MCP client, and the sealed Telegram session."""

    id: str
    telegram_id: int
    client_id: str
    mode: str
    secret: bytes
    created: float


@dataclass
class Token:
    """kind is code, access or refresh. ``key`` is the grant's key wrapped by the token."""

    token_hash: str
    kind: str
    grant_id: str
    client_id: str
    key: bytes
    data: str
    expires: float


# Parents before children: copy_store inserts in this order.
TABLES = {
    "clients": Client,
    "invites": Invite,
    "members": Member,
    "grants": Grant,
    "tokens": Token,
}


class NotInvited(Exception):
    """Not a member, and no valid invite was given."""


class Store(ABC):
    @abstractmethod
    async def add(self, row) -> None:
        """Insert one record of any TABLES type."""

    @abstractmethod
    async def rows(self, table: str) -> Iterable:
        """Every record of a table, for copying."""

    @abstractmethod
    async def client(self, client_id: str) -> Optional[Client]: ...

    @abstractmethod
    async def invite_valid(self, code_hash: str) -> bool: ...

    @abstractmethod
    async def admit(self, grant: Grant, invite_hash: Optional[str]) -> None:
        """Atomically save a grant for a member, or for a newcomer by using up an invite.

        Raises NotInvited and changes nothing otherwise.
        """

    @abstractmethod
    async def grant(self, grant_id: str) -> Optional[Grant]: ...

    @abstractmethod
    async def drop_grant(self, grant_id: str) -> None:
        """Delete a grant and all its tokens."""

    @abstractmethod
    async def token(self, token_hash: str, kind: str) -> Optional[Token]:
        """An unexpired token."""

    @abstractmethod
    async def take_token(self, token_hash: str, kind: str) -> Optional[Token]:
        """Atomically remove and return an unexpired token: only one caller gets it."""

    @abstractmethod
    async def expire_token(self, token_hash: str, at: float) -> None:
        """Bring a token's expiry forward."""

    @abstractmethod
    async def purge(self) -> None:
        """Delete what has expired, and grants and clients nothing can use any more."""

    @abstractmethod
    async def close(self) -> None: ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    id TEXT PRIMARY KEY, data TEXT NOT NULL, created DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS invites (
    code_hash TEXT PRIMARY KEY, expires DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS members (
    telegram_id BIGINT PRIMARY KEY, joined DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS grants (
    id TEXT PRIMARY KEY, telegram_id BIGINT NOT NULL, client_id TEXT NOT NULL,
    mode TEXT NOT NULL, secret BLOB NOT NULL, created DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL,
    grant_id TEXT NOT NULL REFERENCES grants (id) ON DELETE CASCADE,
    client_id TEXT NOT NULL, key BLOB NOT NULL, data TEXT NOT NULL,
    expires DOUBLE PRECISION NOT NULL);
CREATE INDEX IF NOT EXISTS tokens_by_grant ON tokens (grant_id);
"""

UNUSED_CLIENT_SECONDS = 7 * 86400


class SqliteStore(Store):
    """One file. Calls take microseconds, so they run on the event loop, one at a time."""

    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).touch(mode=0o600)
        self._db = sqlite3.connect(path)
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.execute("PRAGMA busy_timeout = 5000")
        self._db.execute("PRAGMA secure_delete = ON")
        self._db.executescript(_SCHEMA)

    def _one(self, kind, where: str, *args):
        table = next(name for name, cls in TABLES.items() if cls is kind)
        columns = ", ".join(field.name for field in fields(kind))
        row = self._db.execute(f"SELECT {columns} FROM {table} WHERE {where}", args).fetchone()
        return None if row is None else kind(*row)

    def _insert(self, row) -> None:
        table = next(name for name, cls in TABLES.items() if cls is type(row))
        names = [field.name for field in fields(row)]
        marks = ", ".join("?" * len(names))
        self._db.execute(
            f"INSERT INTO {table} ({', '.join(names)}) VALUES ({marks})", astuple(row)
        )

    async def add(self, row) -> None:
        with self._db:
            self._insert(row)

    async def rows(self, table: str) -> list:
        kind = TABLES[table]
        columns = ", ".join(field.name for field in fields(kind))
        return [kind(*row) for row in self._db.execute(f"SELECT {columns} FROM {table}")]

    async def client(self, client_id):
        return self._one(Client, "id = ?", client_id)

    async def invite_valid(self, code_hash):
        return (
            self._one(Invite, "code_hash = ? AND expires > ?", code_hash, time.time()) is not None
        )

    async def admit(self, grant, invite_hash):
        with self._db:
            if self._one(Member, "telegram_id = ?", grant.telegram_id) is None:
                used = self._db.execute(
                    "DELETE FROM invites WHERE code_hash = ? AND expires > ?",
                    (invite_hash or "", time.time()),
                )
                if used.rowcount != 1:
                    raise NotInvited
                self._insert(Member(grant.telegram_id, time.time()))
            self._insert(grant)

    async def grant(self, grant_id):
        return self._one(Grant, "id = ?", grant_id)

    async def drop_grant(self, grant_id):
        with self._db:
            self._db.execute("DELETE FROM grants WHERE id = ?", (grant_id,))

    async def token(self, token_hash, kind):
        where = "token_hash = ? AND kind = ? AND expires > ?"
        return self._one(Token, where, token_hash, kind, time.time())

    async def take_token(self, token_hash, kind):
        with self._db:
            found = await self.token(token_hash, kind)
            if found is not None:
                self._db.execute("DELETE FROM tokens WHERE token_hash = ?", (token_hash,))
            return found

    async def expire_token(self, token_hash, at):
        with self._db:
            self._db.execute(
                "UPDATE tokens SET expires = ? WHERE token_hash = ? AND expires > ?",
                (at, token_hash, at),
            )

    async def purge(self):
        now = time.time()
        with self._db:
            self._db.execute("DELETE FROM invites WHERE expires <= ?", (now,))
            self._db.execute("DELETE FROM tokens WHERE expires <= ?", (now,))
            self._db.execute(
                "DELETE FROM grants WHERE id NOT IN (SELECT grant_id FROM tokens) AND created < ?",
                (now - 3600,),
            )
            self._db.execute(
                "DELETE FROM clients WHERE id NOT IN (SELECT client_id FROM grants) "
                "AND created < ?",
                (now - UNUSED_CLIENT_SECONDS,),
            )

    async def close(self):
        self._db.close()


def open_store(url: str) -> Store:
    scheme, _, rest = url.partition("://")
    if scheme == "sqlite" and rest:
        return SqliteStore(rest)
    raise SystemExit(f"Unsupported database '{scheme}'. Use sqlite:///absolute/path.db.")


async def copy_store(source: Store, target: Store) -> int:
    """Copy everything into an empty store; returns the number of records."""
    count = 0
    for table in TABLES:
        for row in await source.rows(table):
            await target.add(row)
            count += 1
    return count
