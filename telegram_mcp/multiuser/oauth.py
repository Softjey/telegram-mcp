"""OAuth 2.1 for MCP clients. The SDK runs the protocol; this decides and stores."""

from __future__ import annotations

import json
import re
import secrets
import time
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from telegram_mcp.multiuser import vault
from telegram_mcp.multiuser.pool import SessionPool
from telegram_mcp.multiuser.store import Client, Grant, Store, Token

CODE_SECONDS = 120
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 180 * 86400
# A client whose connection broke while refreshing retries with the old token.
REFRESH_GRACE_SECONDS = 120
MAX_CLIENT_BYTES = 8192

DEFAULT_REDIRECT_HOSTS = frozenset({"claude.ai", "claude.com"})
# Hosts that also serve other things are limited to their OAuth callbacks.
REDIRECTS = (
    "cursor://anysphere.cursor-mcp/oauth/callback",
    "https://www.cursor.com/agents/mcp/oauth/callback",
    "https://vscode.dev/redirect",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://grok.com/connectors-oauth-exchange-code",
    "https://grok.com/connectors-oauth-exchange-code/",
)
REDIRECT_PATTERNS = (
    re.compile(r"https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]+"),
    # Google's relay serves every Google project: only Gemini's own MCP connections may use it.
    re.compile(
        r"https://oauth-redirect\.googleusercontent\.com/[ra]/user_bound_custom-mcp-[A-Za-z0-9_-]+"
    ),
)
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class Provider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, store: Store, pool: SessionPool, logins, redirect_hosts=None):
        self._store = store
        self._pool = pool
        self._logins = logins
        self._hosts = frozenset(redirect_hosts or DEFAULT_REDIRECT_HOSTS)

    # -- clients ---------------------------------------------------------------------

    def _redirect_allowed(self, uri) -> bool:
        """Codes go only to known apps: a stranger's site must not receive one."""
        if str(uri) in REDIRECTS or any(p.fullmatch(str(uri)) for p in REDIRECT_PATTERNS):
            return True
        url = urlparse(str(uri))
        if url.scheme == "http":
            return url.hostname in LOOPBACK
        return url.scheme == "https" and url.port in (None, 443) and url.hostname in self._hosts

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # Apps list several addresses; keep the known ones, the others stay unusable.
        client_info.redirect_uris = [
            uri for uri in client_info.redirect_uris or [] if self._redirect_allowed(uri)
        ]
        if not client_info.redirect_uris:
            raise RegistrationError(
                "invalid_redirect_uri", "This server does not work with that application."
            )
        data = client_info.model_dump_json(exclude_none=True)
        if len(data) > MAX_CLIENT_BYTES:
            raise RegistrationError("invalid_client_metadata", "Too much metadata.")
        await self._store.add(Client(client_info.client_id, data, time.time()))

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        found = await self._store.client(client_id)
        return found and OAuthClientInformationFull.model_validate_json(found.data)

    # -- authorization ---------------------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if not self._redirect_allowed(params.redirect_uri):
            raise AuthorizeError("unauthorized_client", "Unknown application.")
        return self._logins.start(client.client_id, client.client_name, params)

    async def grant(
        self,
        client_id: str,
        params: AuthorizationParams,
        telegram_id: int,
        mode: str,
        secret: dict,
        invite: str,
    ) -> str:
        """Save a finished Telegram login; returns where to send the browser.

        Raises NotInvited when the person may not use this server.
        """
        grant_id = secrets.token_hex(16)
        key = vault.new_key()
        await self._store.admit(
            Grant(
                id=grant_id,
                telegram_id=telegram_id,
                client_id=client_id,
                mode=mode,
                secret=vault.seal(key, secret, grant_id),
                created=time.time(),
            ),
            vault.fingerprint(invite) if invite else None,
        )
        data = params.model_dump(
            mode="json", include={"code_challenge", "redirect_uri_provided_explicitly"}
        )
        data |= {"redirect_uri": str(params.redirect_uri), "resource": params.resource}
        code = await self._issue("code", grant_id, client_id, key, CODE_SECONDS, data)
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        found = await self._find(authorization_code, "code", client.client_id)
        if found is None:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=[],
            expires_at=found.expires,
            client_id=found.client_id,
            **json.loads(found.data),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        code = authorization_code.code
        found = await self._store.take_token(vault.fingerprint(code), "code")
        if found is None or found.client_id != client.client_id:
            raise TokenError("invalid_grant", "The code was already used or has expired.")
        return await self._tokens(found, code)

    # -- tokens ----------------------------------------------------------------------

    async def _issue(
        self, kind: str, grant_id: str, client_id: str, key: bytes, seconds: float, data: dict
    ) -> str:
        token = vault.new_token()
        await self._store.add(
            Token(
                token_hash=vault.fingerprint(token),
                kind=kind,
                grant_id=grant_id,
                client_id=client_id,
                key=vault.wrap(token, key, grant_id),
                data=json.dumps(data, ensure_ascii=False),
                expires=time.time() + seconds,
            )
        )
        return token

    async def _tokens(self, found: Token, token: str) -> OAuthToken:
        key = vault.unwrap(token, found.key, found.grant_id)
        data = {"resource": json.loads(found.data).get("resource")}
        owner = (found.grant_id, found.client_id, key)
        return OAuthToken(
            access_token=await self._issue("access", *owner, ACCESS_SECONDS, data),
            refresh_token=await self._issue("refresh", *owner, REFRESH_SECONDS, data),
            expires_in=ACCESS_SECONDS,
        )

    async def _find(self, token: str, kind: str, client_id: str | None = None) -> Token | None:
        found = await self._store.token(vault.fingerprint(token), kind)
        if found is None or (client_id is not None and found.client_id != client_id):
            return None
        return found

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        found = await self._find(refresh_token, "refresh", client.client_id)
        if found is None:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=found.client_id,
            scopes=[],
            expires_at=int(found.expires),
            resource=json.loads(found.data).get("resource"),
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        found = await self._find(refresh_token.token, "refresh", client.client_id)
        if found is None:
            raise TokenError("invalid_grant", "The refresh token has expired.")
        tokens = await self._tokens(found, refresh_token.token)
        await self._store.expire_token(found.token_hash, time.time() + REFRESH_GRACE_SECONDS)
        return tokens

    async def load_access_token(self, token: str) -> AccessToken | None:
        found = await self._find(token, "access")
        if found is None:
            return None
        return AccessToken(
            token=token,
            client_id=found.client_id,
            scopes=[],
            expires_at=int(found.expires),
            resource=json.loads(found.data).get("resource"),
            subject=found.grant_id,
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        kind = "access" if isinstance(token, AccessToken) else "refresh"
        found = await self._find(token.token, kind)
        if found is not None:
            await self._pool.drop(found.grant_id)
            await self._store.drop_grant(found.grant_id)
