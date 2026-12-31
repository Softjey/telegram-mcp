"""One person's request must never reach another person's account, files or cache."""

import asyncio

import pytest
from conftest import FakeTelegram

from telegram_mcp import identity, runtime, transcription
from telegram_mcp.multiuser import policy
from telegram_mcp.tools import messages

pytestmark = pytest.mark.asyncio


def client_of(name):
    return [c for c in FakeTelegram.everyone if c.name == name][-1]


def _sample(name, schema, definitions):
    """A plausible argument, so tools get past validation to their Telegram calls."""
    if "$ref" in schema:
        schema = definitions[schema["$ref"].rsplit("/", 1)[-1]]
    for key in ("anyOf", "oneOf"):
        if key in schema:
            return _sample(name, schema[key][0], definitions)
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "array":
        return [_sample(name, schema.get("items", {}), definitions)]
    if kind == "object":
        return {}
    if kind == "string":
        return "someone" if "id" in name or "user" in name else "text"
    return {"integer": 777, "number": 1.0, "boolean": True}.get(kind, 777)


def arguments_for(tool):
    schema = tool["inputSchema"]
    return {
        name: _sample(name, schema["properties"][name], schema.get("$defs", {}))
        for name in schema.get("required", [])
    }


async def test_interleaved_requests_see_their_own_account(server, person):
    sviat, oleh = await person("sviat").connect(), await person("oleh").connect()
    answers = await asyncio.gather(
        *((sviat if i % 2 else oleh).call("list_accounts") for i in range(60))
    )
    for i, answer in enumerate(answers):
        mine, other = ("sviat", "oleh") if i % 2 else ("oleh", "sviat")
        assert mine in answer.text and other not in answer.text


async def test_no_tool_reaches_the_other_account(server, person):
    sviat, oleh = await person("sviat").connect(), await person("oleh").connect()
    await sviat.call("list_accounts")
    await oleh.call("list_accounts")
    victim, own = client_of("sviat"), client_of("oleh")
    victim.used.clear()
    reached = 0
    tools = await oleh.tools()
    assert len(tools) > 150

    async def attack(tool):
        nonlocal reached
        arguments = arguments_for(tool)
        if "account" in arguments:
            arguments["account"] = "tg1002"
        before = len(own.used)
        await oleh.call(tool["name"], **arguments)
        reached += len(own.used) > before
        if "account" in tool["inputSchema"]["properties"]:
            answer = await oleh.call(tool["name"], **(arguments | {"account": "tg1001"}))
            assert "tg1001: " not in answer.text and "@sviat" not in answer.text

    for tool in tools.values():
        await attack(tool)
        assert victim.used == [], tool["name"]
    # The sweep means something only if the calls got as far as a Telegram client.
    print(f"{reached} of {len(tools)} tools reached the caller's own account")
    assert reached > len(tools) * 0.6


async def test_every_exposed_tool_goes_through_the_account_decorator(server):
    for tool in runtime.mcp._tool_manager.list_tools():
        if tool.name in policy.UNAVAILABLE or tool.name == "list_accounts":
            continue
        assert "account" in tool.parameters["properties"], tool.name


async def test_without_identity_there_is_no_account(server):
    assert len(runtime.clients) == 0
    with pytest.raises(ValueError):
        runtime.get_client()
    with pytest.raises(PermissionError):
        transcription.cache_dir()
    with pytest.raises(PermissionError):
        await runtime._get_effective_allowed_roots(None)
    with pytest.raises(PermissionError):
        messages._topic_titles.get(1)


async def test_files_transcripts_and_titles_are_separate(server, person):
    sviat, oleh = await person("sviat").connect(), await person("oleh").connect()
    async with server.pool.signed_in(sviat.tokens["access_token"]):
        transcription.save_transcript(5, 7, "tinyasr", "таємниця")
        assert transcription.get_cached_transcript(5, 7)["text"] == "таємниця"
        messages._topic_titles[5] = {1: "таємна тема"}
        (root,) = await runtime._get_effective_allowed_roots(None)
        (root / "note.txt").write_text("таємний файл")
        secret_file = root / "note.txt"
    async with server.pool.signed_in(oleh.tokens["access_token"]):
        assert transcription.get_cached_transcript(5, 7) is None
        assert messages._topic_titles.get(5) is None
        (root,) = await runtime._get_effective_allowed_roots(None)
        assert list(root.iterdir()) == []
    for path in (str(secret_file), "../../" + "/".join(secret_file.parts[-3:])):
        answer = await oleh.call("send_file", chat_id=1, file_path=path)
        assert "таємний" not in answer.text and client_of("oleh").used.count("send_file") == 0


async def test_an_idle_connection_leaves_nothing_behind(server, person):
    sviat = await person("sviat").connect()
    async with server.pool.signed_in(sviat.tokens["access_token"]) as who:
        messages._topic_titles[5] = {1: "x"}
        home, client = who.files.parent, who.client
    server.pool._idle = 0
    assert await server.pool.close_idle() == 1
    assert not client.connected and not home.exists() and len(server.pool) == 0
    assert "tg1001" not in messages._topic_titles._spaces
    assert "sviat" in (await sviat.call("list_accounts")).text  # and comes back by itself


async def test_a_connection_in_use_is_not_closed(server, person):
    sviat = await person("sviat").connect()
    server.pool._idle = 0
    async with server.pool.signed_in(sviat.tokens["access_token"]) as who:
        assert await server.pool.close_idle() == 0
        assert who.client.connected


async def test_draft_access_cannot_send(server, person):
    sviat = await person("sviat").connect(mode="drafts")
    tools = await sviat.tools()
    assert {"get_messages", "view_video", "transcribe_voice", "save_draft"} <= set(tools)
    assert not {"send_message", "delete_messages_bulk", "send_file"} & set(tools)
    for tool in tools.values():
        assert tool["annotations"].get("readOnlyHint") or tool["name"] in policy.DRAFT_TOOLS
    answer = await sviat.call("send_message", chat_id=1, message="hi")
    assert answer.error and "not available" in answer.text
    assert client_of("sviat").used == ["get_me"]


async def test_process_wide_tools_are_gone(server, person):
    sviat = await person("sviat").connect()
    assert not policy.UNAVAILABLE & set(await sviat.tools())
    for name in policy.UNAVAILABLE:
        assert (await sviat.call(name)).error
    assert not hasattr(runtime.mcp, "_telegram_events")
    assert not isinstance(identity.current(), identity.Identity)
