"""Work that happens around forecasting: mark missed questions, open sealed details
once a question has closed, collect resolutions and scores, write the status report."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from .alarm import Alarms
from .budget import Brake
from .config import Config
from .state import State, iso, parse_iso, utcnow

logger = logging.getLogger(__name__)

SCORE_CHECK_EVERY = timedelta(hours=6)
# How long a resolved question is looked up again while Metaculus shows no score for it.
SCORE_WAIT = timedelta(days=14)
NO_SCORE_RESOLUTIONS = ("annulled", "ambiguous")
# Upper limit of single posts read in one score check (a whole MiniBench round can resolve at once).
MAX_POST_READS = 150
OPEN_STATUSES = ("new", "failed")


def mark_missed(state: State, now: datetime) -> list[dict[str, Any]]:
    """Questions that closed without a forecast from us."""
    missed = []
    for rec in state.all_questions():
        if rec.get("status") not in OPEN_STATUSES or rec.get("tournament") == "test":
            continue
        close = parse_iso(rec.get("close_time"))
        if close is not None and close < now:
            rec["status"] = "missed"
            state.save_question(rec)
            missed.append(rec)
    return missed


def unseal_closed(state: State, now: datetime) -> int:
    """Publish the details of forecasts whose question is no longer open."""
    opened = 0
    for rec in state.all_questions():
        if not rec.get("sealed"):
            continue
        close = parse_iso(rec.get("close_time"))
        if close is None or close >= now:
            continue
        detail = state.read_sealed(rec["question_id"])
        if detail is None:
            continue
        state.save_json(f"details/{int(rec['question_id'])}.json", detail)
        rec["sealed"] = False
        rec["title"] = detail.get("title")
        rec["summary"] = detail.get("summary")
        rec["final"] = detail.get("final") if detail.get("type") in ("binary", "multiple_choice") else None
        rec["final_raw"] = detail.get("final_raw")
        rec["runs"] = [
            {"model": r.get("model"), "ok": r.get("ok"), "value": r.get("value"), "usd": r.get("usd")}
            for r in detail.get("runs", [])
        ]
        state.save_question(rec)
        state.drop_sealed(rec["question_id"])
        opened += 1
    return opened


def add_question_texts(state: State, metaculus: Any, now: datetime, max_reads: int = 60) -> tuple[int, int]:
    """Add the question's own text (background, resolution criteria, fine print, scale) to
    published details that lack it. Details written since 2026-12-21 carry it from the
    start; this fills in the older ones. Only questions that have closed are read.
    Returns (filled, still missing)."""
    from .questions import as_stored

    missing: dict[int, dict[str, Any]] = {}
    for rec in state.all_questions():
        close = parse_iso(rec.get("close_time"))
        if close is None or close >= now or rec.get("sealed"):
            continue
        detail = state.load_json(f"details/{int(rec['question_id'])}.json", None)
        if isinstance(detail, dict) and not detail.get("question"):
            missing[int(rec["question_id"])] = rec
    if not missing:
        return 0, 0

    def take(post: dict[str, Any]) -> int:
        questions, error = metaculus.questions_from_post(post, "")
        if error:
            return 0
        done = 0
        for q in questions:
            rec = missing.get(int(q.question_id))
            if rec is None:
                continue
            q.tournament = str(rec.get("tournament") or "")
            path = f"details/{int(q.question_id)}.json"
            detail = state.load_json(path, None)
            if isinstance(detail, dict):
                detail["question"] = as_stored(q)
                state.save_json(path, detail)
                del missing[int(q.question_id)]
                done += 1
        return done

    filled = 0
    user_id = state.load_json("meta.json", {}).get("bot_user_id")
    if user_id:
        try:  # everything the bot account forecast, in a few requests
            for post in metaculus.list_posts(None, ["closed", "resolved"], extra={"forecaster_id": user_id}):
                filled += take(post)
        except Exception as exc:  # noqa: BLE001 - the single reads below remain
            logger.warning("question texts: the list could not be read: %s", type(exc).__name__)
    for rec in list(missing.values())[:max_reads]:  # what the list did not contain, one by one
        try:
            filled += take(metaculus.get_post(int(rec["post_id"])))
        except Exception as exc:  # noqa: BLE001
            logger.warning("question texts: post %s could not be read: %s", rec.get("post_id"), type(exc).__name__)
    return filled, len(missing)


def awaiting_scores(state: State, now: datetime) -> dict[int, dict[str, Any]]:
    """Forecast questions whose resolution or score is not on record yet.

    A question that has resolved stays in this set for a while if Metaculus had not
    computed its score when the resolution was read.
    """
    out: dict[int, dict[str, Any]] = {}
    for rec in state.all_questions():
        if rec.get("status") != "forecasted":
            continue
        if rec.get("resolved"):
            if _score_value(rec) is not None or str(rec.get("resolution")).strip().lower() in NO_SCORE_RESOLUTIONS:
                continue
            noted = parse_iso(rec.get("resolution_seen")) or parse_iso(rec.get("resolve_time"))
            if noted is not None and now - noted > SCORE_WAIT:
                continue
        out[int(rec["question_id"])] = rec
    return out


def find_resolved(
    metaculus: Any,
    cfg: Config,
    user_id: Any,
    waiting: dict[int, dict[str, Any]],
    unmatched: list[str] | None = None,
    max_reads: int = MAX_POST_READS,
) -> tuple[dict[int, dict[str, Any]], dict[str, Any]]:
    """Look up which of the waiting questions have resolved.

    Returns (question id -> question JSON with the resolution, lookup name -> (posts
    returned, waiting questions among them) or the name of the error). If a list is
    passed as `unmatched`, it receives a few descriptions of returned posts that
    contain nothing we wait for.

    Two things about the Metaculus API shape this:
    - A MiniBench round moves to a tournament of its own (minibench-YYYY-MM-DD) once it
      is over, so a lookup under the configured tournament finds a round's questions
      only while the round runs. The first lookup therefore asks for everything the bot
      account forecast, in any tournament; the lookups by tournament remain as a second
      source.
    - The list of posts says that a tournament question has resolved (status
      "resolved") but can leave its resolution empty. The post itself has the
      resolution and our scores, so each such question is read once more on its own.
    """
    lookups: list[tuple[str, Any]] = [("all tournaments", None)]
    for key in sorted({str(r.get("tournament")) for r in waiting.values() if r.get("tournament")}):
        t = cfg.tournament(key)
        lookups.append((key, t.id if t else (cfg.test_tournament if key == "test" else key)))
    candidates: dict[int, tuple[Any, dict[str, Any]]] = {}
    report: dict[str, Any] = {}
    for label, tournament_id in lookups:
        try:
            posts = metaculus.list_posts(
                tournament_id, ["resolved"], extra={"forecaster_id": user_id, "include_descriptions": "false"}
            )
        except Exception as exc:  # noqa: BLE001 - scores are not critical
            logger.warning("score check (%s) failed: %s", label, type(exc).__name__)
            report[label] = type(exc).__name__
            continue
        hits = 0
        for post in posts:
            matched = False
            for qjson in _questions_in_post(post):
                try:
                    qid = int(qjson.get("id"))
                except (TypeError, ValueError):
                    continue
                if qid not in waiting or not (_has_resolution(qjson) or str(qjson.get("status")).lower() == "resolved"):
                    continue
                hits += 1
                matched = True
                known = candidates.get(qid)
                if known is None or (not _complete(known[1]) and _complete(qjson)):
                    candidates[qid] = (post.get("id"), qjson)
            if not matched and unmatched is not None and sum(1 for line in unmatched if line.startswith(label)) < 3:
                unmatched.append(f"{label}: {_describe_post(post, waiting)}")
        report[label] = (len(posts), hits)

    found: dict[int, dict[str, Any]] = {}
    reads = 0
    for qid, (post_id, qjson) in sorted(candidates.items()):
        if not _complete(qjson) and reads < max_reads:
            reads += 1
            try:
                post = metaculus.get_post(post_id or waiting[qid].get("post_id"))
                detail = next((q for q in _questions_in_post(post) if str(q.get("id")) == str(qid)), None)
            except Exception as exc:  # noqa: BLE001
                logger.warning("score check: question %s could not be read: %s", qid, type(exc).__name__)
                detail = None
            if detail is not None and _has_resolution(detail):
                qjson = detail
        if _has_resolution(qjson):
            found[qid] = qjson
    report["read one by one"] = (reads, sum(1 for q in found.values() if _complete(q)))
    return found, report


def _has_resolution(qjson: dict[str, Any]) -> bool:
    return qjson.get("resolution") not in (None, "")


def _complete(qjson: dict[str, Any]) -> bool:
    """Resolution and a score of ours: nothing more to read for this question."""
    return _has_resolution(qjson) and _score_value({"scores": _scores_in(qjson)}) is not None


def _describe_post(post: dict[str, Any], waiting: dict[int, dict[str, Any]]) -> str:
    """Shape of a resolved post that matched nothing we wait for (ids, status, resolution; no content)."""
    parts = []
    for qjson in _questions_in_post(post):
        qid = qjson.get("id")
        known = "waited for" if str(qid).isdigit() and int(qid) in waiting else "not waited for"
        parts.append(f"question {qid} ({known}), status {qjson.get('status')!r}, resolution {qjson.get('resolution')!r}")
    if not parts:
        parts.append("no question found, keys " + ",".join(sorted(str(k) for k in post.keys()))[:300])
    return f"post {post.get('id')}: " + "; ".join(parts[:4])


def _scores_in(qjson: dict[str, Any]) -> dict[str, Any]:
    return dict((qjson.get("my_forecasts") or {}).get("score_data") or {})


def update_scores(state: State, metaculus: Any, cfg: Config, now: datetime, force: bool = False) -> int:
    """Fetch resolutions and our scores for questions we forecast. Rate limited."""
    meta = state.load_json("meta.json", {})
    last = parse_iso(meta.get("last_score_check"))
    if not force and last is not None and now - last < SCORE_CHECK_EVERY:
        return 0
    waiting = awaiting_scores(state, now)
    updated = 0
    if waiting:
        user_id = meta.get("bot_user_id")
        if not user_id:
            me = metaculus.me()
            user_id = me.get("id")
            meta["bot_user_id"] = user_id
            meta["bot_username"] = me.get("username")
        found, report = find_resolved(metaculus, cfg, user_id, waiting)
        for qid, qjson in found.items():
            rec = waiting[qid]
            scores = _scores_in(qjson)
            changed = not rec.get("resolved") or (scores and scores != (rec.get("scores") or {}))
            if not changed:
                continue
            if not rec.get("resolved"):
                rec["resolution_seen"] = iso(now)
            rec["resolved"] = True
            rec["resolution"] = qjson.get("resolution")
            rec["resolve_time"] = qjson.get("actual_resolve_time")
            rec["scores"] = scores
            state.save_question(rec)
            updated += 1
        reads = report.pop("read one by one", (0, 0))
        logger.info(
            "score check: %d question(s) waited for a resolution or score, %d updated (%s; %d read one by one)",
            len(waiting), updated,
            "; ".join(f"{k}: {v[0]} posts, {v[1]} found" if isinstance(v, tuple) else f"{k}: {v}" for k, v in report.items()),
            reads[0],
        )
    meta["last_score_check"] = iso(now)
    state.save_json("meta.json", meta)
    return updated


def score_lookup_report(state: State, metaculus: Any, cfg: Config, now: datetime, samples: int = 3) -> list[str]:
    """Read-only: what the score check would find right now, for the online check.

    For a few closed questions that are past their scheduled resolution and were not
    found, it also reads the question itself: has Metaculus resolved it, and which
    project holds it now? Nothing is written, and nothing about an open question or
    about a forecast is reported.
    """
    meta = state.load_json("meta.json", {})
    user_id = meta.get("bot_user_id") or metaculus.me().get("id")
    waiting = awaiting_scores(state, now)

    def is_due(rec: dict[str, Any]) -> bool:
        close = parse_iso(rec.get("close_time"))
        due = parse_iso(rec.get("scheduled_resolve_time"))
        return not rec.get("resolved") and close is not None and close < now and due is not None and due < now

    due = {qid: rec for qid, rec in waiting.items() if is_due(rec)}
    unmatched: list[str] = []
    found, report = find_resolved(metaculus, cfg, user_id, waiting, unmatched, max_reads=samples)
    with_score = sum(1 for q in found.values() if _complete(q))
    reads = report.pop("read one by one", (0, 0))
    lines = [
        f"scores: {len(waiting)} forecast question(s) without a resolution or score on record, {len(due)} of them past "
        f"their scheduled resolution"
    ]
    for label, result in report.items():
        if isinstance(result, tuple):
            lines.append(f"scores: lookup {label}: {result[0]} resolved post(s), {result[1]} of the questions waited for")
        else:
            lines.append(f"scores: lookup {label}: FAILED {result}")
    lines.append(
        f"scores: {reads[0]} question(s) read one by one (at most {samples} in this check); "
        f"with a resolution: {len(found)}, with a score as well: {with_score}"
    )
    for qid, qjson in sorted(found.items())[:samples]:
        scores = _scores_in(qjson)
        lines.append(
            f"scores: question {qid}: resolution {qjson.get('resolution')!r}, score fields "
            + (", ".join(f"{k}={v}" for k, v in sorted(scores.items())) or "none")
        )
    lines += [f"scores: returned without a match, {line}" for line in unmatched]
    shown: dict[str, int] = {}
    for rec in sorted((r for qid, r in due.items() if qid not in found), key=lambda r: str(r.get("scheduled_resolve_time"))):
        key = str(rec.get("tournament"))
        if shown.get(key, 0) >= samples:
            continue
        shown[key] = shown.get(key, 0) + 1
        try:
            post = metaculus.get_post(rec["post_id"])
        except Exception as exc:  # noqa: BLE001
            lines.append(f"scores: question {rec['question_id']} ({key}): could not be read ({type(exc).__name__})")
            continue
        qjson = next((q for q in _questions_in_post(post) if str(q.get("id")) == str(rec["question_id"])), {})
        project = ((post.get("projects") or {}).get("default_project") or {})
        lines.append(
            f"scores: question {rec['question_id']} ({key}), due {str(rec.get('scheduled_resolve_time'))[:10]}: "
            f"status {qjson.get('status')!r}, resolution {qjson.get('resolution')!r}, "
            f"project {project.get('slug') or project.get('id')!r}"
        )
    return lines


def note_go_live(state: State, now: datetime) -> None:
    meta = state.load_json("meta.json", {})
    if not meta.get("go_live"):
        meta["go_live"] = iso(now)
        state.save_json("meta.json", meta)


def find_unseen_missed(state: State, metaculus: Any, cfg: Config, now: datetime) -> list[int]:
    """Questions that opened and closed after go-live without the bot ever seeing them."""
    meta = state.load_json("meta.json", {})
    go_live = parse_iso(meta.get("go_live"))
    user_id = meta.get("bot_user_id")
    if go_live is None or not user_id:
        return []
    known = {int(r["question_id"]) for r in state.all_questions()}
    found: list[int] = []
    for t in cfg.tournaments:
        if not t.enabled:
            continue
        posts = metaculus.list_posts(
            t.id,
            ["closed", "resolved"],
            extra={"not_forecaster_id": user_id, "open_time__gt": go_live.strftime("%Y-%m-%dT%H:%M:%SZ")},
        )
        for post in posts:
            for qjson in _questions_in_post(post):
                qid = qjson.get("id")
                opened = parse_iso(qjson.get("open_time"))
                if qid is None or int(qid) in known or opened is None or opened < go_live:
                    continue
                state.save_question(
                    {
                        "question_id": int(qid),
                        "post_id": post.get("id"),
                        "url": f"https://www.metaculus.com/questions/{post.get('id')}",
                        "tournament": t.key,
                        "type": qjson.get("type"),
                        "open_time": qjson.get("open_time"),
                        "close_time": qjson.get("scheduled_close_time"),
                        "first_seen": iso(now),
                        "status": "missed",
                        "attempts": 0,
                        "last_error": "never seen while open",
                    }
                )
                found.append(int(qid))
    return found


def periodic_checks(state: State, metaculus: Any, cfg: Config, now: datetime, force: bool = False) -> tuple[int, list[int]]:
    """Scores and missed questions, at most every few hours. Returns (scores updated, newly found missed ids)."""
    meta = state.load_json("meta.json", {})
    last = parse_iso(meta.get("last_score_check"))
    if not force and last is not None and now - last < SCORE_CHECK_EVERY:
        return 0, []
    if not meta.get("bot_user_id"):
        me = metaculus.me()
        meta["bot_user_id"] = me.get("id")
        meta["bot_username"] = me.get("username")
        state.save_json("meta.json", meta)
    scored = update_scores(state, metaculus, cfg, now, force=True)
    try:
        unseen = find_unseen_missed(state, metaculus, cfg, now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("check for unseen questions failed: %s", type(exc).__name__)
        unseen = []
    try:
        from . import standing

        standing.update(state, metaculus, cfg, now)
    except Exception as exc:  # noqa: BLE001 - the leaderboards are for the report, not for forecasting
        logger.warning("reading the leaderboards failed: %s", type(exc).__name__)
    return scored, unseen


def _questions_in_post(post: dict[str, Any]) -> list[dict[str, Any]]:
    if post.get("question"):
        return [post["question"]]
    group = post.get("group_of_questions")
    if group:
        return list(group.get("questions", []))
    return []


def _score_value(rec: dict[str, Any]) -> float | None:
    scores = rec.get("scores") or {}
    for key in ("spot_peer_score", "peer_score"):
        if scores.get(key) is not None:
            return float(scores[key])
    return None


def build_status(state: State, brake: Brake, alarms: Alarms, cfg: Config, now: datetime, run_info: dict[str, Any]) -> dict[str, Any]:
    records = state.all_questions()
    per_tournament: dict[str, dict[str, Any]] = {}
    for rec in records:
        key = rec.get("tournament", "?")
        bucket = per_tournament.setdefault(
            key,
            {"forecasted": 0, "missed": 0, "failed": 0, "unsupported": 0, "open": 0, "resolved": 0,
             "score_sum": 0.0, "scored": 0, "cost_usd": 0.0},
        )
        status = rec.get("status")
        if status == "forecasted":
            bucket["forecasted"] += 1
        elif status == "missed":
            bucket["missed"] += 1
        elif status == "unsupported":
            bucket["unsupported"] += 1
        elif status in OPEN_STATUSES:
            bucket["failed" if status == "failed" else "open"] += 1
        bucket["cost_usd"] += float(rec.get("cost_usd") or 0.0)
        if rec.get("resolved"):
            bucket["resolved"] += 1
            score = _score_value(rec)
            if score is not None:
                bucket["score_sum"] += score
                bucket["scored"] += 1
    for bucket in per_tournament.values():
        bucket["cost_usd"] = round(bucket["cost_usd"], 2)
        bucket["score_sum"] = round(bucket["score_sum"], 1)
        bucket["score_avg"] = round(bucket["score_sum"] / bucket["scored"], 2) if bucket["scored"] else None
    # The newest forecast on record, not "now": a status written by a run that forecast
    # nothing (housekeeping, an idle run) must not move this time.
    stamps = [
        parse_iso(rec.get("forecast_ts"))
        for rec in records
        if rec.get("status") == "forecasted" and rec.get("tournament") != "test"
    ]
    stamps = [s for s in stamps if s is not None]
    last_forecast = iso(max(stamps)) if stamps else state.load_json("status.json", {}).get("last_forecast_ts")
    return {
        "updated": iso(now),
        "live": bool(cfg.live),
        "last_run": run_info,
        "last_forecast_ts": last_forecast,
        "budget": brake.summary(now),
        "tournaments": per_tournament,
        "alarms": {k: {"title": v.get("title"), "since": v.get("first_seen"), "issue": v.get("issue")} for k, v in alarms.active().items()},
        "credit_notice": state.load_json("meta.json", {}).get("credit_notice"),
        "standing": state.load_json("standing.json", None),
        "config": {
            "tiers": [t.name for t in cfg.tiers],
            "tournaments": [t.key for t in cfg.tournaments if t.enabled],
            "p_min": cfg.p_min,
            "p_max": cfg.p_max,
        },
    }


def status_markdown(status: dict[str, Any]) -> str:
    b = status["budget"]
    lines = [
        "# Bot status",
        "",
        f"Updated: {status['updated']}",
        f"Last forecast submitted: {status.get('last_forecast_ts') or 'none yet'}",
        "",
    ]
    idle = (status.get("last_run") or {}).get("mode")
    if status.get("live") is False:
        lines += ["**Not live:** forecasting on tournament questions is switched off (`live = false` in `config.toml`).", ""]
    elif idle == "paused":
        lines += ["**Paused:** the repository variable `BOT_PAUSED` is set.", ""]
    lines += [
        "## Budget (current billing cycle)",
        "",
        f"- Cycle: {b['cycle_start']} to {b['cycle_end']} ({b['days_left']} days left)",
        f"- Spent: ${b['spent_usd']:.2f} of ${b['budget_usd']:.2f} (remaining ${b['remaining_usd']:.2f})",
    ]
    if b.get("month_limit_usd"):
        refused = b.get("month_limit_refused_at")
        lines.append(
            f"- Calendar month {b.get('month')}: spent ${b.get('month_spent_usd', 0.0):.2f} of the provider's "
            f"limit of ${b['month_limit_usd']:.2f} per calendar month"
            + (
                f"; the provider refused requests in this month, first at {refused}, "
                f"last at {b.get('month_limit_refused_last') or refused}"
                if refused
                else ""
            )
        )
    lines += [
        "- Expected further questions this cycle: "
        + (", ".join(f"{k}: {v}" for k, v in b["expected_questions"].items()) or "n/a"),
        "- Average cost per question by tier: " + ", ".join(f"{k} ${v:.2f}" for k, v in b["tier_costs_usd"].items()),
        "",
        "## Questions",
        "",
        "| Tournament | Forecast | Missed | Failed/open | Resolved | Score sum | Score avg | Cost |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for key, t in sorted(status["tournaments"].items()):
        avg = "-" if t["score_avg"] is None else f"{t['score_avg']:.1f}"
        lines.append(
            f"| {key} | {t['forecasted']} | {t['missed']} | {t['failed'] + t['open']} | {t['resolved']} | "
            f"{t['score_sum']:.1f} | {avg} | ${t['cost_usd']:.2f} |"
        )
    lines += ["", "## Alarms", ""]
    if status["alarms"]:
        for key, a in status["alarms"].items():
            issue = f" (issue #{a['issue']})" if a.get("issue") else ""
            lines.append(f"- {a['title']}{issue}, since {a['since']}")
    else:
        lines.append("None.")
    from . import standing
    from .notice import status_line

    standing_lines = standing.lines(status.get("standing"))
    if standing_lines:
        lines += ["", f"## Standing (leaderboards read {(status.get('standing') or {}).get('updated')})", ""]
        lines += standing_lines
    notice_line = status_line(status.get("credit_notice"))
    if notice_line:
        lines += ["", "## Notices", "", notice_line]
    run = status.get("last_run") or {}
    lines += ["", "## Last run", ""]
    if run.get("mode") in ("not live", "paused"):
        lines += [f"- Nothing done: {run.get('mode')}.", ""]
    else:
        lines += [
            f"- Mode: {run.get('mode')}, open questions seen: {run.get('seen')}, forecast now: {run.get('forecasted')}, "
            f"failed: {run.get('failed')}, spend: ${run.get('usd', 0):.2f}, duration: {run.get('seconds', 0):.0f}s",
            "",
        ]
    return "\n".join(lines)
