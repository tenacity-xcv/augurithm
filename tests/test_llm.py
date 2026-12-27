import asyncio
from types import SimpleNamespace

from bot.llm import AnthropicLLM


def _message(content, stop_reason):
    usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_creation_input_tokens=0,
                            cache_read_input_tokens=0, server_tool_use=None, output_tokens_details=None)
    return SimpleNamespace(content=content, stop_reason=stop_reason, usage=usage)


def test_unrunnable_tool_calls_are_answered_and_the_turn_continues():
    llm = AnthropicLLM("test-key", max_parallel=2)
    seen = []
    replies = [
        _message(
            [
                {"type": "server_tool_use", "name": "web_search", "id": "s1", "input": {"query": "first query"}},
                {"type": "tool_use", "name": "something_else", "id": "tu_1", "input": {}},
            ],
            "tool_use",
        ),
        _message([{"type": "text", "text": "<report>done</report>"}], "end_turn"),
    ]

    async def fake_request(params, messages, timeout):
        seen.append(messages)
        return replies[len(seen) - 1]

    llm._request_with_retries = fake_request
    result = asyncio.run(llm.call(model="claude-sonnet-5-5", system="s", user="u", tools=[{"type": "x"}]))

    assert result.stop_reason == "end_turn"
    assert result.text == "<report>done</report>"
    assert result.search_queries == ["first query"]
    assert len(seen) == 2
    last = seen[1][-1]
    assert last["role"] == "user"
    assert last["content"][0]["type"] == "tool_result" and last["content"][0]["tool_use_id"] == "tu_1"
    assert seen[1][-2]["role"] == "assistant"
    # the answer names the wrong call and says how pages are opened: "not available" alone
    # made the model report that pages could not be read
    text = last["content"][0]["content"]
    assert "`something_else`" in text and "call `web_fetch` with the URL" in text
    assert "not available" not in text


def test_research_instructions_name_the_tools_as_the_api_does():
    from bot import prompts

    source = open(prompts.__file__, encoding="utf-8").read()
    assert "`web_fetch`" in source and "`web_search`" in source
    assert "the fetch tool" not in source  # the model called a tool named "fetch", which does not exist


def test_a_tool_stop_without_calls_to_answer_continues_like_a_pause():
    llm = AnthropicLLM("test-key", max_parallel=2)
    seen = []
    replies = [
        _message([{"type": "server_tool_use", "name": "web_search", "id": "s1", "input": {"query": "q"}}], "tool_use"),
        _message([{"type": "text", "text": "<report>done</report>"}], "end_turn"),
    ]

    async def fake_request(params, messages, timeout):
        seen.append(messages)
        return replies[len(seen) - 1]

    llm._request_with_retries = fake_request
    result = asyncio.run(llm.call(model="claude-sonnet-5-5", system="s", user="u", tools=[{"type": "x"}]))
    assert result.text == "<report>done</report>"
    assert seen[1][-1]["role"] == "assistant"


def test_page_fetches_bypass_the_cache_and_fall_back_to_the_first_tool_version():
    from bot.llm import web_tools

    search, fetch = web_tools(8, 3)
    assert search == {"type": "web_search_20250305", "name": "web_search", "max_uses": 8}
    assert fetch == {"type": "web_fetch_20260309", "name": "web_fetch", "max_uses": 3, "max_content_tokens": 6000,
                     "use_cache": False, "allowed_callers": ["direct"]}
    _, cached = web_tools(8, 3, fresh_pages=False)
    assert cached == {"type": "web_fetch_20250910", "name": "web_fetch", "max_uses": 3, "max_content_tokens": 6000}
    assert web_tools(0, 0) == []


def test_what_each_page_fetch_returned_is_recorded_without_its_content():
    llm = AnthropicLLM("test-key", max_parallel=2)
    page = "x" * 1234
    replies = [
        _message(
            [
                {"type": "server_tool_use", "name": "web_fetch", "id": "f1", "input": {"url": "https://example.org/data"}},
                {"type": "web_fetch_tool_result", "tool_use_id": "f1", "content": {
                    "type": "web_fetch_result", "url": "https://example.org/data", "retrieved_at": "2026-12-27T10:00:00Z",
                    "content": {"type": "document", "title": "Data",
                                "source": {"type": "text", "media_type": "text/plain", "data": page}}}},
                {"type": "server_tool_use", "name": "web_fetch", "id": "f2", "input": {"url": "https://example.org/made-up"}},
                {"type": "web_fetch_tool_result", "tool_use_id": "f2",
                 "content": {"type": "web_fetch_tool_result_error", "error_code": "url_not_in_prior_context"}},
                {"type": "text", "text": "<report>done</report>"},
            ],
            "end_turn",
        ),
    ]

    async def fake_request(params, messages, timeout):
        return replies[0]

    llm._request_with_retries = fake_request
    result = asyncio.run(llm.call(model="claude-sonnet-5-5", system="s", user="u", tools=[{"type": "x"}]))
    assert result.fetched_urls == ["https://example.org/data", "https://example.org/made-up"]
    assert result.fetches == [
        {"url": "https://example.org/data", "ok": True, "chars": 1234, "media_type": "text/plain",
         "retrieved_at": "2026-12-27T10:00:00Z"},
        {"url": "https://example.org/made-up", "ok": False, "error": "url_not_in_prior_context"},
    ]
    assert result.tool_errors == ["web_fetch:url_not_in_prior_context"]
    assert page not in str(result.fetches)


def test_a_fetch_result_of_unknown_shape_does_not_count_as_a_page_that_was_read():
    from bot.llm import fetch_outcome

    calls = {"f1": "https://example.org/a"}
    odd = {"type": "web_fetch_tool_result", "tool_use_id": "f1", "content": {"type": "something_new"}}
    assert fetch_outcome(odd, calls) == {"url": "https://example.org/a", "ok": False, "error": "unknown_shape"}
    empty = {"type": "web_fetch_tool_result", "tool_use_id": "f1", "content": []}
    assert fetch_outcome(empty, calls) == {"url": "https://example.org/a", "ok": False, "error": "empty_result"}
    # the documented result without a text source (e.g. a file) is still a page that came back
    bare = {"type": "web_fetch_tool_result", "tool_use_id": "f1",
            "content": {"type": "web_fetch_result", "url": "https://example.org/a", "retrieved_at": "2026-12-27T10:00:00Z"}}
    assert fetch_outcome(bare, calls) == {"url": "https://example.org/a", "ok": True, "retrieved_at": "2026-12-27T10:00:00Z"}


def test_only_a_request_rejected_before_its_first_step_counts_as_rejected():
    import pytest

    from bot.llm import LLMError, LLMRequestRejected

    # the first request is turned down: nothing was spent, the caller may change the request
    llm = AnthropicLLM("test-key", max_parallel=2)
    spent = []
    llm._on_spend = spent.append

    async def rejected(params, messages, timeout):
        raise LLMRequestRejected("bad request: tools.1: unknown tool type")

    llm._request_with_retries = rejected
    with pytest.raises(LLMRequestRejected):
        asyncio.run(llm.call(model="claude-sonnet-5-5", system="s", user="u", tools=[{"type": "x"}]))
    assert spent == []

    # the turn was paused and its continuation is turned down: the first step was paid for,
    # so this is a failed call like any other, not a request the API does not take
    llm = AnthropicLLM("test-key", max_parallel=2)
    llm._on_spend = spent.append
    steps = []

    async def breaks_on_the_way(params, messages, timeout):
        steps.append(len(messages))
        if len(steps) == 1:
            return _message([{"type": "text", "text": "searching"}], "pause_turn")
        raise LLMRequestRejected("bad request: messages.1: unexpected block")

    llm._request_with_retries = breaks_on_the_way
    with pytest.raises(LLMError) as caught:
        asyncio.run(llm.call(model="claude-sonnet-5-5", system="s", user="u", tools=[{"type": "x"}]))
    assert type(caught.value) is LLMError and str(caught.value).startswith("bad request")
    assert len(steps) == 2 and len(spent) == 1
