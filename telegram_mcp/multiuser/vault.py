"""Encryption of Telegram credentials with keys the server does not keep.

Every connection has a random data key. It is stored only wrapped by a key derived from
the bearer token, and tokens are stored only as hashes. The database therefore opens
nothing without a token, which lives in the user's MCP client.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


class VaultError(Exception):
    """The data does not open with this key."""


def new_token() -> str:
    return secrets.token_urlsafe(32)


def new_key() -> bytes:
    return AESGCM.generate_key(256)


def fingerprint(token: str) -> str:
    """What the database knows a token by. Tokens are random, so no salt is needed."""
    return hashlib.sha256(b"telegram-mcp/lookup/v1:" + token.encode()).hexdigest()


def _token_key(token: str) -> bytes:
    kdf = HKDF(hashes.SHA256(), 32, salt=None, info=b"telegram-mcp/wrap/v1")
    return kdf.derive(token.encode())


def _seal(key: bytes, data: bytes, bound_to: str) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, data, bound_to.encode())


def _open(key: bytes, box: bytes, bound_to: str) -> bytes:
    try:
        return AESGCM(key).decrypt(box[:12], box[12:], bound_to.encode())
    except (InvalidTag, ValueError) as e:
        raise VaultError("wrong key or damaged data") from e


def wrap(token: str, key: bytes, grant_id: str) -> bytes:
    return _seal(_token_key(token), key, "key:" + grant_id)


def unwrap(token: str, box: bytes, grant_id: str) -> bytes:
    return _open(_token_key(token), box, "key:" + grant_id)


def seal(key: bytes, secret: dict, grant_id: str) -> bytes:
    return _seal(key, json.dumps(secret, ensure_ascii=False).encode(), "secret:" + grant_id)


def unseal(key: bytes, box: bytes, grant_id: str) -> dict:
    return json.loads(_open(key, box, "secret:" + grant_id))
