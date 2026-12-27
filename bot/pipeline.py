"""The work on a single question: plan -> research -> forecasts -> aggregate ->
submit forecast and private comment -> book-keeping."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .aggregate import AggregationError, Final, aggregate, validate_final
from .alarm import Alarms
from .budget import Brake, Plan
from .comment import build_comment, describe_final, detail_record
from .config import Config, ForecasterSpec
from .forecast import Research, Run, run_forecasts, run_research
from .llm import ProviderBlockedError
from .numeric import NumericError
from .questions import Q
from .state import State, iso, trace_without_message, utcnow

logger = logging.getLogger(__name__)


@dataclass
class Context:
    cfg: Config
    state: State
    brake: Brake
    alarms: Alarms
    llm: Any
    metaculus: Any
    publish: bool = True
    reforecast: bool = False
    show: bool = False  # print forecast details to the log (never for prize tournaments)
    max_tier: str | None = None
    force_tier: str | None = None
    cost_by_question: dict[int, float] = field(default_factory=dict)
    committed_usd: float = 0.0
    plan_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    provider_blocked: str | None = None
    provider_message: str | None = None  # what the provider said when it blocked (account state, no forecast content)
    provider_usage_limit: bool = False  # the block was a spend limit of the account, not used-up credit
    budget_stopped: bool = False
    results: list[dict[str, Any]] = field(default_factory=list)

    def on_spend(self, entry: dict[str, Any]) -> None:
        self.state.record_spend(entry)
        usd = float(entry.get("usd", 0.0))
        self.brake.note_spend(usd)
        qid = entry.get("qid")
        if qid is not None:
            self.cost_by_question[int(qid)] = self.cost_by_question.get(int(qid), 0.0) + usd


def new_record(q: Q) -> dict[str, Any]:
    return {
        "question_id": q.question_id,
        "post_id": q.post_id,
        "url": q.url,
        "tournament": q.tournament,
        "type": q.qtype,
        "open_time": iso(q.open_time),
        "close_time": iso(q.close_time),
        "scheduled_resolve_time": iso(q.scheduled_resolve_time),
        "question_weight": q.weight,
        "first_seen": iso(utcnow()),
        "status": "new",
        "attempts": 0,
    }


def _apply_tier_limits(ctx: Context, plan: Plan) -> Plan:
    cfg = ctx.cfg
    if ctx.force_tier:
        plan.tier = cfg.tier(ctx.force_tier)
        plan.reason = "tier forced by command line"
    elif ctx.max_tier:
        names = [t.name for t in cfg.tiers]
        if names.index(plan.tier.name) > names.index(ctx.max_tier):
            plan.tier = cfg.tier(ctx.max_tier)
            plan.reason = "capped by command line"
    return plan


async def process_question(ctx: Context, q: Q, record: dict[str, Any]) -> dict[str, Any]:
    """Forecast one question. Never raises except ProviderBlockedError; the outcome is
    written to the record."""
    cfg, state = ctx.cfg, ctx.state
    started = time.monotonic()
    now = utcnow()
    outcome: dict[str, Any] = {"question_id": q.question_id, "type": q.qtype, "tournament": q.tournament}

    minutes = q.minutes_to_close(now)
    if minutes is not None and minutes < cfg.min_minutes_before_close:
        record.update({"status": "missed", "last_error": "closed before the bot could finish"})
        state.save_question(record)
        outcome["result"] = "missed"
        return outcome

    async with ctx.plan_lock:
        plan = ctx.brake.plan(
            q.tournament,
            now,
            question_weight=q.weight,
            minutes_to_close=minutes,
            committed_usd=ctx.committed_usd,
        )
        plan = _apply_tier_limits(ctx, plan)
        if plan.stop and not ctx.force_tier:
            ctx.budget_stopped = True
            record.update({"status": "failed", "last_error": "budget exhausted", "last_attempt": iso(now)})
            state.save_question(record)
            outcome["result"] = "budget-stop"
            return outcome
        reserved = plan.expected_cost_usd
        ctx.committed_usd += reserved

    record["attempts"] = int(record.get("attempts", 0)) + 1
    record["last_attempt"] = iso(now)
    record["tier"] = plan.tier.name
    record["plan"] = plan.as_dict()
    state.save_question(record)
    meta = {"qid": q.question_id, "tournament": q.tournament, "tier": plan.tier.name}
    cost_before = ctx.cost_by_question.get(q.question_id, 0.0)

    research = Research(ok=False)
    runs: list[Run] = []
    try:
        research = await run_research(ctx.llm, cfg, q, plan.tier.research, now, meta)
        if not research.ok:
            raise _QuestionFailed(f"research failed: {research.error}")
        runs = await run_forecasts(ctx.llm, cfg, q, research.report, plan.tier.forecasters, now, meta)
        if not any(r.ok for r in runs):
            # every run failed: one more attempt with a model that was not used yet
            used = {f.model for f in plan.tier.forecasters}
            rescue_model = next((m for m in ("opus", "sonnet", "haiku") if m not in used), "sonnet")
            runs += await run_forecasts(
                ctx.llm, cfg, q, research.report, (ForecasterSpec(rescue_model, 1, "medium"),), now, meta
            )
        if not any(r.ok for r in runs):
            errors = sorted({public_error(r.error) for r in runs})
            raise _QuestionFailed("all forecast runs failed: " + "; ".join(errors)[:300])

        final: Final = aggregate(q, runs, cfg)
        validate_final(q, final, cfg)
        comment = build_comment(q, final, runs, research, plan.tier.name)
        detail = detail_record(q, final, runs, research, plan.tier.name, plan.as_dict(), comment)

        if ctx.publish:
            await asyncio.to_thread(ctx.metaculus.submit, q, final.value)
            record["forecast_posted"] = True
            record["forecast_ts"] = iso(utcnow())
            state.save_question(record)
            try:
                await asyncio.to_thread(ctx.metaculus.comment, q.post_id, comment)
                record["comment_posted"] = True
            except Exception as exc:  # noqa: BLE001 - retried by the next run from the sealed detail
                record["comment_posted"] = False
                record["last_error"] = f"comment not posted: {type(exc).__name__}"
                logger.warning("question %s: forecast posted, comment failed (%s)", q.question_id, type(exc).__name__)
        sealed = state.write_sealed(q.question_id, detail)
        ok_runs = [r for r in runs if r.ok]
        record.update(
            {
                "status": "forecasted" if ctx.publish else "dry-run",
                "sealed": sealed,
                "n_runs_ok": len(ok_runs),
                "n_runs_failed": len(runs) - len(ok_runs),
                "run_models": [r.model for r in ok_runs],
                "parse_fallbacks": sum(1 for r in ok_runs if r.parse_path == "llm"),
                "research_model": research.model,
                "research_searches": len(research.queries),
                "method": final.method,
            }
        )
        if record.get("comment_posted", True) or not ctx.publish:
            record.pop("last_error", None)
        outcome.update({"result": record["status"], "runs_ok": len(ok_runs), "runs": len(runs)})
        if ctx.show:
            outcome["shown"] = _show_text(q, final, runs, research)
    except ProviderBlockedError as exc:
        if ctx.provider_message is None:
            logger.error("provider blocked (%s): %s", exc.kind, str(exc)[:300])
        ctx.provider_blocked = exc.kind
        ctx.provider_message = str(exc)[:300]
        ctx.provider_usage_limit = ctx.provider_usage_limit or bool(getattr(exc, "usage_limit", False))
        # not the question's fault: it must stay eligible for the moment requests work again
        record["attempts"] = max(0, int(record.get("attempts", 1)) - 1)
        record.update({"status": "failed", "last_error": f"provider blocked ({exc.kind})"})
        outcome["result"] = "provider-blocked"
    except (_QuestionFailed, AggregationError, NumericError) as exc:
        message = str(exc) if isinstance(exc, _QuestionFailed) else public_error(str(exc))
        record.update({"status": "failed", "last_error": message[:400]})
        outcome.update({"result": "failed", "error": message[:200]})
        # keep what is needed to debug the failure, sealed until the question has closed
        failure = {
            "failed": True,
            "title": q.title,
            "type": q.qtype,
            "error": str(exc)[:1000],
            "research": {"ok": research.ok, "error": research.error, "report": research.report, "queries": research.queries},
            "runs": [
                {"model": r.model, "ok": r.ok, "error": r.error, "rationale": r.rationale[-3000:]} for r in runs
            ],
        }
        record["sealed"] = state.write_sealed(q.question_id, failure)
    except Exception as exc:  # noqa: BLE001 - isolate questions from each other
        if record.get("forecast_posted"):
            record.update({"status": "forecasted", "last_error": f"after posting: {type(exc).__name__}"})
            outcome.update({"result": "forecasted", "error": type(exc).__name__})
        else:
            record.update({"status": "failed", "last_error": f"unexpected {type(exc).__name__}"})
            outcome.update({"result": "failed", "error": type(exc).__name__})
        logger.error("question %s: unexpected error: %s", q.question_id, trace_without_message(exc))
        if q.tournament == "test":
            logger.error("question %s: message: %s", q.question_id, str(exc)[:800])
        try:
            record["sealed"] = state.write_sealed(
                q.question_id,
                {"failed": True, "title": q.title, "type": q.qtype, "error": f"{type(exc).__name__}: {str(exc)[:2000]}",
                 "where": trace_without_message(exc)},
            ) if not record.get("forecast_posted") else record.get("sealed")
        except Exception:  # noqa: BLE001 - book-keeping must not hide the original problem
            pass
    finally:
        async with ctx.plan_lock:
            ctx.committed_usd = max(0.0, ctx.committed_usd - reserved)
        cost = ctx.cost_by_question.get(q.question_id, 0.0) - cost_before
        record["cost_usd"] = round(float(record.get("cost_usd") or 0.0) + cost, 5)
        record["duration_s"] = round(time.monotonic() - started, 1)
        state.save_question(record)
        outcome["usd"] = round(cost, 4)
        outcome["seconds"] = record["duration_s"]
        outcome["tier"] = plan.tier.name
    return outcome


class _QuestionFailed(Exception):
    pass


def public_error(text: str | None) -> str:
    """Error category without any content derived from model output (records and logs
    are public while the question is still open)."""
    if not text:
        return "unknown"
    head = text.split(":", 1)[0].strip()
    return head[:60] or "unknown"


def _show_text(q: Q, final: Final, runs: list[Run], research: Research) -> str:
    from .comment import describe_run

    lines = [
        f"--- {q.qtype} | {q.title[:140]}",
        f"    final: {describe_final(q, final)}",
    ]
    for r in runs:
        lines.append(f"    run {r.model} ({r.effort}, {r.parse_path or '-'}, ${r.usd:.3f}, {r.seconds:.0f}s): {describe_run(q, r)}")
    lines.append(
        f"    research: {research.model}, {len(research.queries)} searches, {len(research.fetched)} fetches, "
        f"${research.usd:.3f}, {research.seconds:.0f}s"
    )
    for query in research.queries[:12]:
        lines.append(f"      search: {query[:120]}")
    for url in research.fetched[:6]:
        lines.append(f"      fetch: {url[:160]}")
    # what came back for each page, and whether the provider's cache was bypassed
    how = {True: "read fresh", False: "from the provider's cache (the API did not take the fresh fetch)"}
    lines.append("      pages: " + how.get(research.fresh_pages, "no research"))
    for fetch in research.fetches[:8]:
        outcome = "ok" if fetch.get("ok") else f"error {fetch.get('error')}"
        lines.append(
            f"      page {outcome}, {fetch.get('chars', 0)} chars, retrieved {fetch.get('retrieved_at') or '-'}: "
            f"{str(fetch.get('url'))[:140]}"
        )
    lines.append("    report excerpt: " + " ".join(research.report.split())[:1200])
    main = next((r for r in runs if r.ok), None)
    if main:
        lines.append("    rationale excerpt: " + " ".join(main.rationale.split())[-1200:])
    return "\n".join(lines)
