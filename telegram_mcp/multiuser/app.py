"""Assemble and run the multi-user server."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Any, Callable, Optional
from urllib.parse import urlparse

os.environ["TELEGRAM_MULTI_USER"] = "1"  # before runtime is imported

from mcp.server.auth.middleware.auth_context import get_access_token  # noqa: E402
from mcp.server.auth.provider import ProviderTokenVerifier  # noqa: E402
from mcp.server.auth.settings import (  # noqa: E402
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from mcp.types import (  # noqa: E402
    CallToolRequest,
    CallToolResult,
    Icon,
    ListToolsRequest,
    ServerResult,
    TextContent,
)
from starlette.responses import PlainTextResponse  # noqa: E402
from telethon.errors import RPCError  # noqa: E402

import telegram_mcp.tools  # noqa: E402,F401 - registers the tools
from telegram_mcp import identity  # noqa: E402
from telegram_mcp.multiuser import pages, policy  # noqa: E402
from telegram_mcp.multiuser.logins import Logins  # noqa: E402
from telegram_mcp.multiuser.oauth import Provider  # noqa: E402
from telegram_mcp.multiuser.pool import Busy, SessionPool, SignedOut, telegram_client  # noqa: E402
from telegram_mcp.multiuser.store import Store, open_store  # noqa: E402
from telegram_mcp.runtime import clients, mcp  # noqa: E402
from telegram_mcp.transcription import validate_transcription_config  # noqa: E402
from telegram_mcp.transport import create_streamable_http_app  # noqa: E402

logger = logging.getLogger("telegram_mcp.multiuser")

DEFAULT_DATABASE = "sqlite:///data/telegram-mcp.db"
SWEEP_SECONDS = 30


def _refusal(text: str) -> ServerResult:
    return ServerResult(
        CallToolResult(content=[TextContent(type="text", text=text)], isError=True)
    )


class Server:
    """``connect`` makes a Telegram client; tests pass a fake one."""

    def __init__(
        self,
        public_url: str,
        store: Store,
        connect: Callable[[str, int, str], Any] = telegram_client,
        idle_seconds: float = 300.0,
        max_live: int = 40,
        redirect_hosts: Optional[set[str]] = None,
    ):
        if not isinstance(clients, identity.RequestAccounts):
            raise RuntimeError("telegram_mcp was imported before multi-user mode was enabled.")
        self.url = public_url.rstrip("/")
        self.store = store
        self.pool = SessionPool(store, idle_seconds, max_live, connect)
        self.logins = Logins(self.url, store, connect)
        self.provider = Provider(store, self.pool, self.logins, redirect_hosts)
        self.logins.grant = self.provider.grant
        self._guard_tools()
        self._configure_http()

    def _guard_tools(self) -> None:
        handlers = mcp._mcp_server.request_handlers
        # Reuse the original handlers if a server was assembled before (tests).
        plain = mcp.__dict__.setdefault("_unguarded_handlers", dict(handlers))
        list_tools, call_tool = plain[ListToolsRequest], plain[CallToolRequest]
        tools = {tool.name: tool for tool in mcp._tool_manager.list_tools()}

        async def guarded_list(request):
            result = await list_tools(request)
            mode = await self._mode()
            result.root.tools = [t for t in result.root.tools if policy.allowed(t, mode)]
            return result

        async def guarded_call(request):
            token = get_access_token()
            if token is None:
                return _refusal("Not signed in.")
            tool = tools.get(request.params.name)
            try:
                async with self.pool.signed_in(token.token) as who:
                    if tool is None or not policy.allowed(tool, who.mode):
                        return _refusal(
                            f"'{request.params.name}' is not available with the access the user "
                            "chose. They can reconnect and pick full access."
                        )
                    return await call_tool(request)
            except SignedOut:
                return _refusal("The Telegram session has ended. Ask the user to reconnect.")
            except Busy:
                return _refusal("The server is busy. Try again in a minute.")
            except (OSError, TimeoutError, RPCError):
                return _refusal("Could not reach Telegram. Try again.")

        handlers[ListToolsRequest] = guarded_list
        handlers[CallToolRequest] = guarded_call

    async def _mode(self) -> str:
        token = get_access_token()
        grant = token and token.subject and await self.store.grant(token.subject)
        return grant.mode if grant else ""

    def _configure_http(self) -> None:
        host = urlparse(self.url).netloc
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=[host], allowed_origins=[self.url]
        )
        mcp.settings.auth = AuthSettings(
            issuer_url=self.url,
            resource_server_url=f"{self.url}/mcp",
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
            validate_token_resource=False,  # this server issues every token it accepts
        )
        mcp._auth_server_provider = self.provider
        mcp._token_verifier = ProviderTokenVerifier(self.provider)
        mcp._session_manager = None
        mcp._custom_starlette_routes.clear()
        path = "/connect/{id}"
        mcp.custom_route(path, ["GET"])(self.logins.page)
        mcp.custom_route(path, ["POST"])(self.logins.submit)
        mcp.custom_route(path + "/status", ["GET"])(self.logins.status)
        mcp.custom_route("/health", ["GET"])(_health)
        mcp.custom_route("/", ["GET"])(self._home)
        for path in pages.ICON_PATHS:
            mcp.custom_route(path, ["GET"])(pages.icon)
        mcp._mcp_server.website_url = self.url
        mcp._mcp_server.icons = [
            Icon(src=f"{self.url}/icon.png", mimeType="image/png", sizes=["256x256"])
        ]

    async def _home(self, request):
        return pages.home(request, f"{self.url}/mcp")

    def app(self):
        return create_streamable_http_app(mcp)

    async def sweep(self) -> None:
        """Close what is idle and forget what has expired."""
        rounds = 0
        while True:
            try:
                if rounds % 120 == 0:
                    await self.store.purge()
                self.logins.expire()
                await self.pool.close_idle()
            except Exception:
                logger.exception("Cleanup failed")
            rounds += 1
            await asyncio.sleep(SWEEP_SECONDS)

    async def close(self) -> None:
        await self.logins.close()
        await self.pool.close()
        await self.store.close()


async def _health(_request):
    return PlainTextResponse("ok")


def public_url() -> str:
    url = os.getenv("PUBLIC_URL", "").strip()
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if not url and domain:
        url = f"https://{domain}"
    parts = urlparse(url)
    local = parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1"}
    if not parts.hostname or not (parts.scheme == "https" or local) or parts.path not in ("", "/"):
        raise SystemExit("Set PUBLIC_URL to the server's address, e.g. https://tg.example.com.")
    return url


async def serve() -> None:
    import uvicorn

    validate_transcription_config()
    hosts = {h.strip() for h in os.getenv("OAUTH_REDIRECT_HOSTS", "").split(",") if h.strip()}
    server = Server(
        public_url(),
        open_store(os.getenv("DATABASE_URL", DEFAULT_DATABASE)),
        idle_seconds=float(os.getenv("SESSION_IDLE_SECONDS", "300")),
        max_live=int(os.getenv("MAX_ACTIVE_SESSIONS", "40")),
        redirect_hosts=hosts or None,
    )
    config = uvicorn.Config(
        server.app(),
        host=os.getenv("MCP_HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8765")),
        log_level="warning",
        access_log=False,  # sign-in links are secrets
        server_header=False,
    )
    sweeper = asyncio.create_task(server.sweep())
    print(f"Telegram MCP for several users: {server.url}/mcp", file=sys.stderr)
    try:
        await uvicorn.Server(config).serve()
    finally:
        sweeper.cancel()
        await server.close()
