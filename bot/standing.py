"""Where the bot stands: the leaderboards of its tournaments, read through the Metaculus API.

Only totals per participant are read (rank, score, share of the prize pool). Nothing
about open questions or anybody's forecasts is touched.

A tournament pays its prize pool in proportion to the square of each participant's
score sum (negative sums count as zero), so the report shows the share that the current
scores would give, next to the scores of the leaders.
"""

from __future__ import annotations

import logging
import statistics
from datetime import datetime, timedelta
from typing import Any

from .config import Config
from .metaculus import MetaculusError
from .state import State, iso

logger = logging.getLogger("bot.standing")

FILE = "standing.json"
MIN_PAYOUT_USD = 50.0  # the tournament does not pay out smaller prizes


def round_slugs(cfg: Config, now: datetime, back: int = 3) -> list[str]:
    """Slugs of the latest MiniBench rounds. A round that is over becomes a tournament of
    its own, named after its first day."""
    days = cfg.minibench_round_days
    n = (now.date() - cfg.minibench_round_anchor).days // days
    return [
        f"minibench-{(cfg.minibench_round_anchor + timedelta(days=(n - i) * days)).isoformat()}"
        for i in range(back)
    ]


def targets(cfg: Config, now: datetime) -> list[str]:
    keys = [t.key for t in cfg.tournaments if t.enabled]
    return keys + [slug for slug in round_slugs(cfg, now) if slug not in keys]


def _number(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def summarize(project: dict[str, Any], board: dict[str, Any], user_id: Any, username: str | None) -> dict[str, Any]:
    """The few numbers that say where one participant stands on a leaderboard."""
    entries = [e for e in (board.get("entries") or []) if isinstance(e, dict)]
    rows = []
    for e in entries:
        user = e.get("user") or {}
        score = _number(e.get("score"))
        if score is None or e.get("excluded"):
            continue
        rows.append(
            {
                "user_id": user.get("id"),
                "username": user.get("username"),
                "is_bot": user.get("is_bot"),
                "score": score,
                "rank": e.get("rank"),
                "take": _number(e.get("take")),
                "percent_prize": _number(e.get("percent_prize")),
                "prize": _number(e.get("prize")),
                "coverage": _number(e.get("coverage")),
                "questions": e.get("contribution_count"),
            }
        )
    rows.sort(key=lambda r: -r["score"])
    pool = _number(board.get("prize_pool")) or _number(project.get("prize_pool"))
    takes = [max(r["score"], 0.0) ** 2 for r in rows]
    total_take = sum(takes)
    mine = None
    for index, r in enumerate(rows):
        if (user_id is not None and r["user_id"] == user_id) or (username and r["username"] == username):
            share = (takes[index] / total_take) if total_take > 0 else 0.0
            mine = dict(r, position=index + 1, share_by_scores=share)
            break
    scores = [r["score"] for r in rows]
    out: dict[str, Any] = {
        "project_id": project.get("id"),
        "name": project.get("name") or board.get("project_name"),
        "slug": project.get("slug"),
        "prize_pool_usd": pool,
        "finalized": board.get("finalized"),
        "score_type": board.get("score_type"),
        "participants": len(rows),
        "participants_with_positive_score": sum(1 for s in scores if s > 0),
        "best_score": scores[0] if scores else None,
        "third_score": scores[2] if len(scores) > 2 else None,
        "tenth_score": scores[9] if len(scores) > 9 else None,
        "median_score": statistics.median(scores) if scores else None,
        "top": [
            {
                "position": i + 1,
                "username": r["username"],
                "score": round(r["score"], 1),
                "questions": r["questions"],
                "share_by_scores": round(takes[i] / total_take, 4) if total_take > 0 else 0.0,
                "prize": r["prize"],
            }
            for i, r in enumerate(rows[:10])
        ],
        "mine": None,
    }
    if mine is not None:
        share = mine["share_by_scores"]
        out["mine"] = {
            "position": mine["position"],
            "rank": mine["rank"],
            "score": round(mine["score"], 1),
            "questions": mine["questions"],
            "coverage": mine["coverage"],
            "share_by_scores": round(share, 4),
            "prize_by_scores_usd": round(share * pool, 2) if pool else None,
            "prize_listed_usd": mine["prize"],
            "percent_prize_listed": mine["percent_prize"],
            "best_score_is_x_times_mine": round(scores[0] / mine["score"], 2) if mine["score"] > 0 else None,
        }
    return out


def read_one(metaculus: Any, key: str, user_id: Any, username: str | None) -> dict[str, Any] | None:
    """Project and leaderboard of one tournament, or None if it does not exist (yet)."""
    try:
        project = metaculus._get(f"projects/tournaments/{key}/")
    except MetaculusError as exc:
        logger.info("standing: no tournament %s (%s)", key, str(exc)[:80])
        return None
    if not isinstance(project, dict) or project.get("id") is None:
        logger.info("standing: unexpected answer for tournament %s: %s", key, str(project)[:200])
        return None
    try:
        board = metaculus._get(f"leaderboards/project/{project['id']}/")
    except MetaculusError as exc:
        logger.info("standing: no leaderboard for %s (%s)", key, str(exc)[:80])
        return None
    if isinstance(board, list):
        # a project can have several leaderboards; the primary one decides the prizes
        candidates = [b for b in board if isinstance(b, dict)]
        primary = [b for b in candidates if b.get("is_primary_leaderboard")]
        board = (primary or candidates or [None])[0]
    if not isinstance(board, dict):
        logger.info("standing: unexpected leaderboard for %s: %s", key, str(board)[:200])
        return None
    logger.info(
        "standing: %s project keys=%s board keys=%s entries=%s first entry keys=%s",
        key, sorted(project.keys())[:40], sorted(board.keys()),
        len(board.get("entries") or []), sorted(((board.get("entries") or [{}])[0] or {}).keys()),
    )
    return summarize(project, board, user_id, username)


def update(state: State, metaculus: Any, cfg: Config, now: datetime) -> dict[str, Any]:
    meta = state.load_json("meta.json", {})
    user_id, username = meta.get("bot_user_id"), meta.get("bot_username")
    boards: dict[str, Any] = {}
    for key in targets(cfg, now):
        found = read_one(metaculus, key, user_id, username)
        if found is not None:
            boards[key] = found
    result = {"updated": iso(now), "boards": boards}
    if boards:
        state.save_json(FILE, result)
    return result


def lines(result: dict[str, Any] | None) -> list[str]:
    """Lines for STATUS.md and the log."""
    out: list[str] = []
    for key, b in ((result or {}).get("boards") or {}).items():
        pool = b.get("prize_pool_usd")
        head = (
            f"- {b.get('name') or key}: {b.get('participants')} participants with a score"
            + (f", prize pool ${pool:,.0f}" if pool else "")
            + (", final" if b.get("finalized") else ", running")
        )
        mine = b.get("mine")
        if not mine:
            out.append(head + "; the bot is not on the leaderboard")
            continue
        prize = mine.get("prize_listed_usd")
        by_scores = mine.get("prize_by_scores_usd")
        money = (
            f"prize listed ${prize:,.2f}" if prize
            else (f"share by current scores {mine['share_by_scores']:.1%}" + (f" = ${by_scores:,.0f}" if by_scores is not None else ""))
        )
        if not prize and by_scores is not None and by_scores < MIN_PAYOUT_USD:
            money += f" (below the minimum payout of ${MIN_PAYOUT_USD:.0f})"
        out.append(
            head
            + f"; the bot is number {mine['position']} with {mine['score']:.1f} points on {mine.get('questions')} questions; "
            + f"best {b.get('best_score'):.1f}, third {b.get('third_score') or 0:.1f}, tenth {b.get('tenth_score') or 0:.1f}, "
            + f"median {b.get('median_score'):.1f}; {money}"
        )
    return out
