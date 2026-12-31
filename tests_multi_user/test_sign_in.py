"""Sign-in, tokens, invites and what is left in the database."""

import asyncio
import time

import pytest
from conftest import SECRET_HASH, FakeTelegram, Person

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
