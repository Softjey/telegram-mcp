"""Who the running request belongs to when one server hosts several people.

With TELEGRAM_MULTI_USER=1 the server has no accounts of its own. Each tool call runs
inside :func:`signed_in`, and ``runtime.clients`` is a :class:`RequestAccounts`: a view
that holds only the caller's account. Outside a signed-in request it is empty, so code
that forgets to establish an identity finds no account instead of somebody else's.
"""

from __future__ import annotations

import os
import weakref
from collections.abc import MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional


@dataclass(frozen=True)
class Identity:
    """One person's connection: their account, their files, what they allowed."""

    label: str
    client: Any
    mode: str
    files: Path  # tools may read and write here
    cache: Path  # server-private: transcripts


_CURRENT: ContextVar[Optional[Identity]] = ContextVar("telegram_mcp_identity", default=None)


def multi_user() -> bool:
    return os.getenv("TELEGRAM_MULTI_USER", "").strip().lower() in {"1", "true", "yes", "on"}


def current() -> Optional[Identity]:
    return _CURRENT.get()


def require() -> Identity:
    identity = _CURRENT.get()
    if identity is None:
        raise PermissionError("No signed-in Telegram user for this request.")
    return identity


@contextmanager
def signed_in(identity: Identity) -> Iterator[Identity]:
    token = _CURRENT.set(identity)
    try:
        yield identity
    finally:
        _CURRENT.reset(token)


class RequestAccounts(MutableMapping):
    """``label -> TelegramClient`` for the current request only."""

    def _own(self) -> dict[str, Any]:
        identity = _CURRENT.get()
        return {} if identity is None else {identity.label: identity.client}

    def __getitem__(self, label):
        return self._own()[label]

    def __iter__(self):
        return iter(self._own())

    def __len__(self):
        return len(self._own())

    def __setitem__(self, label, client):
        raise TypeError("Accounts come from the signed-in request in multi-user mode.")

    def __delitem__(self, label):
        raise TypeError("Accounts come from the signed-in request in multi-user mode.")


class PerAccountDict(MutableMapping):
    """A module-level cache that never mixes accounts.

    Chat and message IDs of private chats repeat between accounts, so a cache keyed by
    them alone would answer one person with another person's data. In single-user mode
    there is one shared namespace and this is an ordinary dict.
    """

    _all: "weakref.WeakSet[PerAccountDict]" = weakref.WeakSet()

    def __init__(self):
        self._spaces: dict[Optional[str], dict] = {}
        PerAccountDict._all.add(self)

    __hash__ = object.__hash__

    def _space(self) -> dict:
        label = require().label if multi_user() else None
        return self._spaces.setdefault(label, {})

    def __getitem__(self, key):
        return self._space()[key]

    def __setitem__(self, key, value):
        self._space()[key] = value

    def __delitem__(self, key):
        del self._space()[key]

    def __iter__(self):
        return iter(self._space())

    def __len__(self):
        return len(self._space())

    @classmethod
    def forget(cls, label: str) -> None:
        """Drop everything cached for an account whose connection was closed."""
        for cache in list(cls._all):
            cache._spaces.pop(label, None)
