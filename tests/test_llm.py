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
