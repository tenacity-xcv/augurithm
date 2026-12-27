"""Thin wrapper around the Anthropic Messages API: one place for retries, cost
accounting, server tools (web search / web fetch) and error classification."""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass, field
from typing import Any, Callable

from .pricing import Usage, cost_usd

logger = logging.getLogger(__name__)

WEB_SEARCH_TOOL = "web_search_20250305"
# A page fetch answers from the provider's cache unless told otherwise, and that copy can be
# weeks old: up to 2026-12-27 about one research report in five said that a page it had
# opened was an old copy (weather pages of late October in mid-December, price histories that
# ended weeks earlier). `use_cache` exists from this tool version on. The first version stays
# as the fallback, should the API not take the newer one.
WEB_FETCH_TOOL = "web_fetch_20260309"
WEB_FETCH_TOOL_CACHED = "web_fetch_20250910"
# The most text of one page that a fetch hands to the model, in tokens. Measured 2026-12-27:
# a page of prose reaches the limit at about 24,000 characters, a page of figures at about 8,500.
MAX_FETCH_TOKENS = 6000
MAX_PAUSE_CONTINUATIONS = 4
MAX_TRANSIENT_RETRIES = 3


class LLMError(Exception):
    """A call failed in a way that retrying the same call will not fix."""


class LLMRequestRejected(LLMError):
    """The API turned the request down as it stands (400), before any step of it ran."""


class LLMTransientError(LLMError):
    """A call failed for a temporary reason even after retries."""


class LLMRefusal(LLMError):
    """The model declined to answer."""


class LLMTruncated(LLMError):
    """The answer hit max_tokens before it was complete."""


class ProviderBlockedError(LLMError):
    """The provider rejects all calls: credit used up, spend limit, or invalid key."""

    def __init__(self, message: str, kind: str, usage_limit: bool = False):
        super().__init__(message)
        self.kind = kind  # "credit" or "auth"
        # True if the provider named a usage (spend) limit of the account, not used-up credit
        self.usage_limit = usage_limit


@dataclass
class LLMResult:
    text: str
    stop_reason: str
    model: str
    usage: Usage
    usd: float
    search_queries: list[str] = field(default_factory=list)
    fetched_urls: list[str] = field(default_factory=list)
    sources: list[dict[str, str]] = field(default_factory=list)
    tool_errors: list[str] = field(default_factory=list)
    # one entry per page fetch that came back: address, whether it worked, size, age of the copy
    fetches: list[dict[str, Any]] = field(default_factory=list)
    fetch_calls: dict[str, str] = field(default_factory=dict)  # id of a fetch call -> its address


SpendCallback = Callable[[dict[str, Any]], None]


def usage_from_message(message: Any) -> Usage:
    u = getattr(message, "usage", None)
    if u is None:
        return Usage()
    server = getattr(u, "server_tool_use", None)
    details = getattr(u, "output_tokens_details", None)
    return Usage(
        input_tokens=int(getattr(u, "input_tokens", 0) or 0),
        output_tokens=int(getattr(u, "output_tokens", 0) or 0),
        cache_write_tokens=int(getattr(u, "cache_creation_input_tokens", 0) or 0),
        cache_read_tokens=int(getattr(u, "cache_read_input_tokens", 0) or 0),
        web_searches=int(getattr(server, "web_search_requests", 0) or 0) if server else 0,
        web_fetches=int(getattr(server, "web_fetch_requests", 0) or 0) if server else 0,
        thinking_tokens=int(getattr(details, "thinking_tokens", 0) or 0) if details else 0,
    )


def _block_get(block: Any, name: str, default: Any = None) -> Any:
    if isinstance(block, dict):
        return block.get(name, default)
    return getattr(block, name, default)


def _block_summary(content: list[Any]) -> str:
    """Types and tool names of the response blocks, without any of their content."""
    parts = []
    for block in content:
        btype = str(_block_get(block, "type"))
        name = _block_get(block, "name")
        parts.append(f"{btype}:{name}" if name else btype)
    return ",".join(parts)[:600]


def digest_blocks(content: list[Any], result: LLMResult) -> str:
    """Collect text, search queries, fetched URLs and sources from response blocks."""
    texts: list[str] = []
    for block in content or []:
        btype = _block_get(block, "type")
        if btype == "text":
            texts.append(_block_get(block, "text", "") or "")
        elif btype == "server_tool_use":
            name = _block_get(block, "name")
            tool_input = _block_get(block, "input", {}) or {}
            if name == "web_search" and tool_input.get("query"):
                result.search_queries.append(str(tool_input["query"]))
            elif name == "web_fetch" and tool_input.get("url"):
                result.fetched_urls.append(str(tool_input["url"]))
                call_id = _block_get(block, "id")
                if call_id:
                    result.fetch_calls[str(call_id)] = str(tool_input["url"])
        elif btype == "web_search_tool_result":
            inner = _block_get(block, "content")
            if isinstance(inner, list):
                for item in inner:
                    url = _block_get(item, "url")
                    if url:
                        result.sources.append(
                            {
                                "url": str(url),
                                "title": str(_block_get(item, "title", "") or ""),
                                "age": str(_block_get(item, "page_age", "") or ""),
                            }
                        )
            elif inner is not None:
                code = _block_get(inner, "error_code")
                if code:
                    result.tool_errors.append(f"web_search:{code}")
        elif btype == "web_fetch_tool_result":
            outcome = fetch_outcome(block, result.fetch_calls)
            if outcome.get("error"):
                result.tool_errors.append(f"web_fetch:{outcome['error']}")
            result.fetches.append(outcome)
    return "".join(texts)


def fetch_outcome(block: Any, calls: dict[str, str]) -> dict[str, Any]:
    """What one page fetch returned: the address, whether it worked, how much text came back
    and when the copy was retrieved. Nothing of the page itself is kept."""
    inner = _block_get(block, "content")
    if isinstance(inner, list):  # not the documented shape: keep the fact that something came
        inner = inner[0] if inner else None
    url = calls.get(str(_block_get(block, "tool_use_id") or "")) or (_block_get(inner, "url") if inner is not None else None)
    out: dict[str, Any] = {"url": str(url) if url else None, "ok": False}
    if inner is None:
        out["error"] = "empty_result"
        return out
    code = _block_get(inner, "error_code")
    if code:
        out["error"] = str(code)
        return out
    document = _block_get(inner, "content")
    if document is None and _block_get(inner, "type") != "web_fetch_result":
        # neither a page nor an error code: not counted as a page that was read
        out["error"] = "unknown_shape"
        return out
    out["ok"] = True
    source = _block_get(document, "source") if document is not None else None
    if source is not None:
        data = _block_get(source, "data")
        if isinstance(data, str):
            out["chars"] = len(data)
        media = _block_get(source, "media_type")
        if media:
            out["media_type"] = str(media)
    retrieved = _block_get(inner, "retrieved_at")
    if retrieved:
        out["retrieved_at"] = str(retrieved)
    return out


def wrong_tool_reply(name: str) -> str:
    """What the model is told when it calls a tool that does not exist. Until 2026-12-20 the
    reply read "This tool is not available here", after a call of `fetch` (the research
    instructions spoke of "the fetch tool"); the model then often reported that pages
    could not be opened, although `web_fetch` was there."""
    return (
        f"There is no tool named `{name}`. Opening pages works: call `web_fetch` with the URL of the page. "
        "The only tools are `web_search` and `web_fetch`. Go on with them, then write the report."
    )


def web_tools(
    max_searches: int, max_fetches: int, max_fetch_tokens: int = MAX_FETCH_TOKENS, *, fresh_pages: bool = True
) -> list[dict[str, Any]]:
    """The search and the page fetch as the API runs them. With `fresh_pages` a page is read as
    it is now instead of from the provider's cache; without it the first version of the tool is
    used, which every model and every API version takes."""
    tools: list[dict[str, Any]] = []
    if max_searches > 0:
        tools.append({"type": WEB_SEARCH_TOOL, "name": "web_search", "max_uses": int(max_searches)})
    if max_fetches > 0:
        fetch: dict[str, Any] = {
            "type": WEB_FETCH_TOOL if fresh_pages else WEB_FETCH_TOOL_CACHED,
            "name": "web_fetch",
            "max_uses": int(max_fetches),
            "max_content_tokens": int(max_fetch_tokens),
        }
        if fresh_pages:
            fetch["use_cache"] = False
            # The model calls the tool itself, as before. Left to its default, this version of
            # the tool is called from code that the model writes, which is another way of working.
            fetch["allowed_callers"] = ["direct"]
        tools.append(fetch)
    return tools


class AnthropicLLM:
    """Real client. `on_spend` is called once per API request with the ledger entry."""

    def __init__(
        self,
        api_key: str,
        *,
        max_parallel: int = 5,
        on_spend: SpendCallback | None = None,
    ):
        import anthropic  # imported here so tests can run without network or key

        self._anthropic = anthropic
        self._client = anthropic.AsyncAnthropic(api_key=api_key, max_retries=3, timeout=600.0)
        self._sem = asyncio.Semaphore(max_parallel)
        self._on_spend = on_spend

    async def call(
        self,
        *,
        model: str,
        system: str,
        user: str,
        effort: str | None = None,
        thinking: bool = True,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 16000,
        cache_user_prompt: bool = False,
        json_schema: dict[str, Any] | None = None,
        timeout: float = 420.0,
        meta: dict[str, Any] | None = None,
    ) -> LLMResult:
        block: dict[str, Any] = {"type": "text", "text": user}
        if cache_user_prompt:
            block["cache_control"] = {"type": "ephemeral"}
        messages: list[dict[str, Any]] = [{"role": "user", "content": [block]}]

        params: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "system": system}
        if thinking:
            params["thinking"] = {"type": "adaptive"}
        output_config: dict[str, Any] = {}
        if effort:
            output_config["effort"] = effort
        if json_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": json_schema}
        if output_config:
            params["output_config"] = output_config
        if tools:
            params["tools"] = tools

        result = LLMResult(text="", stop_reason="", model=model, usage=Usage(), usd=0.0)
        texts: list[str] = []
        for step in range(MAX_PAUSE_CONTINUATIONS + 1):
            try:
                message = await self._request_with_retries(params, messages, timeout)
            except LLMRequestRejected as exc:
                if step:
                    # an earlier step of this call went through (and was paid for): the
                    # request as such is fine, the turn broke on the way
                    raise LLMError(str(exc)) from exc
                raise
            usage = usage_from_message(message)
            usd = cost_usd(model, usage)
            result.usage.add(usage)
            result.usd += usd
            if self._on_spend is not None:
                entry = dict(meta or {})
                entry.update({"model": model, "usage": usage.as_dict(), "usd": round(usd, 6)})
                self._on_spend(entry)
            texts.append(digest_blocks(list(message.content or []), result))
            result.stop_reason = str(message.stop_reason or "")
            if result.stop_reason == "pause_turn":
                # A long server-tool turn was paused: send the assistant turn back unchanged.
                messages = messages + [{"role": "assistant", "content": message.content}]
                continue
            if result.stop_reason == "tool_use":
                # The model asked for something the API does not run by itself. Answer every
                # such call so the turn (and any web search waiting in the same group) goes on.
                pending = [b for b in (message.content or []) if _block_get(b, "type") == "tool_use"]
                logger.warning(
                    "%s stopped for tool calls: %s; blocks: %s",
                    model,
                    sorted({str(_block_get(b, "name")) for b in pending}),
                    _block_summary(message.content or []),
                )
                if not pending:
                    # nothing for us to answer: let the API go on with the same turn, as after a pause
                    messages = messages + [{"role": "assistant", "content": message.content}]
                    continue
                answers = [
                    {
                        "type": "tool_result",
                        "tool_use_id": _block_get(b, "id"),
                        "content": wrong_tool_reply(str(_block_get(b, "name") or "")),
                        "is_error": True,
                    }
                    for b in pending
                ]
                messages = messages + [
                    {"role": "assistant", "content": message.content},
                    {"role": "user", "content": answers},
                ]
                continue
            break

        result.text = "".join(texts)
        if result.stop_reason == "refusal":
            raise LLMRefusal(f"{model} refused")
        if result.stop_reason == "max_tokens":
            raise LLMTruncated(f"{model} hit max_tokens")
        if result.stop_reason == "pause_turn":
            raise LLMTransientError(f"{model} still paused after {MAX_PAUSE_CONTINUATIONS} continuations")
        if result.stop_reason == "tool_use":
            raise LLMTransientError(f"{model} kept asking for tools that are not available")
        return result

    async def _request_with_retries(self, params: dict[str, Any], messages: list[dict[str, Any]], timeout: float) -> Any:
        anthropic = self._anthropic
        last_exc: Exception | None = None
        for attempt in range(MAX_TRANSIENT_RETRIES + 1):
            try:
                async with self._sem:
                    return await asyncio.wait_for(self._stream_once(params, messages), timeout=timeout)
            except anthropic.AuthenticationError as exc:
                raise ProviderBlockedError("API key rejected (401)", "auth") from exc
            except anthropic.PermissionDeniedError as exc:
                raise ProviderBlockedError("API key lacks permission (403)", "auth") from exc
            except anthropic.RateLimitError as exc:
                if _error_code(exc) == "enforced_spend_limit_reached":
                    raise ProviderBlockedError(
                        f"provider spend limit reached: {_provider_words(exc)}", "credit", usage_limit=True
                    ) from exc
                last_exc = exc
            except anthropic.BadRequestError as exc:
                text = _error_text(exc).lower()
                if any(k in text for k in ("credit balance", "usage limits", "billing")):
                    raise ProviderBlockedError(
                        f"provider reports used-up credit or a usage limit: {_provider_words(exc)}",
                        "credit",
                        usage_limit="usage limit" in text,
                    ) from exc
                raise LLMRequestRejected(f"bad request: {_error_text(exc)[:300]}") from exc
            except anthropic.APIStatusError as exc:
                if exc.status_code == 402:
                    raise ProviderBlockedError(
                        f"provider reports a billing problem (402): {_provider_words(exc)}", "credit"
                    ) from exc
                if exc.status_code >= 500 or exc.status_code in (408, 409):
                    last_exc = exc
                else:
                    raise LLMError(f"API error {exc.status_code}: {_error_text(exc)[:300]}") from exc
            except (anthropic.APIConnectionError, asyncio.TimeoutError, TimeoutError) as exc:
                last_exc = exc
            except (TypeError, ValueError, KeyError, AttributeError):
                raise  # programming error: fail fast instead of retrying
            except Exception as exc:  # noqa: BLE001 - e.g. a connection dropped mid-stream
                last_exc = exc
            if attempt < MAX_TRANSIENT_RETRIES:
                delay = min(60.0, 4.0 * (2**attempt)) + random.uniform(0, 2)
                logger.info("transient API problem (%s), retry in %.0fs", type(last_exc).__name__, delay)
                await asyncio.sleep(delay)
        raise LLMTransientError(f"API still failing after retries: {type(last_exc).__name__}") from last_exc

    async def _stream_once(self, params: dict[str, Any], messages: list[dict[str, Any]]) -> Any:
        # Streaming keeps the connection alive during long thinking / search turns.
        async with self._client.messages.stream(messages=messages, **params) as stream:
            return await stream.get_final_message()


def _error_code(exc: Any) -> str | None:
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        details = err.get("details") if isinstance(err, dict) else None
        if isinstance(details, dict):
            return details.get("error_code")
    return None


def _provider_words(exc: Any) -> str:
    """The provider's own error message on one line. It describes the state of the
    account (credit, limits), never a forecast, and tells credit and limits apart."""
    return " ".join(_error_text(exc).split())[:240]


def _error_text(exc: Any) -> str:
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
    return str(getattr(exc, "message", "") or exc)
