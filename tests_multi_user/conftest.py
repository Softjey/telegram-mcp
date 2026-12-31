"""The multi-user server over real HTTP, with Telegram replaced by a recorder.

Separate from tests/: runtime reads TELEGRAM_MULTI_USER when it is imported.
"""

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import socket
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

os.environ["TELEGRAM_MULTI_USER"] = "1"

import httpx  # noqa: E402
import pytest_asyncio  # noqa: E402
from sse_starlette.sse import AppStatus  # noqa: E402
import uvicorn  # noqa: E402
from telethon import errors  # noqa: E402

from telegram_mcp.multiuser import vault  # noqa: E402
from telegram_mcp.multiuser.app import Server  # noqa: E402
from telegram_mcp.multiuser.store import Invite, SqliteStore  # noqa: E402

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
# This flag is global: one test's server stopping would cut the streams of the next one.
AppStatus.disable_automatic_graceful_drain()

SECRET_HASH = {"sviat": "a" * 32, "oleh": "b" * 32}
API_ID = {"sviat": 111111, "oleh": 222222}
USER_ID = {"sviat": 1001, "oleh": 1002}


class FakeTelegram:
    """Knows who it is by API ID; records every use and answers nothing else."""

    everyone = []
    password = {}
    ended = set()

    def __init__(self, session, api_id, api_hash):
        self.name = next(n for n, i in API_ID.items() if i == api_id)
        assert api_hash == SECRET_HASH[self.name]
        assert session in ("", f"session-of-{self.name}")
        self.session = SimpleNamespace(save=lambda: f"session-of-{self.name}")
        self.connected = self.logged_out = False
        self.used = []
        FakeTelegram.everyone.append(self)

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return True

    async def log_out(self):
        self.logged_out = True

    async def get_me(self, *args, **kwargs):
        self.used.append("get_me")
        await asyncio.sleep(0.002)
        if self.name in self.ended:
            return None
        return SimpleNamespace(
            id=USER_ID[self.name],
            first_name=self.name,
            last_name=None,
            username=self.name,
            phone="1",
        )

    async def qr_login(self):
        async def wait():
            await asyncio.sleep(0.05)
            if self.name in self.password:
                raise errors.SessionPasswordNeededError(None)

        return SimpleNamespace(url="tg://login?token=abc", wait=wait)

    async def sign_in(self, password):
        if password != self.password[self.name]:
            raise errors.PasswordHashInvalidError(None)

    async def __call__(self, *args, **kwargs):
        self.used.append("call")
        raise RuntimeError("no network in tests")

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        async def method(*args, **kwargs):
            self.used.append(name)
            raise RuntimeError("no network in tests")

        return method


class Person:
    """An MCP client plus a browser, acting for one person."""

    def __init__(self, name, server, http):
        self.name, self.server, self.http = name, server, http
        self.verifier = secrets.token_urlsafe(48)
        self.tokens = None

    async def register(self, callback=CALLBACK):
        return await self.http.post(
            "/register",
            json={
                "client_name": "Claude",
                "redirect_uris": [callback],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )

    async def open_page(self):
        self.client_id = (await self.register()).json()["client_id"]
        digest = hashlib.sha256(self.verifier.encode()).digest()
        response = await self.http.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": CALLBACK,
                "state": "st-" + self.name,
                "code_challenge": base64.urlsafe_b64encode(digest).decode().rstrip("="),
                "code_challenge_method": "S256",
                "resource": self.server.url + "/mcp",
            },
        )
        assert response.status_code == 302, response.text
        self.page = urlparse(response.headers["location"]).path
        return await self.http.get(self.page)

    async def submit(self, origin=None, **data):
        return await self.http.post(
            self.page, json=data, headers={"origin": origin or self.server.url}
        )

    async def keys(self, mode="full", invite="", **changes):
        data = {
            "api_id": str(API_ID[self.name]),
            "api_hash": SECRET_HASH[self.name],
            "mode": mode,
            "invite": invite,
        }
        return await self.submit(**(data | changes))

    async def until(self, *states):
        for _ in range(200):
            shown = (await self.http.get(self.page + "/status")).json()
            if shown["state"] in states:
                return shown
            await asyncio.sleep(0.02)
        raise AssertionError(shown)

    async def redeem(self, redirect):
        query = parse_qs(urlparse(redirect).query)
        assert redirect.startswith(CALLBACK) and query["state"] == ["st-" + self.name]
        self.code = query["code"][0]
        return await self.token(
            grant_type="authorization_code",
            code=self.code,
            redirect_uri=CALLBACK,
            code_verifier=self.verifier,
        )

    async def token(self, **data):
        return await self.http.post("/token", data=data | {"client_id": self.client_id})

    async def connect(self, mode="full", invite=None):
        await self.open_page()
        response = await self.keys(mode, await self.server.invite() if invite is None else invite)
        assert response.status_code == 200, response.text
        shown = await self.until("done", "failed")
        assert shown["state"] == "done", shown
        response = await self.redeem(shown["redirect"])
        assert response.status_code == 200, response.text
        self.tokens = response.json()
        return self

    async def rpc(self, method, token=None, **params):
        response = await self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={
                "authorization": "Bearer " + (token or self.tokens["access_token"]),
                "accept": "application/json, text/event-stream",
                "mcp-protocol-version": "2025-06-18",
            },
        )
        if response.status_code != 200:
            return response
        found = re.search(r"^data: (\{.*)$", response.text, re.M)
        return json.loads(found.group(1) if found else response.text)["result"]

    async def tools(self):
        return {tool["name"]: tool for tool in (await self.rpc("tools/list"))["tools"]}

    async def call(self, tool, **arguments):
        result = await self.rpc("tools/call", name=tool, arguments=arguments)
        text = "\n".join(b.get("text", "") for b in result["content"])
        return SimpleNamespace(error=result.get("isError", False), text=text)


@pytest_asyncio.fixture
async def server(tmp_path):
    FakeTelegram.everyone, FakeTelegram.password, FakeTelegram.ended = [], {}, set()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    path = tmp_path / "state.db"
    built = Server(f"http://127.0.0.1:{port}", SqliteStore(str(path)), FakeTelegram)
    built.path = path

    async def invite(days=1):
        code = vault.new_token()
        await built.store.add(Invite(vault.fingerprint(code), time.time() + days * 86400))
        return code

    built.invite = invite
    web = uvicorn.Server(
        uvicorn.Config(built.app(), host="127.0.0.1", port=port, log_level="warning")
    )
    running = asyncio.create_task(web.serve())
    while not web.started:
        await asyncio.sleep(0.01)
    yield built
    web.should_exit = True
    await running
    await built.close()


@pytest_asyncio.fixture
async def person(server):
    opened = []

    def make(name):
        http = httpx.AsyncClient(base_url=server.url, timeout=30)
        opened.append(http)
        return Person(name, server, http)

    yield make
    for http in opened:
        await http.aclose()
