"""Command line entry point.

    python -m bot.run forecast        live tournaments from config.toml (scheduled workflow)
    python -m bot.run test            bot testing area (manual workflow)
    python -m bot.run url URL...      forecast given questions without submitting
    python -m bot.run housekeeping    scores, unsealing, status report
    python -m bot.run selftest        offline checks, no network, no cost
    python -m bot.run check           online smoke test of secrets, models and web tools (a few cents)
    python -m bot.run alarm-test      raise a test alarm to prove the alert path
    python -m bot.run adjust          book a correction in the spend ledger
    python -m bot.run probe           dry run on practice questions (no Metaculus needed)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from typing import Any

from . import housekeeping, news, notice, standing
from .alarm import Alarms
from .budget import Brake
from .config import Config, Tournament, load_config
from .pipeline import Context, new_record, process_question
from .questions import Q
from datetime import timedelta

from .state import State, iso, parse_iso, utcnow

logger = logging.getLogger("bot")

STATUS_HEARTBEAT = timedelta(hours=6)

PLACEHOLDERS = {"", "REPLACE_ME", "1234567890", "your-token-here", "your-api-key-here"}


def _env(name: str) -> str | None:
    value = (os.getenv(name) or "").strip()
    return None if value in PLACEHOLDERS else value


def _state_dir() -> str:
    return os.getenv("BOT_STATE_DIR") or "state"


def _setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpcore", "anthropic", "LiteLLM", "litellm", "forecasting_tools", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def build_context(args: argparse.Namespace, cfg: Config, *, publish: bool, need_metaculus: bool = True) -> Context:
    token = _env("METACULUS_TOKEN")
    api_key = _env("ANTHROPIC_API_KEY")
    missing = [n for n, v in (("METACULUS_TOKEN", token), ("ANTHROPIC_API_KEY", api_key)) if not v]
    if not need_metaculus and "METACULUS_TOKEN" in missing:
        missing.remove("METACULUS_TOKEN")
        token = ""
    if missing:
        print("Missing secrets: " + ", ".join(missing))
        sys.exit(2)

    from .llm import AnthropicLLM
    from .metaculus import Metaculus

    state = State(_state_dir(), seal_secret=token or None)
    alarms = Alarms(state)
    brake = Brake(cfg, state, budget_override_usd=getattr(args, "budget_override", None))
    ctx = Context(
        cfg=cfg,
        state=state,
        brake=brake,
        alarms=alarms,
        llm=None,
        metaculus=Metaculus(token),
        publish=publish,
        reforecast=bool(getattr(args, "reforecast", False)),
        show=bool(getattr(args, "show", False)),
        max_tier=getattr(args, "max_tier", None),
        force_tier=getattr(args, "tier", None),
    )
    ctx.llm = AnthropicLLM(api_key, max_parallel=cfg.max_parallel_llm_calls, on_spend=ctx.on_spend)
    return ctx


# ----------------------------------------------------------------- collecting questions
async def collect_open_questions(ctx: Context, targets: list[tuple[str | int, str]]) -> tuple[list[Q], list[str]]:
    """targets: (tournament id for the API, key used in our records)."""
    questions: list[Q] = []
    problems: list[str] = []
    for tournament_id, key in targets:
        posts = await asyncio.to_thread(ctx.metaculus.list_posts, tournament_id, ["open"])
        for post in posts:
            parsed, error = ctx.metaculus.questions_from_post(post, key)
            if error:
                problems.append(f"post {post.get('id')} in {key}: {error}")
                continue
            questions.extend(q for q in parsed if q.status == "open")
    return questions, problems


async def refresh_question(ctx: Context, q: Q) -> Q:
    """Read the question again right before forecasting: full text and latest forecast state."""
    post = await asyncio.to_thread(ctx.metaculus.get_post, q.post_id)
    parsed, error = ctx.metaculus.questions_from_post(post, q.tournament)
    if error:
        raise RuntimeError(error)
    for fresh in parsed:
        if fresh.question_id == q.question_id:
            return fresh
    raise RuntimeError("question not found in its post")


async def retry_pending_comments(ctx: Context) -> int:
    done = 0
    for rec in ctx.state.all_questions():
        if rec.get("forecast_posted") and rec.get("comment_posted") is False:
            detail = ctx.state.read_sealed(rec["question_id"]) or ctx.state.load_json(
                f"details/{int(rec['question_id'])}.json", None
            )
            if not detail or not detail.get("comment"):
                continue
            try:
                await asyncio.to_thread(ctx.metaculus.comment, rec["post_id"], detail["comment"])
                rec["comment_posted"] = True
                rec.pop("last_error", None)
                ctx.state.save_question(rec)
                done += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("comment retry failed for %s: %s", rec["question_id"], type(exc).__name__)
    return done


# -------------------------------------------------------------------------- main loop
def variant_key(q: Q) -> tuple[Any, ...]:
    """Questions with the same key exercise the same code path."""
    if q.qtype in ("numeric", "discrete", "date"):
        return (q.qtype, bool(q.open_lower_bound), bool(q.open_upper_bound), q.zero_point is not None)
    return (q.qtype, bool(q.group_label))


async def forecast_round(
    ctx: Context,
    targets: list[tuple[str | int, str]],
    *,
    mode: str,
    limit: int | None,
    types: set[str] | None,
    one_per_variant: bool = False,
) -> int:
    cfg, state, alarms = ctx.cfg, ctx.state, ctx.alarms
    started = time.monotonic()
    now = utcnow()
    is_test = mode != "forecast"

    questions, problems = await collect_open_questions(ctx, targets)
    if problems and not is_test:
        alarms.raise_alarm(
            "unparsed-posts",
            "a tournament post could not be read",
            "The bot could not understand these posts and skipped them:\n\n- " + "\n- ".join(problems[:10]),
        )
    elif not is_test:
        alarms.clear("unparsed-posts")
    for line in problems:
        logger.warning("unparsed: %s", line)

    todo: list[tuple[Q, dict[str, Any]]] = []
    unsupported: list[str] = []
    for q in questions:
        if types and q.qtype not in types:
            continue
        record = state.load_question(q.question_id) or new_record(q)
        record.setdefault("question_id", q.question_id)
        if is_test:
            record["tournament"] = "test"
        if not q.is_supported:
            if record.get("status") != "unsupported":
                record["status"] = "unsupported"
                state.save_question(record)
            unsupported.append(f"{q.qtype} question {q.question_id}")
            continue
        if q.already_forecasted and not ctx.reforecast:
            if record.get("status") not in ("forecasted",):
                record["status"] = "forecasted"
                record.setdefault("forecast_posted", True)
                state.save_question(record)
            continue
        if not ctx.reforecast and record.get("status") == "forecasted":
            continue
        if not is_test and int(record.get("attempts", 0)) >= cfg.max_attempts_per_question:
            continue
        state.save_question(record)
        todo.append((q, record))

    if unsupported and not is_test:
        alarms.raise_alarm(
            "unsupported-type",
            "question type the bot cannot forecast",
            "These open questions have a type the bot does not support and were skipped:\n\n- " + "\n- ".join(unsupported[:10]),
        )
    for line in unsupported:
        logger.warning("unsupported: %s", line)

    todo.sort(key=lambda pair: (pair[0].close_time or now))
    if one_per_variant:
        seen_variants: set[tuple[Any, ...]] = set()
        selected = []
        for q, record in todo:
            key = variant_key(q)
            if key not in seen_variants:
                seen_variants.add(key)
                selected.append((q, record))
        todo = selected
    if limit:
        todo = todo[:limit]
    logger.info("open questions: %d, to forecast now: %d", len(questions), len(todo))

    sem = asyncio.Semaphore(cfg.max_parallel_questions)
    timeout = cfg.per_question_timeout_minutes * 60

    async def worker(q: Q, record: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            if ctx.provider_blocked or ctx.budget_stopped:
                return {"question_id": q.question_id, "result": "skipped"}
            try:
                fresh = await refresh_question(ctx, q)
            except Exception as exc:  # noqa: BLE001
                record.update({"status": "failed", "last_error": f"could not read question: {type(exc).__name__}"})
                state.save_question(record)
                return {"question_id": q.question_id, "result": "failed", "error": type(exc).__name__}
            if fresh.already_forecasted and not ctx.reforecast:
                record.update({"status": "forecasted", "forecast_posted": True})
                state.save_question(record)
                return {"question_id": q.question_id, "result": "already"}
            if is_test:
                fresh.tournament = "test"
            try:
                outcome = await asyncio.wait_for(process_question(ctx, fresh, record), timeout=timeout)
            except asyncio.TimeoutError:
                if not record.get("forecast_posted"):
                    record.update({"status": "failed", "last_error": "timed out"})
                    state.save_question(record)
                outcome = {"question_id": q.question_id, "result": "failed", "error": "timeout"}
            state.sync(f"question {q.question_id}: {outcome.get('result')}")
            return outcome

    outcomes = await asyncio.gather(*[worker(q, rec) for q, rec in todo])

    for o in outcomes:
        logger.info(
            "question %s [%s] %s tier=%s runs=%s/%s cost=$%s time=%ss %s",
            o.get("question_id"), o.get("type", "?"), o.get("result"), o.get("tier", "-"),
            o.get("runs_ok", "-"), o.get("runs", "-"), o.get("usd", "-"), o.get("seconds", "-"), o.get("error", ""),
        )
        if o.get("shown"):
            print(o["shown"])

    forecasted = sum(1 for o in outcomes if o.get("result") in ("forecasted", "dry-run"))
    failed = [o for o in outcomes if o.get("result") == "failed"]
    spent = sum(float(o.get("usd") or 0.0) for o in outcomes)

    # ---- alarms for the things a human should know about
    if ctx.provider_blocked == "auth":
        alarms.raise_alarm(
            "api-key",
            "the model API rejects the key",
            "The model provider rejected the API key. Forecasting is stopped until the repository secret "
            "`ANTHROPIC_API_KEY` holds a valid key.",
        )
    elif ctx.provider_blocked == "credit":
        if ctx.provider_usage_limit:
            # the provider's limit of this calendar month is reached, whatever the ledger says
            ctx.brake.note_limit_refusal(utcnow())
        alarms.raise_alarm(
            "api-credit",
            "the model API refuses requests (credit or spend limit)",
            "The model provider refuses requests for a billing reason although the bot's own ledger still shows "
            "budget: either the credit is used up or a spend limit of the account is reached. Forecasting pauses "
            "until the provider accepts requests again.\n\n"
            f"The provider's message: {ctx.provider_message or 'not recorded'}\n\n"
            "If the credit ran out early, raise `cost_safety_factor` in `config.toml`, so that the budget brake "
            "slows down earlier in the next cycle. If a spend limit of the account was reached (it may count by "
            "calendar month, not by the cycle of the credit), raise that limit at the provider, and set "
            "`calendar_month_limit_usd` in `config.toml` (or the repository variable `CALENDAR_MONTH_LIMIT_USD`) "
            "to the provider's limit.",
        )
    elif forecasted:
        alarms.clear("api-key")
        alarms.clear("api-credit")
    if ctx.budget_stopped and not is_test:
        alarms.raise_alarm(
            "budget-exhausted",
            "monthly budget used up",
            "The bot's ledger shows the monthly budget as used up. No further forecasts until the next cycle "
            "starts or the budget in `config.toml` is raised.",
        )
    elif forecasted and not is_test:
        alarms.clear("budget-exhausted")

    if not is_test:
        missed = housekeeping.mark_missed(state, utcnow())
        if missed:
            ids = ", ".join(str(m["question_id"]) for m in missed[:20])
            alarms.raise_alarm(
                "questions-missed",
                "questions closed without a forecast",
                f"{len(missed)} question(s) closed before the bot submitted a forecast (question ids: {ids}). "
                "See `questions/<id>.json` on the `state` branch for the reason.",
            )
        stuck = [
            r for r in state.all_questions()
            if r.get("status") == "failed" and int(r.get("attempts", 0)) >= cfg.max_attempts_per_question
            and r.get("tournament") != "test"
        ]
        if stuck:
            ids = ", ".join(f"{r['question_id']} ({(r.get('last_error') or '?')[:60]})" for r in stuck[:10])
            alarms.raise_alarm(
                "question-failures",
                "questions that keep failing",
                f"The bot gave up on these open questions after {cfg.max_attempts_per_question} attempts: {ids}.",
            )

    comments = await retry_pending_comments(ctx) if ctx.publish else 0
    opened = housekeeping.unseal_closed(state, utcnow())
    scored = 0
    if not is_test:
        housekeeping.note_go_live(state, now)
    try:
        scored, unseen = await asyncio.to_thread(housekeeping.periodic_checks, state, ctx.metaculus, cfg, utcnow())
        if unseen:
            alarms.raise_alarm(
                "questions-missed",
                "questions closed without a forecast",
                f"{len(unseen)} question(s) opened and closed without the bot ever seeing them open "
                f"(question ids: {', '.join(str(i) for i in unseen[:20])}). The schedule may have been delayed or switched off.",
            )
    except Exception as exc:  # noqa: BLE001 - these checks are not critical
        logger.warning("periodic checks failed: %s", type(exc).__name__)

    run_info = {
        "mode": mode,
        "ts": iso(now),
        "seen": len(questions),
        "to_forecast": len(todo),
        "forecasted": forecasted,
        "failed": len(failed),
        "usd": round(spent, 4),
        "seconds": round(time.monotonic() - started, 1),
        "comments_retried": comments,
        "unsealed": opened,
        "scores_updated": scored,
    }
    status = housekeeping.build_status(state, ctx.brake, alarms, cfg, utcnow(), run_info)
    # Idle runs (every 20 minutes, usually nothing to do) must not produce a commit each
    # time: the status is rewritten when something happened, otherwise every few hours.
    something_happened = bool(
        todo or comments or opened or scored or alarms.raised_now or problems or unsupported
    )
    previous = state.load_json("status.json", {})
    previous_ts = parse_iso(previous.get("updated")) if previous else None
    stale = previous_ts is None or (utcnow() - previous_ts) > STATUS_HEARTBEAT
    switched = bool(previous) and previous.get("live") is not None and bool(previous.get("live")) != bool(cfg.live)
    if something_happened or stale or switched:
        state.save_json("status.json", status)
        state.save_text("STATUS.md", housekeeping.status_markdown(status))
        state.sync(f"run {mode}: {forecasted} forecast(s)")

    print("=" * 78)
    print(
        f"run finished: mode={mode} open={len(questions)} forecast={forecasted} failed={len(failed)} "
        f"spend=${spent:.3f} remaining=${status['budget']['remaining_usd']:.2f} time={run_info['seconds']:.0f}s"
    )
    if alarms.raised_now:
        print("alarms raised: " + ", ".join(sorted(set(alarms.raised_now))))
    print("=" * 78)
    return 0


# ---------------------------------------------------------------------------- commands
def _write_idle_status(cfg: Config, mode: str) -> None:
    """Keep STATUS.md truthful while the bot is switched off (budget, alarms, why it is idle)."""
    state = State(_state_dir(), seal_secret=None)
    now = utcnow()
    previous = state.load_json("status.json", {})
    previous_ts = parse_iso(previous.get("updated")) if previous else None
    same_mode = (previous.get("last_run") or {}).get("mode") == mode
    if previous_ts is not None and same_mode and (now - previous_ts) <= STATUS_HEARTBEAT:
        return
    status = housekeeping.build_status(state, Brake(cfg, state), Alarms(state), cfg, now, {"mode": mode, "ts": iso(now)})
    state.save_json("status.json", status)
    state.save_text("STATUS.md", housekeeping.status_markdown(status))
    state.sync(f"status: {mode}")


def watch_credit_notice(ctx: Context, force: bool = False) -> None:
    """Read the notice about applications for free LLM credits and raise an alarm once when
    it is gone, when it reads differently and when the form cannot be found any more. Never
    a reason for a run to fail."""
    try:
        entry = notice.check(ctx.state, ctx.cfg, utcnow(), force=force)
    except Exception as exc:  # noqa: BLE001
        logger.warning("credit notice check failed: %s", type(exc).__name__)
        return
    if not entry:
        return
    active = ctx.alarms.active()
    # an alarm whose issue could not be written has reached nobody: it is raised again
    unheard = (
        entry.get("state") == "changed" and ctx.alarms.enabled and not active.get("credit-applications", {}).get("issue")
    )
    if entry.get("new") or unheard:
        if "credit-applications" in active:
            # the form says something new while the notice stays away: a new issue, so that it is seen
            ctx.alarms.clear("credit-applications", "The form has changed again; a new issue follows.")
        ctx.alarms.raise_alarm(
            "credit-applications",
            "applications for free LLM credits may be open",
            "The participation form of the tournament no longer carries the notice "
            f"\"{ctx.cfg.credit_closed_notice}\". Applications for free LLM credits may be open; they are served "
            f"in order of arrival, and the form has to be sent by a person: {ctx.cfg.credit_form_url}\n\n"
            f"The form now reads: \"{(entry.get('excerpt') or 'not recorded')[:600]}\"\n\n"
            + (f"{entry['questions']}\n\n" if entry.get("questions") else "")
            + "This alarm is raised when the notice goes, and again when the form changes while the notice "
            "stays away. It closes when the notice is back.",
        )
    elif entry.get("state") == "closed":
        ctx.alarms.clear("credit-applications", "Resolved: the form carries the notice again.")

    if entry.get("reworded"):
        if "credit-notice" in active:
            ctx.alarms.clear("credit-notice", "The form has changed again; a new issue follows.")
        ctx.alarms.raise_alarm(
            "credit-notice",
            "the form says something new about free LLM credits",
            f"The participation form still says \"{ctx.cfg.credit_closed_notice}\", but the passages around that "
            f"sentence read differently. Applications may be open for another season: {ctx.cfg.credit_form_url}\n\n"
            f"{notice.sentence_changes(entry['reworded'], entry.get('passages') or [])}\n\n"
            "The whole text of the form is in `form.txt` on the state branch. This alarm closes after a day.",
        )
    elif "credit-notice" in active:
        raised = parse_iso(active["credit-notice"].get("last_seen"))
        if raised is None or utcnow() - raised >= timedelta(days=1):
            ctx.alarms.clear("credit-notice", "Closed after a day; the text of the form is in `form.txt` on the state branch.")

    if entry.get("unreadable"):
        ctx.alarms.raise_alarm(
            "credit-form",
            "the form for free LLM credits cannot be read",
            f"Since {entry.get('since')} the address of the participation form has not shown the form: "
            f"{ctx.cfg.credit_form_url}. It may have been moved or closed, and applications for free LLM credits may "
            "be taken somewhere else. If there is a new form, set `form_url` under `[credits]` in `config.toml`.",
        )
    elif "credit-form" in active and entry.get("state") != "unknown":
        ctx.alarms.clear("credit-form", "Resolved: the form can be read again.")


def watch_news(ctx: Context, force: bool = False) -> None:
    """Read what Metaculus writes about the next season and raise an alarm when something is
    new about free LLM credits. Never a reason for a run to fail."""
    try:
        record = news.check(ctx.state, ctx.cfg, ctx.metaculus, utcnow(), force=force)
        if not record:
            return
        active = ctx.alarms.active()
        if record["unheard"]:
            if "credit-news" in active:
                ctx.alarms.clear("credit-news", "There is something newer; a new issue follows.")
            ctx.alarms.raise_alarm(
                "credit-news",
                "Metaculus has news about free LLM credits",
                "Metaculus has published something new about free LLM credits. Applications are served in order of "
                f"arrival, and the form has to be sent by a person: {ctx.cfg.credit_form_url} (if the text below "
                f"names another form, that one counts).\n\n{news.report(record['unheard'])}\n\n"
                "Everything the bot reads there is in `news.txt` on the state branch. This alarm closes after a day.",
            )
            # an alarm whose issue could not be written has reached nobody: it is raised again
            if not ctx.alarms.enabled or ctx.alarms.active().get("credit-news", {}).get("issue"):
                news.heard(ctx.state)
        elif "credit-news" in active:
            raised = parse_iso(active["credit-news"].get("last_seen"))
            if raised is None or utcnow() - raised >= timedelta(days=1):
                ctx.alarms.clear("credit-news", "Closed after a day; what the bot read is in `news.txt` on the state branch.")
    except Exception as exc:  # noqa: BLE001
        logger.warning("news check failed: %s", type(exc).__name__)


def cmd_forecast(args: argparse.Namespace) -> int:
    cfg = load_config()
    if not cfg.live:
        print("Not live (config.toml: [run] live = false): nothing to do.")
        _write_idle_status(cfg, "not live")
        return 0
    if os.getenv("BOT_PAUSED", "").strip().lower() in ("1", "true", "yes"):
        print("BOT_PAUSED is set: nothing to do.")
        _write_idle_status(cfg, "paused")
        return 0
    ctx = build_context(args, cfg, publish=not args.dry_run)
    watch_credit_notice(ctx)
    watch_news(ctx)
    targets = [(t.id, t.key) for t in cfg.tournaments if t.enabled]
    from .metaculus import MetaculusAuthError

    try:
        code = asyncio.run(forecast_round(ctx, targets, mode="forecast", limit=args.limit, types=None))
    except MetaculusAuthError:
        ctx.alarms.raise_alarm(
            "metaculus-token",
            "Metaculus rejects the bot's token",
            "Metaculus rejected the API token of the bot account. Forecasting is stopped until the repository "
            "secret `METACULUS_TOKEN` holds a valid token (Metaculus: account settings of the bot).",
        )
        ctx.state.sync("alarm: metaculus token")
        return 1
    ctx.alarms.clear("metaculus-token")
    return code


def cmd_test(args: argparse.Namespace) -> int:
    cfg = load_config()
    ctx = build_context(args, cfg, publish=not args.dry_run)
    ctx.reforecast = True  # the testing area exists to be forecast repeatedly
    if not ctx.force_tier and not ctx.max_tier:
        ctx.max_tier = cfg.tiers[min(1, len(cfg.tiers) - 1)].name  # tests stay cheap unless told otherwise
    types = set(args.types.split(",")) if args.types else None
    targets = [(cfg.test_tournament, "test")]
    return asyncio.run(
        forecast_round(
            ctx, targets, mode="test", limit=args.limit, types=types, one_per_variant=not args.all
        )
    )


def cmd_url(args: argparse.Namespace) -> int:
    cfg = load_config()
    ctx = build_context(args, cfg, publish=False)
    ctx.show = True
    ctx.reforecast = True

    async def run() -> int:
        import re

        outcomes = []
        for url in args.urls:
            m = re.search(r"/questions/(\d+)", url)
            if not m:
                print(f"not a question URL: {url}")
                continue
            post = await asyncio.to_thread(ctx.metaculus.get_post, int(m.group(1)))
            parsed, error = ctx.metaculus.questions_from_post(post, "test")
            if error:
                print(f"cannot read {url}: {error}")
                continue
            for q in parsed:
                if not q.is_supported:
                    print(f"unsupported type {q.qtype}: {url}")
                    continue
                record = new_record(q)
                outcome = await process_question(ctx, q, record)
                outcomes.append(outcome)
                if outcome.get("shown"):
                    print(outcome["shown"])
                print({k: v for k, v in outcome.items() if k != "shown"})
        ctx.state.sync("dry runs on given questions")
        return 0

    return asyncio.run(run())


def cmd_probe(args: argparse.Namespace) -> int:
    """Dry run on built-in practice questions with the real models. Needs no Metaculus
    token, submits nothing, and shows what a configuration costs."""
    cfg = load_config()
    if args.forecast_effort:
        # try another effort level for the forecasters without touching config.toml
        from dataclasses import replace

        cfg = replace(
            cfg,
            tiers=tuple(
                replace(t, forecasters=tuple(replace(f, effort=args.forecast_effort) for f in t.forecasters))
                for t in cfg.tiers
            ),
        )
    ctx = build_context(args, cfg, publish=False, need_metaculus=False)
    ctx.show = True
    ctx.reforecast = True
    if not ctx.force_tier and not ctx.max_tier:
        ctx.max_tier = cfg.tiers[min(1, len(cfg.tiers) - 1)].name  # practice stays cheap unless told otherwise

    async def run() -> int:
        from .probe import probe_questions

        questions = probe_questions()
        if args.types:
            wanted = {t.strip() for t in args.types.split(",")}
            questions = [q for q in questions if q.qtype in wanted]
        if args.limit:
            questions = questions[: args.limit]
        failed = 0
        for q in questions:
            record = new_record(q)
            outcome = await process_question(ctx, q, record)
            if outcome.get("shown"):
                print(outcome["shown"])
            print({k: v for k, v in outcome.items() if k != "shown"})
            plan = record.get("plan") or {}
            if plan:
                print(
                    f"brake: tier {plan.get('tier')}, allowance ${plan.get('allowance_usd', 0):.2f}, "
                    f"remaining ${plan.get('remaining_usd', 0):.2f} ({plan.get('reason')})"
                )
            if outcome.get("result") == "budget-stop":
                print(f"brake: stopped, ${ctx.brake.remaining(utcnow()):.2f} left of ${ctx.brake.budget():.2f}")
            elif outcome.get("result") not in ("dry-run", "forecasted"):
                failed += 1
            # practice questions leave nothing behind except their cost in the ledger
            (ctx.state.root / "questions" / f"{q.question_id}.json").unlink(missing_ok=True)
            (ctx.state.root / "sealed" / f"{q.question_id}.bin").unlink(missing_ok=True)
        print(f"spend so far this cycle: ${ctx.brake.spent(utcnow()):.3f}")
        ctx.state.sync("practice run")
        return 1 if failed else 0

    return asyncio.run(run())


def cmd_housekeeping(args: argparse.Namespace) -> int:
    cfg = load_config()
    ctx = build_context(args, cfg, publish=False)
    now = utcnow()
    housekeeping.mark_missed(ctx.state, now)
    opened = housekeeping.unseal_closed(ctx.state, now)
    scored, _unseen = housekeeping.periodic_checks(ctx.state, ctx.metaculus, cfg, now, force=True)
    watch_credit_notice(ctx, force=True)
    watch_news(ctx, force=True)
    status = housekeeping.build_status(
        ctx.state, ctx.brake, ctx.alarms, cfg, now,
        ctx.state.load_json("status.json", {}).get("last_run", {"mode": "housekeeping"}),
    )
    ctx.state.save_json("status.json", status)
    ctx.state.save_text("STATUS.md", housekeeping.status_markdown(status))
    ctx.state.sync("housekeeping")
    print(f"unsealed={opened} scores_updated={scored}")
    print(housekeeping.status_markdown(status))
    return 0


def cmd_standing(args: argparse.Namespace) -> int:
    """Read the leaderboards of the bot's tournaments and store where it stands."""
    import json

    cfg = load_config()
    ctx = build_context(args, cfg, publish=False)
    result = standing.update(ctx.state, ctx.metaculus, cfg, utcnow())
    for line in standing.lines(result):
        print(line)
    print(json.dumps(result, indent=1, ensure_ascii=False))
    ctx.state.sync("standing")
    return 0 if result.get("boards") else 1


def cmd_texts(args: argparse.Namespace) -> int:
    """Add the question's own text to the published details of closed questions that lack it."""
    cfg = load_config()
    ctx = build_context(args, cfg, publish=False)
    filled, missing = housekeeping.add_question_texts(ctx.state, ctx.metaculus, utcnow(), max_reads=args.limit)
    ctx.state.sync("question texts")
    print(f"question texts added: {filled}, still without text: {missing}")
    return 0


def cmd_form(args: argparse.Namespace) -> int:
    """Read the questions of the participation form and record them (see bot/notice.py).
    --echo also opens the form through a pre-filled link with made-up answers and reports
    which of them the page shows. Nothing is sent to the form."""
    import json

    cfg = load_config()
    if not cfg.credit_form_url:
        print("No form configured ([credits] in config.toml).")
        return 1
    state = State(_state_dir(), seal_secret=None)
    address, page = notice.open_page(cfg.credit_form_url)
    print(f"address: {address.split('?')[0]}")
    print(f"notice: {notice.classify(page, cfg.credit_page_marker, cfg.credit_closed_notice)}; content {notice.content_digest(page)}")
    if args.raw:
        print("description: " + json.dumps(notice._form_data(page)[1][0], ensure_ascii=False))
        for item in notice._form_data(page)[1][1]:
            print("item: " + json.dumps(item, ensure_ascii=False)[:1500])
    try:
        fields = notice.form_fields(page)
    except ValueError as exc:
        print(f"The questions of the form could not be read: {exc}")
        return 1
    print(json.dumps(fields, indent=1, ensure_ascii=False))
    before = state.load_json(notice.RECORD, None)
    if isinstance(before, dict) and isinstance(before.get("fields"), list):
        changed = notice.differences(before["fields"], fields)
        print(f"compared with the record of {before.get('recorded')}: " + ("; ".join(changed) if changed else "the same questions"))
    notice.record_fields(state, cfg, utcnow(), page)
    state.sync("form")
    if args.echo:
        values = notice.echo_values(fields, long_text=args.long)
        link = notice.prefill_url(address, values)
        print(f"pre-filled link with made-up answers: {len(link)} characters")
        try:
            shown = notice.fetch_page(link)
        except Exception as exc:  # noqa: BLE001
            print(f"the pre-filled link could not be opened: {type(exc).__name__}: {str(exc)[:200]}")
            return 1
        carried = notice.carried_answers(shown)
        missing = 0
        for f in fields:
            if f["entry"] not in values:
                print(f"  no test answer   {f['kind']:14} {f['title'][:70]}")
                continue
            sent = values[f["entry"]]
            hit = carried.get(f["entry"]) == [str(v) for v in (sent if isinstance(sent, list) else [sent])]
            missing += 0 if hit else 1
            print(f"  {'shown' if hit else 'NOT SHOWN':16} {f['kind']:14} {f['title'][:70]}")
        print(f"answers the page does not show: {missing}")
        return 1 if missing else 0
    return 0


def cmd_news(args: argparse.Namespace) -> int:
    """Read what Metaculus writes about the next season and about free LLM credits (see
    bot/news.py). --read prints one notebook in full, e.g. an announcement."""
    cfg = load_config()
    ctx = build_context(args, cfg, publish=False)
    if args.read:
        post = ctx.metaculus.get_post(args.read)
        if not post.get("notebook"):
            print(f"{args.read} is not a notebook, and questions are not read here.")
            return 1
        page = news.notebook_page(post)
        text = f"{page['name']}\n{page['facts']}, {page['url']}\n\n{news.plain(post['notebook'].get('markdown'))}"
        code = 0
    else:
        watch_news(ctx, force=True)
        record = ctx.state.load_json(news.RECORD, {})
        print(f"news: {record.get('state')}, checked {record.get('checked')}")
        path = ctx.state.root / news.TEXT
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        ctx.state.sync("news")
        code = 0 if record.get("state") == "read" else 1
    # the bar keeps the runner from taking a line of somebody else's text for a command
    print("\n".join(f"| {line}" for line in text.splitlines()))
    return code


def cmd_check(args: argparse.Namespace) -> int:
    """Online smoke test: do the secrets work, does every model answer, do the web tools work?
    Costs a few cents. Submits nothing."""
    cfg = load_config()
    ctx = build_context(args, cfg, publish=False, need_metaculus=False)
    failures = 0

    async def pages() -> int:
        """Open the given pages once with the cached fetch and once with the one that bypasses
        the cache, and say for each what came back and how current the page looks."""
        from .llm import web_tools

        meta = {"qid": None, "tournament": "test", "tier": "check", "stage": "check"}
        listing = "\n".join(args.pages)
        failed = 0
        # the cached fetch first: once a page has been read fresh, the cache holds that copy
        for label, fresh in (("cached", False), ("fresh", True)):
            try:
                r = await ctx.llm.call(
                    model=cfg.model_id(args.model),
                    system="Open every page the user lists with web_fetch, one call per page. Then write one line per "
                           "page: its address, and the most recent date or time that the page's own content shows "
                           "(or that you could not tell). Do not search.",
                    user=f"The time now is {iso(utcnow())}. Pages:\n{listing}",
                    effort="low", tools=web_tools(0, len(args.pages), fresh_pages=fresh), max_tokens=8000,
                    timeout=240, meta=meta,
                )
                print(f"pages {label}: fetches={r.fetches}")
                print(f"pages {label}: usage={r.usage.as_dict()}, cost=${r.usd:.4f}, answer={' / '.join(r.text.split(chr(10)))[:1500]!r}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"pages {label}: FAILED {type(exc).__name__}: {str(exc)[:300]}")
        ctx.state.sync("page check")
        return 1 if failed else 0

    if getattr(args, "pages", None):
        return asyncio.run(pages())

    async def run() -> int:
        nonlocal failures
        from .llm import web_tools

        try:
            if not _env("METACULUS_TOKEN"):
                raise RuntimeError("the secret METACULUS_TOKEN is not set")
            me = await asyncio.to_thread(ctx.metaculus.me)
            print(f"Metaculus: token ok, bot account id {me.get('id')}, is_bot={me.get('is_bot')}")
            posts = await asyncio.to_thread(ctx.metaculus.list_posts, cfg.test_tournament, ["open"])
            kinds: dict[str, int] = {}
            for post in posts:
                parsed, error = ctx.metaculus.questions_from_post(post, "test")
                if error:
                    kinds["unparsed"] = kinds.get("unparsed", 0) + 1
                for q in parsed:
                    kinds[q.qtype] = kinds.get(q.qtype, 0) + 1
            print(f"Metaculus: testing area has {len(posts)} open posts, question types: {kinds}")
            # Do the configured tournaments exist under these names? Counts and dates only.
            for t in cfg.tournaments:
                if not t.enabled:
                    continue
                open_posts = await asyncio.to_thread(ctx.metaculus.list_posts, t.id, ["open"])
                upcoming = await asyncio.to_thread(ctx.metaculus.list_posts, t.id, ["upcoming"], {"limit": 5})
                recent = await asyncio.to_thread(ctx.metaculus.list_posts, t.id, ["closed", "resolved"], {"limit": 5})
                newest = max((str(post.get("published_at") or "") for post in recent), default="")
                print(
                    f"Metaculus: tournament {t.key}: {len(open_posts)} open, {len(upcoming)} upcoming (first page), "
                    f"{len(recent)} closed or resolved (first page), newest of those published {newest[:16] or 'n/a'}"
                )
                if not open_posts and not recent and not upcoming:
                    if t.model == "rounds":
                        # A finished round moves to a tournament of its own, so the name is
                        # empty until the next round publishes its questions.
                        print(f"Metaculus: tournament {t.key} has no posts under this name right now (normal between rounds)")
                    else:
                        failures += 1
                        print(f"Metaculus: FAILED tournament {t.key} has no posts under this name")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"Metaculus: FAILED {type(exc).__name__}: {str(exc)[:300]}")

        # Does the score check find the resolved questions? Read-only, closed questions only.
        try:
            if _env("METACULUS_TOKEN"):
                for line in await asyncio.to_thread(
                    housekeeping.score_lookup_report, ctx.state, ctx.metaculus, cfg, utcnow()
                ):
                    print(line)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"scores: FAILED {type(exc).__name__}: {str(exc)[:300]}")

        meta = {"qid": None, "tournament": "test", "tier": "check", "stage": "check"}
        for alias in ("haiku", "sonnet", "opus", "fable"):
            model = cfg.model_id(alias)
            try:
                r = await ctx.llm.call(
                    model=model, system="Answer in one short sentence.", user="What is 17 * 3?",
                    effort="low", max_tokens=2000, timeout=120, meta=meta,
                )
                print(f"model {model}: ok, answer={r.text.strip()[:60]!r}, usage={r.usage.as_dict()}, cost=${r.usd:.4f}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"model {model}: FAILED {type(exc).__name__}: {str(exc)[:300]}")
        try:
            r = await ctx.llm.call(
                model=cfg.model_id("haiku"),
                system="Use the web search tool once, then open one page with web_fetch, then answer in one "
                       "sentence with the source URL.",
                user="Which day of the week is it today in UTC, according to https://www.timeanddate.com/worldclock/timezone/utc "
                     "or another web page showing the current date?",
                effort="low", tools=web_tools(1, 2), max_tokens=3000, timeout=180, meta=meta,
            )
            print(f"web tools: ok, searches={r.search_queries}, fetched={r.fetched_urls}, tool_errors={r.tool_errors}, "
                  f"usage={r.usage.as_dict()}, cost=${r.usd:.4f}")
            # each page fetch: did it work, how much text, and when was the copy retrieved (now, if the cache is bypassed)
            print(f"web tools page fetches (time now {iso(utcnow())}): {r.fetches}")
            print(f"web tools answer: {r.text.strip()[:200]!r}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"web tools: FAILED {type(exc).__name__}: {str(exc)[:300]}")
        try:
            from .fakes import sample_questions
            from .forecast import llm_parse

            q = next(x for x in sample_questions() if x.qtype == "binary")
            data = await llm_parse(ctx.llm, cfg, q, "After weighing everything I land at thirty-seven percent for Yes.", meta)
            print(f"fallback parser: {'ok' if data and abs(float(data.get('probability_percent', -1)) - 37) < 0.5 else 'FAILED'} {data}")
            if not data:
                failures += 1
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"fallback parser: FAILED {type(exc).__name__}: {str(exc)[:300]}")
        ctx.state.sync("online check")
        print(f"spend so far this cycle: ${ctx.brake.spent(utcnow()):.3f}")
        return 1 if failures else 0

    return asyncio.run(run())


def cmd_selftest(args: argparse.Namespace) -> int:
    from .selftest import run_selftest

    return run_selftest()


def cmd_alarm_test(args: argparse.Namespace) -> int:
    state = State(_state_dir(), seal_secret=None)
    alarms = Alarms(state)
    if args.clear:
        alarms.clear("alarm-test", "Test alarm cleared.")
        print("test alarm cleared")
    else:
        alarms.raise_alarm(
            "alarm-test",
            "test of the alert path",
            "This is a test. It shows that a failure of the bot produces a visible issue. No action needed.",
        )
        print("test alarm raised" + (" (GitHub issue)" if alarms.enabled else " (log only: not running on GitHub)"))
    state.sync("alarm test")
    return 0


def cmd_adjust(args: argparse.Namespace) -> int:
    """Book a correction in the ledger, e.g. credit that was already used before the bot
    started, or a difference found when comparing the ledger with the provider's billing page."""
    cfg = load_config()
    state = State(_state_dir(), seal_secret=None)
    state.record_spend(
        {"stage": "adjustment", "usd": round(float(args.usd), 4), "note": args.note or "", "model": "-", "tournament": "-"}
    )
    brake = Brake(cfg, state)
    state.sync("ledger adjustment")
    print(f"booked ${float(args.usd):.2f}; remaining this cycle: ${brake.remaining(utcnow()):.2f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    _setup_logging()
    parser = argparse.ArgumentParser(prog="bot")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--dry-run", action="store_true", help="do everything except submitting to Metaculus")
        p.add_argument("--limit", type=int, default=None, help="forecast at most this many questions")
        p.add_argument("--tier", default=None, help="force this tier")
        p.add_argument("--max-tier", default=None, help="never use a richer tier than this")
        p.add_argument("--budget-override", type=float, default=None,
                       help="pretend the whole budget is this many USD and count only this run against it")

    p = sub.add_parser("forecast")
    common(p)
    p.set_defaults(func=cmd_forecast)

    p = sub.add_parser("test")
    common(p)
    p.add_argument("--types", default=None, help="comma separated question types")
    p.add_argument("--show", action="store_true", help="print forecast details to the log")
    p.add_argument("--all", action="store_true", help="every open test question instead of one per question variant")
    p.set_defaults(func=cmd_test)

    p = sub.add_parser("url")
    p.add_argument("urls", nargs="+")
    p.add_argument("--tier", default=None)
    p.add_argument("--max-tier", default=None)
    p.add_argument("--budget-override", type=float, default=None)
    p.set_defaults(func=cmd_url)

    p = sub.add_parser("probe")
    p.add_argument("--types", default=None, help="comma separated: binary,multiple_choice,numeric,discrete,date")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--tier", default=None)
    p.add_argument("--max-tier", default=None)
    p.add_argument("--budget-override", type=float, default=None)
    p.add_argument("--forecast-effort", default=None, choices=["low", "medium", "high", "xhigh", "max"])
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("housekeeping")
    p.set_defaults(func=cmd_housekeeping)

    p = sub.add_parser("standing")
    p.set_defaults(func=cmd_standing)

    p = sub.add_parser("texts")
    p.add_argument("--limit", type=int, default=250, help="read at most this many questions")
    p.set_defaults(func=cmd_texts)

    p = sub.add_parser("form")
    p.add_argument("--raw", action="store_true", help="also print the form's items as the page carries them")
    p.add_argument("--echo", action="store_true", help="test a pre-filled link with made-up answers")
    p.add_argument("--long", type=int, default=0, help="with --echo: length of the made-up long answers")
    p.set_defaults(func=cmd_form)

    p = sub.add_parser("news")
    p.add_argument("--read", type=int, default=None, metavar="ID", help="print this notebook in full instead")
    p.set_defaults(func=cmd_news)

    p = sub.add_parser("selftest")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("check")
    p.add_argument("--pages", nargs="+", default=None,
                   help="only open these pages, with and without the provider's cache, and report what came back")
    p.add_argument("--model", default="haiku", help="with --pages: the model that opens them (a name from [models])")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("alarm-test")
    p.add_argument("--clear", action="store_true")
    p.set_defaults(func=cmd_alarm_test)

    p = sub.add_parser("adjust")
    p.add_argument("--usd", type=float, required=True, help="amount to book as spent (negative to give back)")
    p.add_argument("--note", default="", help="one word or a quoted reason")
    p.set_defaults(func=cmd_adjust)

    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
