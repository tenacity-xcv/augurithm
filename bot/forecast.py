"""Research and forecasting for one question: prompts, model calls, parsing."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import parsing, prompts
from .config import Config, ForecasterSpec, ResearchSpec
from .llm import (
    LLMError,
    LLMRefusal,
    LLMRequestRejected,
    LLMResult,
    LLMTransientError,
    LLMTruncated,
    ProviderBlockedError,
    web_tools,
)
from .numeric import NumericError, percentiles_to_cdf
from .questions import Q
from .state import trace_without_message

logger = logging.getLogger(__name__)

MAX_TEXT_FIELD = 12000  # characters of background / criteria passed to the models
MIN_REPORT_CHARS = 200


@dataclass
class Research:
    ok: bool
    report: str = ""
    model: str = ""
    usd: float = 0.0
    seconds: float = 0.0
    queries: list[str] = field(default_factory=list)
    fetched: list[str] = field(default_factory=list)
    n_sources: int = 0
    error: str | None = None
    # what each page fetch returned (address, ok or error code, size, time of retrieval)
    fetches: list[dict[str, Any]] = field(default_factory=list)
    # False if the API did not take the fetch that bypasses the cache and the first version ran
    fresh_pages: bool | None = None


@dataclass
class Run:
    model: str
    effort: str
    ok: bool
    value: Any = None  # float | dict[str, float] | list[float] (CDF)
    declared: dict[str, float] | None = None  # numeric: percentile -> value as stated
    rationale: str = ""
    parse_path: str = ""
    repaired: bool = False
    error: str | None = None
    usd: float = 0.0
    seconds: float = 0.0


# --------------------------------------------------------------------------- prompts
def _clip(text: str | None, limit: int = MAX_TEXT_FIELD) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[... shortened ...]"


def _fmt_time(dt: datetime | None) -> str:
    if dt is None:
        return "unknown"
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _fmt_bound(q: Q, value: float | None) -> str:
    if value is None:
        return "?"
    if q.qtype == "date":
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d")
    return f"{value:g}"


def question_block(q: Q, now: datetime) -> str:
    lines = [
        f"Today is {now.astimezone(timezone.utc).strftime('%Y-%m-%d')} (now: {_fmt_time(now)}).",
        "",
        f"QUESTION: {q.title}",
    ]
    if q.group_label:
        lines.append(f"THIS FORECAST IS ABOUT THE SUB-QUESTION / OPTION: {q.group_label}")
    kind = {
        "binary": "binary (Yes / No)",
        "multiple_choice": "multiple choice",
        "numeric": "numeric (a probability distribution over a number)",
        "discrete": "numeric with discrete outcomes (a probability distribution)",
        "date": "date (a probability distribution over a date)",
    }.get(q.qtype, q.qtype)
    lines.append(f"TYPE: {kind}")
    if q.options:
        lines.append("OPTIONS: " + " | ".join(q.options))
    lines.append(
        f"QUESTION OPENED: {_fmt_time(q.open_time)}   FORECASTS CLOSE: {_fmt_time(q.close_time)}   "
        f"SCHEDULED RESOLUTION: {_fmt_time(q.scheduled_resolve_time)}"
    )
    if q.is_continuous:
        lines.append(_bounds_text(q))
    lines += [
        "",
        "BACKGROUND:",
        _clip(q.background) or "(none given)",
        "",
        "RESOLUTION CRITERIA:",
        _clip(q.resolution_criteria) or "(none given)",
        "",
        "FINE PRINT:",
        _clip(q.fine_print) or "(none)",
    ]
    return "\n".join(lines)


def _bounds_text(q: Q) -> str:
    lo = q.nominal_lower_bound if q.nominal_lower_bound is not None else q.lower_bound
    hi = q.nominal_upper_bound if q.nominal_upper_bound is not None else q.upper_bound
    unit = f" {q.unit}" if q.unit and q.qtype != "date" else ""
    parts = []
    if q.qtype != "date":
        parts.append(f"UNIT: {q.unit or 'not stated (infer it from the question)'}")
    if q.open_lower_bound:
        parts.append(f"The question creator expects the answer is probably not below {_fmt_bound(q, lo)}{unit} (lower values are possible).")
    else:
        parts.append(f"The answer cannot be below {_fmt_bound(q, lo)}{unit}.")
    if q.open_upper_bound:
        parts.append(f"The question creator expects the answer is probably not above {_fmt_bound(q, hi)}{unit} (higher values are possible).")
    else:
        parts.append(f"The answer cannot be above {_fmt_bound(q, hi)}{unit}.")
    if q.qtype == "discrete" and q.cdf_size:
        n = q.cdf_size - 1
        step = (float(q.upper_bound) - float(q.lower_bound)) / n
        parts.append(f"Outcomes are discrete: {n} possible values in steps of {step:g}.")
    return "RANGE: " + " ".join(parts)


def task_block(q: Q) -> str:
    if q.qtype == "binary":
        return prompts.BINARY_TASK
    if q.qtype == "multiple_choice":
        option_lines = "\n".join(f"{opt}: NN%" for opt in (q.options or []))
        return prompts.MULTIPLE_CHOICE_TASK.format(option_lines=option_lines)
    if q.qtype == "date":
        lines = "\n".join(f"Percentile {p:g}: YYYY-MM-DD" for p in prompts.NUMERIC_PERCENTILES)
        return prompts.DATE_TASK.format(percentile_lines=lines)
    lines = "\n".join(f"Percentile {p:g}: XX" for p in prompts.NUMERIC_PERCENTILES)
    unit_text = q.unit or "not stated: infer it from the question and the range given above"
    return prompts.NUMERIC_TASK.format(unit_text=unit_text, percentile_lines=lines)


def forecast_user_prompt(q: Q, report: str, now: datetime) -> str:
    return (
        question_block(q, now)
        + "\n\nRESEARCH REPORT (from your assistant, gathered minutes ago):\n"
        + (report.strip() or "(no research available)")
        + "\n\n"
        + task_block(q)
    )


# -------------------------------------------------------------------------- research
_REPORT_RE = re.compile(r"<report>(.*?)</report>", re.DOTALL | re.IGNORECASE)


def extract_report(text: str) -> str:
    matches = _REPORT_RE.findall(text or "")
    if matches:
        return max(matches, key=len).strip()
    opened = re.search(r"<report>", text or "", re.IGNORECASE)
    if opened:
        return text[opened.end():].strip()  # closing tag missing
    return (text or "").strip()


def search_budget_line(spec: ResearchSpec) -> str:
    return f"SEARCH BUDGET: up to {spec.max_searches} web searches and {spec.max_fetches} page fetches."


async def run_research(llm: Any, cfg: Config, q: Q, spec: ResearchSpec, now: datetime, meta: dict[str, Any]) -> Research:
    """One research pass with web search. Falls back to the cheapest model once."""
    attempts = [spec]
    if spec.model != "haiku":
        attempts.append(ResearchSpec("haiku", max(3, spec.max_searches // 2), min(2, spec.max_fetches), "medium"))
    last_error = "unknown"
    total_usd = 0.0
    started = time.monotonic()
    retried_without_search = False
    # each attempt reads pages fresh (past the provider's cache) unless the API has turned
    # down exactly that request
    queue = [(attempt, True) for attempt in attempts]
    while queue:
        attempt, fresh_pages = queue.pop(0)
        model = cfg.model_id(attempt.model)
        try:
            result: LLMResult = await llm.call(
                model=model,
                system=prompts.RESEARCH_SYSTEM,
                user=question_block(q, now) + "\n\n" + search_budget_line(attempt),
                effort=attempt.effort,
                tools=web_tools(attempt.max_searches, attempt.max_fetches, fresh_pages=fresh_pages),
                # With caching switched on, the API caches the search results between the
                # steps of one research turn instead of charging them in full at every step.
                cache_user_prompt=True,
                max_tokens=24000,
                timeout=cfg.research_timeout_seconds,
                meta={**meta, "stage": "research"},
            )
        except ProviderBlockedError:
            raise
        except (LLMTransientError, LLMRefusal, LLMTruncated, LLMError) as exc:
            last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
            logger.warning("research with %s failed: %s: %s", attempt.model, type(exc).__name__, str(exc)[:300])
            if fresh_pages and isinstance(exc, LLMRequestRejected):
                # The API turned the request down as it stands, before anything was spent. The
                # one part of it that is not as old as the bot is the page fetch that bypasses
                # the cache: go on with the first version of that tool rather than without
                # research.
                queue.insert(0, (attempt, False))
                logger.warning("research: the request was rejected; trying again with the cached page fetch")
            continue
        total_usd += result.usd
        report = extract_report(result.text)
        if len(report) < MIN_REPORT_CHARS:
            last_error = f"report too short ({len(report)} chars)"
            logger.warning(
                "research with %s gave no usable report: %d chars, %d searches, stop reason %s",
                attempt.model, len(report), len(result.search_queries), result.stop_reason,
            )
            if q.tournament in ("probe", "test"):
                logger.warning("unusable report text (practice question): %s", " ".join(result.text.split())[:400])
            if not result.search_queries and not retried_without_search:
                # the model answered without searching (cheap failure): give the same model one more try
                retried_without_search = True
                queue.insert(0, (attempt, fresh_pages))
            continue
        return Research(
            ok=True,
            report=report,
            model=model,
            usd=total_usd,
            seconds=time.monotonic() - started,
            queries=result.search_queries,
            fetched=result.fetched_urls,
            n_sources=len(result.sources),
            fetches=result.fetches,
            fresh_pages=fresh_pages,
        )
    return Research(ok=False, usd=total_usd, seconds=time.monotonic() - started, error=last_error)


# -------------------------------------------------------------------------- parsing
def _schema(q: Q) -> dict[str, Any]:
    if q.qtype == "binary":
        props = {"found": {"type": "boolean"}, "probability_percent": {"type": "number"}}
        required = ["found", "probability_percent"]
    elif q.qtype == "multiple_choice":
        props = {
            "found": {"type": "boolean"},
            "options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "probability_percent": {"type": "number"}},
                    "required": ["name", "probability_percent"],
                    "additionalProperties": False,
                },
            },
        }
        required = ["found", "options"]
    else:
        value_type = {"type": "string"} if q.qtype == "date" else {"type": "number"}
        props = {
            "found": {"type": "boolean"},
            "percentiles": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"percentile": {"type": "number"}, "value": value_type},
                    "required": ["percentile", "value"],
                    "additionalProperties": False,
                },
            },
        }
        required = ["found", "percentiles"]
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def _parser_instruction(q: Q) -> str:
    if q.qtype == "binary":
        return "Extract the final probability that the question resolves Yes, in percent (0-100)."
    if q.qtype == "multiple_choice":
        return (
            "Extract the final probability for each option, in percent. Use exactly these option names: "
            + json.dumps(q.options or [])
        )
    if q.qtype == "date":
        return "Extract the final percentile list. 'percentile' is 0-100, 'value' is a date as YYYY-MM-DD."
    return (
        "Extract the final percentile list. 'percentile' is 0-100, 'value' is a plain number in this unit: "
        f"{q.unit or 'the unit of the question'}. Convert words like 'million' into the plain number in that unit. "
        f"For orientation, the question's range is {q.lower_bound:g} to {q.upper_bound:g}."
    )


async def llm_parse(llm: Any, cfg: Config, q: Q, rationale: str, meta: dict[str, Any]) -> Any:
    """Fallback extraction with a small model and a JSON schema. Returns the raw structure or None."""
    try:
        result = await llm.call(
            model=cfg.model_id("parser"),
            system=prompts.PARSER_SYSTEM,
            user=_parser_instruction(q) + "\n\nTEXT:\n" + rationale[-6000:],
            thinking=False,
            json_schema=_schema(q),
            max_tokens=1500,
            timeout=90,
            meta={**meta, "stage": "parse"},
        )
        data = json.loads(result.text)
    except ProviderBlockedError:
        raise
    except Exception as exc:  # noqa: BLE001 - the fallback itself may fail; the run is then discarded
        logger.warning("fallback parser failed: %s", type(exc).__name__)
        return None
    if not isinstance(data, dict) or not data.get("found"):
        return None
    return data


def _from_llm_parse(q: Q, data: dict[str, Any]) -> Any:
    if q.qtype == "binary":
        value = float(data["probability_percent"])
        if not 0.0 <= value <= 100.0:
            return None
        return min(0.999, max(0.001, value / 100.0))
    if q.qtype == "multiple_choice":
        wanted = {parsing._norm(o): o for o in (q.options or [])}
        got: dict[str, float] = {}
        for item in data.get("options", []):
            key = parsing._norm(str(item.get("name", "")))
            if key in wanted:
                got[wanted[key]] = float(item["probability_percent"])
        if len(got) != len(wanted):
            return None
        total = sum(got.values())
        if not (95.0 <= total <= 105.0 or 0.98 <= total <= 1.02):
            return None
        return {o: got[o] / total for o in (q.options or [])}
    out: dict[float, float] = {}
    for item in data.get("percentiles", []):
        pct = float(item["percentile"])
        if not 0 < pct < 100:
            continue
        if q.qtype == "date":
            ts = parsing._parse_date(str(item["value"]))
            if ts is None:
                return None
            out[pct] = ts
        else:
            out[pct] = float(item["value"])
    if len(out) < 5:
        return None
    pcts = sorted(out)
    ordered = parsing.monotone([out[p] for p in pcts])
    if ordered is None:
        return None
    return dict(zip(pcts, ordered[0]))


def interpret(q: Q, text: str) -> tuple[Any, bool] | None:
    """Regex-level interpretation of a rationale. Returns (parsed, repaired) or None."""
    if q.qtype == "binary":
        p = parsing.parse_binary(text)
        return None if p is None else (p, False)
    if q.qtype == "multiple_choice":
        probs = parsing.parse_multiple_choice(text, q.options or [])
        return None if probs is None else (probs, False)
    if q.qtype == "date":
        return parsing.parse_date_percentiles(text)
    return parsing.parse_percentiles(text)


MAX_WIDTHS_OUTSIDE_RANGE = 10.0

# Thinking counts towards max_tokens, so the deepest effort levels need more room.
FORECAST_MAX_TOKENS = {"xhigh": 64000, "max": 64000}


def check_magnitude(q: Q, declared: dict[float, float]) -> None:
    """Catch answers in the wrong unit (thousands instead of units, and the like).

    A forecast may well sit beyond an open bound, but a median that lies more than ten
    range-widths outside the question's range is almost certainly a unit mix-up. Such a
    run is discarded instead of being submitted.
    """
    if q.qtype == "date" or q.lower_bound is None or q.upper_bound is None or not declared:
        return
    lo, hi = float(q.lower_bound), float(q.upper_bound)
    width = hi - lo
    if width <= 0:
        return
    median = declared[min(declared, key=lambda p: abs(p - 50.0))]
    if median > hi + MAX_WIDTHS_OUTSIDE_RANGE * width or median < lo - MAX_WIDTHS_OUTSIDE_RANGE * width:
        raise NumericError("values far outside the question's range (unit mix-up?)")


def finalise_value(q: Q, parsed: Any) -> tuple[Any, dict[str, float] | None]:
    """Turn the parsed answer into what gets aggregated. Raises NumericError for bad distributions."""
    if q.is_continuous:
        check_magnitude(q, parsed)
        cdf = percentiles_to_cdf(q, parsed)
        return cdf, {f"{k:g}": float(v) for k, v in sorted(parsed.items())}
    return parsed, None


# ------------------------------------------------------------------------- forecasts
async def run_one(
    llm: Any,
    cfg: Config,
    q: Q,
    user_prompt: str,
    spec: ForecasterSpec,
    *,
    cache: bool,
    meta: dict[str, Any],
) -> Run:
    model = cfg.model_id(spec.model)
    run = Run(model=model, effort=spec.effort, ok=False)
    started = time.monotonic()
    try:
        result: LLMResult = await llm.call(
            model=model,
            system=prompts.FORECAST_SYSTEM,
            user=user_prompt,
            effort=spec.effort,
            max_tokens=FORECAST_MAX_TOKENS.get(spec.effort, 32000),
            cache_user_prompt=cache,
            timeout=cfg.forecast_timeout_seconds,
            meta={**meta, "stage": "forecast"},
        )
        run.usd = result.usd
        run.rationale = result.text.strip()
        parsed = interpret(q, run.rationale)
        if parsed is not None:
            value, run.repaired = parsed
            run.parse_path = "regex"
        else:
            data = await llm_parse(llm, cfg, q, run.rationale, meta)
            value = _from_llm_parse(q, data) if data else None
            run.parse_path = "llm"
            if value is None:
                run.error = "no final answer found in the text"
                return run
        run.value, run.declared = finalise_value(q, value)
        run.ok = True
    except ProviderBlockedError:
        raise
    except NumericError as exc:
        run.error = f"distribution rejected: {exc}"
    except LLMRefusal:
        run.error = "model refused"
    except LLMTruncated:
        run.error = "answer cut off (max_tokens)"
    except LLMTransientError as exc:
        run.error = f"API unavailable: {str(exc)[:120]}"
    except LLMError as exc:
        run.error = f"API error: {str(exc)[:160]}"
        logger.warning("forecast call to %s failed: %s", model, str(exc)[:300])
    except Exception as exc:  # noqa: BLE001 - one broken run must not take the question down
        run.error = f"unexpected {type(exc).__name__}"
        run.rationale = run.rationale or ""
        logger.error("unexpected error in forecast run: %s", trace_without_message(exc))
        if q.tournament == "test":
            logger.error("message: %s", str(exc)[:800])
    finally:
        run.seconds = time.monotonic() - started
    return run


async def run_forecasts(
    llm: Any,
    cfg: Config,
    q: Q,
    report: str,
    forecasters: tuple[ForecasterSpec, ...],
    now: datetime,
    meta: dict[str, Any],
) -> list[Run]:
    """All forecast runs for a question. Runs of the same model share a cached prompt:
    the first one goes alone (it writes the cache), the others follow in parallel."""
    user_prompt = forecast_user_prompt(q, report, now)

    async def group(spec: ForecasterSpec) -> list[Run]:
        if spec.runs <= 0:
            return []
        cache = spec.runs > 1
        first = await run_one(llm, cfg, q, user_prompt, spec, cache=cache, meta=meta)
        rest = await asyncio.gather(
            *[run_one(llm, cfg, q, user_prompt, spec, cache=cache, meta=meta) for _ in range(spec.runs - 1)]
        )
        return [first, *rest]

    groups = await asyncio.gather(*[group(spec) for spec in forecasters])
    return [run for g in groups for run in g]
