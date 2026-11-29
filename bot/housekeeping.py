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


def update_scores(state: State, metaculus: Any, cfg: Config, now: datetime, force: bool = False) -> int:
    """Fetch resolutions and our scores for questions we forecast. Rate limited."""
    meta = state.load_json("meta.json", {})
    last = parse_iso(meta.get("last_score_check"))
    if not force and last is not None and now - last < SCORE_CHECK_EVERY:
        return 0
    pending = {
        int(r["question_id"]): r
        for r in state.all_questions()
        if r.get("status") == "forecasted" and not r.get("resolved")
    }
    updated = 0
    if pending:
        user_id = meta.get("bot_user_id")
        if not user_id:
            me = metaculus.me()
            user_id = me.get("id")
            meta["bot_user_id"] = user_id
            meta["bot_username"] = me.get("username")
        tournaments = sorted({r.get("tournament") for r in pending.values() if r.get("tournament")})
        for key in tournaments:
            t = cfg.tournament(key)
            tournament_id = t.id if t else (cfg.test_tournament if key == "test" else key)
            try:
                posts = metaculus.list_posts(tournament_id, ["resolved"], extra={"forecaster_id": user_id})
            except Exception as exc:  # noqa: BLE001 - scores are not critical
                logger.warning("score check for %s failed: %s", key, type(exc).__name__)
                continue
            for post in posts:
                for qjson in _questions_in_post(post):
                    rec = pending.get(int(qjson.get("id", -1)))
                    if rec is None or qjson.get("resolution") in (None, ""):
                        continue
                    rec["resolved"] = True
                    rec["resolution"] = qjson.get("resolution")
                    rec["resolve_time"] = qjson.get("actual_resolve_time")
                    my = qjson.get("my_forecasts") or {}
                    rec["scores"] = my.get("score_data") or {}
                    state.save_question(rec)
                    updated += 1
    meta["last_score_check"] = iso(now)
    state.save_json("meta.json", meta)
    return updated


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
    previous = state.load_json("status.json", {})
    last_forecast = previous.get("last_forecast_ts")
    if run_info.get("forecasted"):
        last_forecast = iso(now)
    return {
        "updated": iso(now),
        "live": bool(cfg.live),
        "last_run": run_info,
        "last_forecast_ts": last_forecast,
        "budget": brake.summary(now),
        "tournaments": per_tournament,
        "alarms": {k: {"title": v.get("title"), "since": v.get("first_seen"), "issue": v.get("issue")} for k, v in alarms.active().items()},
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
