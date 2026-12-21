"""Closed questions as the models were shown them, for comparisons outside the tournament.

A change of method is cheaper to judge before it runs in the tournament: take questions
whose forecasting window has closed and whose outcome is not known yet, let two methods
forecast them at the same time, and compare the forecasts once the questions resolve.
This module prepares the material. It reads the state directory only; it never contacts
Metaculus and never touches a question that is still open.

    python -m bot.bench export --out DIR [--resolves-after 2026-12-28] [--closed-after 2026-12-01]
                               [--tournament KEY] [--sample N --seed S]

writes one folder per question with `question.txt` (the question block of the bot's
prompts, dated now) and `task.txt` (the answer format the bot asks for), and `index.json`
with one entry per question (id, tournament, type, closing and resolution time). The
forecast the bot submitted, its research and its reasoning are not exported.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from .forecast import question_block, task_block
from .questions import Q, from_stored
from .state import State, iso, parse_iso, utcnow


def candidates(
    state: State,
    now: datetime,
    *,
    resolves_after: datetime | None = None,
    closed_after: datetime | None = None,
    tournament: str | None = None,
) -> list[tuple[dict[str, Any], Q]]:
    """Forecast questions that have closed, have no resolution on record and whose details
    carry the question's text, oldest first."""
    found: list[tuple[dict[str, Any], Q]] = []
    for rec in state.all_questions():
        close = parse_iso(rec.get("close_time"))
        if close is None or close >= now or rec.get("sealed") or rec.get("status") != "forecasted":
            continue
        if rec.get("tournament") == "test" or rec.get("resolution") not in (None, ""):
            continue
        if tournament and rec.get("tournament") != tournament:
            continue
        if closed_after and close < closed_after:
            continue
        resolve = parse_iso(rec.get("scheduled_resolve_time"))
        if resolves_after and (resolve is None or resolve < resolves_after):
            continue
        detail = state.load_json(f"details/{int(rec['question_id'])}.json", None)
        text = detail.get("question") if isinstance(detail, dict) else None
        if not isinstance(text, dict) or not (text.get("resolution_criteria") or text.get("background")):
            continue  # without the question's own text there is nothing to show a model
        found.append((rec, from_stored(detail["question"])))
    found.sort(key=lambda pair: (pair[0].get("close_time") or "", int(pair[0]["question_id"])))
    return found


def export(pairs: list[tuple[dict[str, Any], Q]], out: Path, now: datetime) -> list[dict[str, Any]]:
    index = []
    for rec, q in pairs:
        folder = out / str(q.question_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "question.txt").write_text(question_block(q, now) + "\n", encoding="utf-8")
        (folder / "task.txt").write_text(task_block(q) + "\n", encoding="utf-8")
        index.append({
            "question_id": q.question_id,
            "tournament": rec.get("tournament"),
            "type": q.qtype,
            "close_time": rec.get("close_time"),
            "scheduled_resolve_time": rec.get("scheduled_resolve_time"),
            "exported": iso(now),
        })
    (out / "index.json").write_text(json.dumps(index, indent=1) + "\n", encoding="utf-8")
    return index


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bot.bench")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("export")
    p.add_argument("--out", required=True)
    p.add_argument("--resolves-after", default=None, help="only questions scheduled to resolve on or after this day")
    p.add_argument("--closed-after", default=None, help="only questions that closed on or after this day")
    p.add_argument("--tournament", default=None)
    p.add_argument("--sample", type=int, default=None, help="a random sample of this many questions")
    p.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)

    now = utcnow()
    state = State(os.getenv("BOT_STATE_DIR") or "state", seal_secret=None)
    pairs = candidates(
        state, now,
        resolves_after=parse_iso(args.resolves_after),
        closed_after=parse_iso(args.closed_after),
        tournament=args.tournament,
    )
    if args.sample is not None and args.sample < len(pairs):
        chosen = random.Random(args.seed).sample(range(len(pairs)), args.sample)
        pairs = [pairs[i] for i in sorted(chosen)]
    index = export(pairs, Path(args.out), now)
    kinds: dict[str, int] = {}
    for entry in index:
        kinds[entry["type"]] = kinds.get(entry["type"], 0) + 1
    print(f"exported {len(index)} questions to {args.out}: " + ", ".join(f"{n} {k}" for k, n in sorted(kinds.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
