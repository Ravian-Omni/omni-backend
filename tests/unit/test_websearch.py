"""The Anthropic web search tool (OpenAI-run personas) and the optional-key MCP server."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from src.agent_runtime.tools import websearch
from src.mcp_client import client as mcp_client


def _response(stop_reason, *blocks):
    return NS(stop_reason=stop_reason, content=list(blocks))


def _results(*urls):
    return NS(type="web_search_tool_result", content=[NS(type="web_search_result", title="A page", url=u) for u in urls])


def _fake_client(monkeypatch, responses, calls):
    async def create(**kwargs):
        calls.append(kwargs)
        return responses[len(calls) - 1]

    monkeypatch.setattr(websearch.settings, "ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(websearch.anthropic, "AsyncAnthropic", lambda **_: NS(messages=NS(create=create)))


def test_search_returns_text_and_sources_once_each(monkeypatch):
    calls = []
    _fake_client(monkeypatch, [_response("end_turn", _results("https://a.example", "https://b.example"),
                                         _results("https://a.example"), NS(type="text", text="Found it."))], calls)
    out = asyncio.run(websearch.search("q", allowed_domains=["a.example"]))
    assert out.startswith("Found it.")
    assert out.count("https://a.example") == 1 and "https://b.example" in out
    tool = calls[0]["tools"][0]
    assert tool["type"] == "web_search_20260318" and tool["allowed_domains"] == ["a.example"] and "blocked_domains" not in tool


def test_paused_search_is_resumed_and_keeps_earlier_sources(monkeypatch):
    calls = []
    paused = _response("pause_turn", _results("https://first.example"))
    _fake_client(monkeypatch, [paused, _response("end_turn", NS(type="text", text="Done."))], calls)
    out = asyncio.run(websearch.search("q"))
    assert len(calls) == 2 and calls[1]["messages"][-1] == {"role": "assistant", "content": paused.content}
    assert "Done." in out and "https://first.example" in out


def test_the_only_search_is_made_directly_not_from_code_that_may_waste_it(monkeypatch):
    calls = []
    _fake_client(monkeypatch, [_response("end_turn", NS(type="text", text="acme.com"))] * 2, calls)
    asyncio.run(websearch.search("q", max_searches=1))
    asyncio.run(websearch.search("q"))
    assert [c["tools"][0].get("allowed_callers") for c in calls] == [["direct"], None]


def test_error_result_block_is_not_read_as_sources(monkeypatch):
    calls = []
    failed = NS(type="web_search_tool_result", content=NS(type="web_search_tool_result_error", error_code="max_uses_exceeded"))
    _fake_client(monkeypatch, [_response("end_turn", failed, NS(type="text", text="No luck."))], calls)
    assert asyncio.run(websearch.search("q")) == "No luck."


@pytest.mark.parametrize("kwargs,key,match", [
    ({"query": " "}, "k", "query is required"),
    ({"query": "q"}, "", "ANTHROPIC_API_KEY"),
    ({"query": "q", "allowed_domains": ["a"], "blocked_domains": ["b"]}, "k", "not both"),
])
def test_bad_requests_never_reach_the_api(monkeypatch, kwargs, key, match):
    monkeypatch.setattr(websearch.settings, "ANTHROPIC_API_KEY", key)
    monkeypatch.setattr(websearch.anthropic, "AsyncAnthropic", lambda **_: pytest.fail("called the API"))
    with pytest.raises(websearch.SearchError, match=match):
        asyncio.run(websearch.search(**kwargs))


def test_refusal_is_an_error(monkeypatch):
    _fake_client(monkeypatch, [_response("refusal")], [])
    with pytest.raises(websearch.SearchError, match="declined"):
        asyncio.run(websearch.search("q"))


def test_optional_key_server_connects_without_a_key_and_sends_it_when_set(monkeypatch):
    opts = {"auth": "api_key", "header": "X-API-Key", "key_optional": True}
    monkeypatch.setattr(mcp_client, "options", lambda s: opts)
    monkeypatch.setattr(mcp_client, "auth_type", lambda s: "api_key")
    monkeypatch.setattr(mcp_client, "auth_header_name", lambda s: "X-API-Key")
    token = {"value": None}

    async def get_token(server):
        return token["value"]

    monkeypatch.setattr(mcp_client, "get_access_token", get_token)
    assert asyncio.run(mcp_client.is_connected("keenable")) is True
    assert asyncio.run(mcp_client.auth_headers("keenable")) == {}
    token["value"] = "kn_123"
    assert asyncio.run(mcp_client.auth_headers("keenable")) == {"X-API-Key": "kn_123"}
    opts.pop("key_optional")
    token["value"] = None
    assert asyncio.run(mcp_client.is_connected("keenable")) is False
    with pytest.raises(PermissionError):
        asyncio.run(mcp_client.auth_headers("keenable"))
