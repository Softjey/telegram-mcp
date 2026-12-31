"""The sign-in page: API keys, invite, access mode, then a Telegram QR code."""

from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import qrcode
import qrcode.image.svg
from mcp.server.auth.provider import AuthorizationParams, AuthorizeError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from telethon import errors

from telegram_mcp.multiuser import policy, vault
from telegram_mcp.multiuser.pool import telegram_client
from telegram_mcp.multiuser.store import NotInvited, Store

logger = logging.getLogger("telegram_mcp.multiuser")

LOGIN_SECONDS = 600
MAX_LOGINS = 200  # opened pages
MAX_CONNECTED = 20  # of them, talking to Telegram
MAX_PASSWORDS = 5
MAX_BODY = 4096
PAGE = (Path(__file__).parent / "connect.html").read_text(encoding="utf-8")


@dataclass
class Login:
    id: str
    client_id: str
    client_name: str
    params: AuthorizationParams
    started: float = field(default_factory=time.monotonic)
    cookie: Optional[str] = None
    state: str = "form"  # form, connecting, qr, password, done, failed
    message: str = ""
    qr: str = ""
    redirect: str = ""
    passwords: int = 0
    answer: Optional[asyncio.Future] = None
    task: Optional[asyncio.Task] = None

    def fail(self, message: str) -> None:
        self.state, self.message, self.qr = "failed", message, ""


def _svg(url: str) -> str:
    out = io.BytesIO()
    qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, border=2).save(out)
    text = out.getvalue().decode()
    return text[text.index("<svg") :]


class Logins:
    def __init__(
        self,
        public_url: str,
        store: Store,
        connect: Callable[[str, int, str], Any] = telegram_client,
    ):
        self._url = public_url
        self._store = store
        self._connect = connect
        self._logins: dict[str, Login] = {}
        self.grant: Any = None  # Provider.grant, set once the provider exists

    def start(self, client_id: str, name: Optional[str], params: AuthorizationParams) -> str:
        self.expire()
        if len(self._logins) >= MAX_LOGINS:
            raise AuthorizeError("temporarily_unavailable", "Too many sign-ins, try again later.")
        login = Login(secrets.token_urlsafe(32), client_id, name or "MCP", params)
        self._logins[login.id] = login
        return f"{self._url}/connect/{login.id}"

    def expire(self) -> None:
        limit = time.monotonic() - LOGIN_SECONDS
        for login in [x for x in self._logins.values() if x.started < limit]:
            del self._logins[login.id]
            if login.task is not None:
                login.task.cancel()

    async def close(self) -> None:
        tasks = [login.task for login in self._logins.values() if login.task]
        self._logins.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # -- HTTP ------------------------------------------------------------------------

    async def page(self, request: Request) -> Response:
        login = self._logins.get(request.path_params["id"])
        if login is None:
            return _html(
                "This link has expired. Start connecting again from your app.", status=404
            )
        # The first browser to open the link owns the sign-in; a copied link is useless.
        if login.cookie is None:
            login.cookie = secrets.token_urlsafe(32)
        elif not self._owns(request, login):
            return _html(
                "This sign-in is already open in another browser. Finish it there or start again.",
                status=403,
            )
        host = urlparse(str(login.params.redirect_uri)).hostname or ""
        response = _html(client=login.client_name[:80], host=host)
        response.set_cookie(
            "login",
            login.cookie,
            max_age=LOGIN_SECONDS,
            path=f"/connect/{login.id}",
            httponly=True,
            samesite="lax",
            secure=self._url.startswith("https://"),
        )
        return response

    def _owns(self, request: Request, login: Login) -> bool:
        given = request.cookies.get("login", "")
        return bool(login.cookie) and secrets.compare_digest(given.encode(), login.cookie.encode())

    async def status(self, request: Request) -> Response:
        login = self._logins.get(request.path_params["id"])
        if login is None or not self._owns(request, login):
            return _json(
                {
                    "state": "failed",
                    "message": "This sign-in has expired. Start again from your app.",
                },
                404,
            )
        return _json(self._public(login))

    @staticmethod
    def _public(login: Login) -> dict:
        shown = {"state": login.state, "message": login.message}
        if login.state == "qr":
            shown["qr"] = login.qr
        if login.state == "done":
            shown["redirect"] = login.redirect
        return shown

    async def submit(self, request: Request) -> Response:
        login = self._logins.get(request.path_params["id"])
        if login is None or not self._owns(request, login):
            return _json(
                {
                    "state": "failed",
                    "message": "This sign-in has expired. Start again from your app.",
                },
                404,
            )
        if request.headers.get("origin") != self._url:
            return _json({"message": "This request came from another site."}, 403)
        data = await _read(request)
        if data is None:
            return _json(
                {"message": "The form could not be read. Reload the page and try again."}, 400
            )

        if login.state == "password" and "password" in data:
            if login.answer is not None and not login.answer.done():
                login.state, login.message = "connecting", ""
                login.answer.set_result(data["password"])
            return _json(self._public(login))
        if login.state not in ("form", "failed"):
            return _json(self._public(login))

        problem = await self._check(data)
        if problem:
            return _json({"state": "form", "message": problem}, 400)
        login.state, login.message = "connecting", ""
        login.task = asyncio.create_task(self._run(login, data))
        return _json(self._public(login))

    async def _check(self, data: dict) -> str:
        api_id, api_hash = data.get("api_id", ""), data.get("api_hash", "").lower()
        if not (api_id.isascii() and api_id.isdigit() and 0 < int(api_id[:12]) < 2**31):
            return "API ID must be a number."
        if len(api_hash) != 32 or set(api_hash) - set("0123456789abcdef"):
            return "API hash must be 32 characters: digits and letters a to f."
        if data.get("mode") not in policy.MODES:
            return "Choose an access level."
        invite = data.get("invite", "")
        if invite and not await self._store.invite_valid(vault.fingerprint(invite)):
            return "This invite code is not valid or was already used."
        running = sum(x.task is not None and not x.task.done() for x in self._logins.values())
        if running >= MAX_CONNECTED:
            return "Too many people are signing in. Try again in a few minutes."
        return ""

    # -- Telegram --------------------------------------------------------------------

    async def _run(self, login: Login, data: dict) -> None:
        api_id, api_hash = int(data["api_id"]), data["api_hash"].lower()
        client = None
        saved = False
        try:
            client = self._connect("", api_id, api_hash)
            await client.connect()
            await self._scan(login, client)
            me = await client.get_me()
            login.redirect = await self.grant(
                login.client_id,
                login.params,
                me.id,
                data["mode"],
                {"session": client.session.save(), "api_id": api_id, "api_hash": api_hash},
                data.get("invite", ""),
            )
            saved = True
            login.state, login.qr = "done", ""
        except NotInvited:
            login.fail(
                "Your first connection needs an invite code from the person who runs this server."
            )
        except errors.ApiIdInvalidError:
            login.fail("Telegram rejected the API ID or API hash. Check both values.")
        except errors.FloodWaitError as e:
            login.fail(f"Telegram asks you to wait {e.seconds} seconds before trying again.")
        except _TooManyPasswords:
            login.fail("Too many wrong passwords. Enter your keys to start again.")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Only the type: messages can carry what the user typed.
            logger.warning("Sign-in failed: %s", type(e).__name__)
            login.fail("Could not connect to Telegram. Try again.")
        finally:
            if client is not None:
                await self._leave(client, saved)

    @staticmethod
    async def _leave(client, saved: bool) -> None:
        try:
            if not saved and client.is_connected() and await client.is_user_authorized():
                await client.log_out()  # leave no unused session on the account
            await client.disconnect()
        except Exception as e:
            logger.info("Closing a sign-in failed: %s", type(e).__name__)

    async def _scan(self, login: Login, client) -> None:
        try:
            code = await client.qr_login()
            while True:
                login.qr, login.state = _svg(code.url), "qr"
                try:
                    await code.wait()
                    return
                except asyncio.TimeoutError:
                    await code.recreate()
        except errors.SessionPasswordNeededError:
            await self._password(login, client)

    async def _password(self, login: Login, client) -> None:
        login.qr = ""
        while login.passwords < MAX_PASSWORDS:
            login.answer = asyncio.get_running_loop().create_future()
            login.state = "password"
            password = await login.answer
            login.passwords += 1
            try:
                await client.sign_in(password=password)
                return
            except errors.PasswordHashInvalidError:
                login.message = "Wrong password. Try again."
        raise _TooManyPasswords


async def _read(request: Request) -> Optional[dict[str, str]]:
    """The submitted fields, or None. Spaces matter only in the password."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return None
    try:
        fields = json.loads(body).items()
    except (ValueError, AttributeError):
        return None
    return {k: str(v) if k == "password" else str(v).strip() for k, v in fields}


class _TooManyPasswords(Exception):
    pass


_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def _json(data: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status, headers=_HEADERS)


def _html(
    notice: str = "", *, status: int = 200, client: str = "", host: str = ""
) -> HTMLResponse:
    """The sign-in page, or only a notice in its place."""
    nonce = secrets.token_urlsafe(16)
    values = {"NONCE": nonce, "NOTICE": notice, "CLIENT": client, "HOST": host}
    body = re.sub(r"{{(\w+)}}", lambda m: html.escape(values[m[1]], quote=True), PAGE)
    csp = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    )
    return HTMLResponse(body, status, headers=_HEADERS | {"Content-Security-Policy": csp})
