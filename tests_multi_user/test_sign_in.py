"""Sign-in, tokens, invites and what is left in the database."""

import asyncio
import base64
import html
import inspect
import json
import re
import time
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from conftest import SECRET_HASH, FakeTelegram, Person

from telegram_mcp.multiuser import logins, pages
from telegram_mcp.multiuser.store import TABLES, SqliteStore, copy_store

pytestmark = pytest.mark.asyncio


async def test_mcp_needs_a_token(server, person):
    someone = person("sviat")
    response = await someone.rpc("tools/list", token="wrong")
    assert response.status_code == 401
    assert "oauth-protected-resource" in response.headers["www-authenticate"]
    metadata = (await someone.http.get("/.well-known/oauth-protected-resource/mcp")).json()
    assert metadata["resource"] == server.url + "/mcp"
    assert (await someone.http.get("/.well-known/oauth-authorization-server")).status_code == 200


async def test_the_database_alone_opens_nothing(server, person):
    sviat = await person("sviat").connect()
    raw = b"".join(p.read_bytes() for p in server.path.parent.glob("state.db*"))
    for secret in (
        SECRET_HASH["sviat"],
        "session-of-sviat",
        sviat.code,
        sviat.tokens["access_token"],
        sviat.tokens["refresh_token"],
    ):
        assert secret.encode() not in raw


async def test_an_invite_admits_one_person(server, person):
    invite = await server.invite()
    await person("sviat").connect(invite=invite)
    oleh = person("oleh")
    await oleh.open_page()
    assert "not valid" in (await oleh.keys(invite=invite)).json()["message"]
    assert (await oleh.keys()).status_code == 200
    assert "invite code" in (await oleh.until("failed"))["message"]
    await asyncio.sleep(0.05)
    assert FakeTelegram.everyone[-1].logged_out  # no orphan session on the account
    await person("sviat").connect(invite="")  # members return without one


async def test_two_step_password(server, person):
    FakeTelegram.password["sviat"] = "пароль "
    sviat = person("sviat")
    await sviat.open_page()
    await sviat.keys(invite=await server.invite())
    await sviat.until("password")
    await sviat.submit(password="no")
    await asyncio.sleep(0.1)
    assert (await sviat.until("password"))["message"] == "Wrong password. Try again."
    await sviat.submit(password="пароль ")
    assert (await sviat.until("done"))["redirect"]


async def test_a_code_works_once(server, person):
    sviat = await person("sviat").connect()
    again = await sviat.redeem(
        "https://claude.ai/api/mcp/auth_callback?state=st-sviat&code=" + sviat.code
    )
    assert again.status_code == 400


async def test_refresh_rotates_and_survives_a_lost_reply(server, person):
    sviat = await person("sviat").connect()
    old = sviat.tokens["refresh_token"]
    first = await sviat.token(grant_type="refresh_token", refresh_token=old)
    retry = await sviat.token(grant_type="refresh_token", refresh_token=old)
    for response in (first, retry):
        sviat.tokens = response.json()
        assert "sviat" in (await sviat.call("list_accounts")).text
    server.store._db.execute(
        "UPDATE tokens SET expires = ? WHERE expires < ?", (1, time.time() + 300)
    )
    assert (await sviat.token(grant_type="refresh_token", refresh_token=old)).status_code == 400


async def test_revoking_disconnects(server, person):
    sviat = await person("sviat").connect()
    await sviat.call("list_accounts")
    await sviat.http.post(
        "/revoke",
        data={
            "token": sviat.tokens["refresh_token"],
            "client_id": sviat.client_id,
            "client_secret": "",
        },
    )
    assert (await sviat.rpc("tools/list")).status_code == 401
    assert len(server.pool) == 0 and await server.store.rows("grants") == []


async def test_a_session_ended_in_telegram_is_forgotten(server, person):
    sviat = await person("sviat").connect()
    FakeTelegram.ended.add("sviat")
    answer = await sviat.call("list_accounts")
    assert answer.error and "reconnect" in answer.text
    assert (await sviat.rpc("tools/list")).status_code == 401


async def test_codes_go_only_to_known_apps(server, person):
    someone = person("sviat")
    for uri in (
        "https://evil.example/cb",
        "https://claude.ai.evil.example/cb",
        "https://claude.ai:8443/cb",
        "http://claude.ai/cb",
        "https://user@evil.example/claude.ai",
        "https://chatgpt.com/share/x",
        "https://chatgpt.com/connector/oauth/../../share/x",
        "https://vscode.dev/redirect?url=https://evil.example",
        "cursor://evil/oauth/callback",
        "https://oauth-redirect.googleusercontent.com/r/some-other-project",
        "https://oauth-redirect.googleusercontent.com.evil.example/r/user_bound_custom-mcp-1",
        "https://grok.com/share/x",
    ):
        assert (await someone.register(uri)).status_code == 400, uri
    assert (await someone.register("http://localhost:5123/callback")).status_code == 201


async def test_a_sign_in_belongs_to_one_browser(server, person):
    sviat, thief = person("sviat"), person("oleh")
    page = await sviat.open_page()
    assert "script-src 'nonce-" in page.headers["content-security-policy"]
    thief.page = sviat.page
    assert (await thief.http.get(sviat.page)).status_code == 403
    assert (await thief.http.get(sviat.page + "/status")).status_code == 404
    assert (await thief.keys()).status_code == 404
    response = await sviat.submit(origin="https://evil.example", api_id="1")
    assert response.status_code == 403


async def test_bad_keys_are_refused_before_telegram(server, person):
    sviat = person("sviat")
    await sviat.open_page()
    for changes in ({"api_id": "x"}, {"api_hash": "short"}, {"mode": "admin"}):
        assert (await sviat.keys(**changes)).status_code == 400
    assert FakeTelegram.everyone == []


async def test_the_store_can_be_copied(server, person, tmp_path):
    sviat = await person("sviat").connect()
    copy = SqliteStore(str(tmp_path / "copy.db"))
    assert await copy_store(server.store, copy) == 1 + 1 + 1 + 2
    for table in TABLES:
        assert await copy.rows(table) == await server.store.rows(table)
    server.pool._store = copy
    async with server.pool.signed_in(sviat.tokens["access_token"]) as who:
        assert who.label == "tg1001"
    await copy.close()
    assert isinstance(sviat, Person)


async def test_supported_apps_can_register(server, person):
    someone = person("sviat")
    for uri in (
        "https://chatgpt.com/connector/oauth/Abc_1-2",
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "https://vscode.dev/redirect",
        "http://127.0.0.1:33418/",
        "cursor://anysphere.cursor-mcp/oauth/callback",
        "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-52daa21e",
        "https://oauth-redirect.googleusercontent.com/a/user_bound_custom-mcp-1-up_railway_app",
        "https://grok.com/connectors-oauth-exchange-code/",
    ):
        assert (await someone.register(uri)).status_code == 201, uri


async def test_an_unknown_address_is_unusable_beside_a_known_one(server, person):
    http = person("sviat").http
    uris = ["http://localhost:8787/callback", "https://evil.example/cb"]
    body = {"redirect_uris": uris, "token_endpoint_auth_method": "none"}
    client = (await http.post("/register", json=body)).json()["client_id"]
    params = {
        "response_type": "code",
        "client_id": client,
        "code_challenge": "x" * 43,
        "code_challenge_method": "S256",
    }
    good, bad = [
        await http.get("/authorize", params=params | {"redirect_uri": uri}) for uri in uris
    ]
    assert "/connect/" in good.headers["location"]
    assert bad.status_code == 400 and "location" not in bad.headers


async def test_home_page_links_carry_the_address(server, person):
    page = await person("sviat").http.get("/")
    assert page.status_code == 200 and "{{" not in page.text
    links = [html.unescape(x) for x in re.findall(r'class="pill" href="([^"]+)"', page.text)]
    claude, cursor, vscode = [parse_qs(urlparse(link).query) for link in links]
    url = server.url + "/mcp"
    assert claude["connectorUrl"] == [url]
    assert json.loads(base64.b64decode(cursor["config"][0])) == {"url": url}
    config = unquote(vscode["url"][0].removeprefix("vscode:mcp/install?"))
    assert json.loads(config) == {"name": "telegram", "type": "http", "url": url}


async def test_every_text_is_translated():
    texts = pages._TEXTS["uk"]
    for page in pages._PAGES.values():
        for text in re.findall(r"\[\[(.+?)\]\]", page):
            assert text in texts, text
            assert re.findall(r"{{\w+}}", text) == re.findall(r"{{\w+}}", texts[text])
    source = inspect.getsource(logins.Logins)
    for text in re.findall(r'"([A-Z][^"]+\.)"', source):
        if "try again later" not in text:
            assert pages.translate(re.sub(r"{.*?}", "30", text), "uk") != text, text


async def test_language_choice(server, person):
    http = person("sviat").http
    assert 'lang="en"' in (await http.get("/")).text
    uk = await http.get("/", headers={"accept-language": "uk-UA,uk;q=0.9,en;q=0.8"})
    assert '<html lang="uk">' in uk.text and "[[" not in uk.text and "{{" not in uk.text
    assert '<html lang="uk">' in (await http.get("/?lang=uk")).text
    http.cookies.set("lang", "uk")
    assert '<html lang="uk">' in (await http.get("/connect/none")).text
    assert "Час на вхід" in (await http.get("/connect/none/status")).json()["message"]


async def test_icon(server, person):
    http = person("sviat").http
    for path, start in (("/favicon.ico", b"\0\0\1\0"), ("/icon.png", b"\x89PNG")):
        icon = await http.get(path)
        assert icon.status_code == 200 and icon.content.startswith(start)
