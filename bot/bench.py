"""Closed questions as the models were shown them, for comparisons outside the tournament.

A change of method is cheaper to judge before it runs in the tournament: take questions
whose forecasting window has closed and whose outcome is not known yet, let two methods
forecast them at the same time, and compare the forecasts once the questions resolve.
This module prepares the material. It reads the state directory only; it never contacts
Metaculus and never touches a question that is still open.

    python -m bot.bench export --out DIR [--resolves-after 2026-12-28] [--closed-after 2026-12-01]
                               [--tournament KEY] [--sample N --seed S]

writes one folder per question with `question.txt` (the question block of the bot's
prompts, dated now), `task.txt` (the answer format the bot asks for), `research_prompt.txt`
(the bot's instruction to its research model with the question and a search budget) and
`forecast_head.txt` (the bot's instruction to its forecaster), and `index.json` with one
entry per question (id, address, tournament, type, closing and resolution time). The
forecast the bot submitted, its research and its reasoning are not exported.

Changes that concern only the forecast (prompts, the forecasting model, how runs are
combined) need no waiting: questions that have resolved are forecast again from the
research report the bot stored at the time, without web access, and scored at once.

    python -m bot.bench replay --out DIR [--model fable] [--sample N --seed S] [--tournament KEY]
    python -m bot.bench score --dir DIR [--answer answer.txt] [--model fable]

`replay` writes `prompt.txt` per resolved question: the bot's forecasting prompt with the
question and the stored research report, dated as on the day of the forecast. Only
questions with a usable run of the named model are taken, so that there is a run to
compare with. `score` reads one answer file per question, in the format the prompt asks
for, and prints what it would have scored next to the stored run of that model. With
`--against OTHER.txt` it compares two answer files instead, which is how two methods
that forecast the same closed questions at the same time are judged once the
questions have resolved (the folder written by `export` serves for this).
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

from . import analyze, prompts
from .forecast import finalise_value, forecast_user_prompt, interpret, question_block, task_block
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


def export(
    pairs: list[tuple[dict[str, Any], Q]], out: Path, now: datetime, searches: int = 8, fetches: int = 3
) -> list[dict[str, Any]]:
    index = []
    for rec, q in pairs:
        folder = out / str(q.question_id)
        folder.mkdir(parents=True, exist_ok=True)
        block = question_block(q, now)
        (folder / "question.txt").write_text(block + "\n", encoding="utf-8")
        (folder / "task.txt").write_text(task_block(q) + "\n", encoding="utf-8")
        # the two instructions of the bot, for whoever plays its research and its forecaster
        (folder / "research_prompt.txt").write_text(
            prompts.RESEARCH_SYSTEM + "\n" + block
            + f"\n\nSEARCH BUDGET: up to {searches} web searches and {fetches} page fetches.\n", encoding="utf-8")
        (folder / "forecast_head.txt").write_text(prompts.FORECAST_SYSTEM, encoding="utf-8")
        index.append({
            "question_id": q.question_id,
            "url": rec.get("url") or q.url,
            "tournament": rec.get("tournament"),
            "type": q.qtype,
            "close_time": rec.get("close_time"),
            "scheduled_resolve_time": rec.get("scheduled_resolve_time"),
            "exported": iso(now),
        })
    (out / "index.json").write_text(json.dumps(index, indent=1) + "\n", encoding="utf-8")
    return index


def _stored_run(detail: dict[str, Any], model: str) -> dict[str, Any] | None:
    """The first usable run of a model whose name contains `model`."""
    return next((r for r in detail.get("runs") or [] if r.get("ok") and model in str(r.get("model"))), None)


def resolved(state: State, model: str, tournament: str | None = None) -> list[tuple[dict[str, Any], dict[str, Any], Q]]:
    """Resolved questions whose details carry the question's text, a research report and
    a usable run of the model."""
    found = []
    for rec in state.all_questions():
        if rec.get("tournament") == "test" or rec.get("resolution") in (None, "") or rec.get("sealed"):
            continue
        if tournament and rec.get("tournament") != tournament:
            continue
        detail = state.load_json(f"details/{int(rec['question_id'])}.json", None)
        text = detail.get("question") if isinstance(detail, dict) else None
        if not isinstance(text, dict) or not (text.get("resolution_criteria") or text.get("background")):
            continue
        if not (detail.get("research") or {}).get("report") or _stored_run(detail, model) is None:
            continue
        found.append((rec, detail, from_stored(text)))
    found.sort(key=lambda item: int(item[0]["question_id"]))
    return found


def replay(items: list[tuple[dict[str, Any], dict[str, Any], Q]], out: Path) -> list[dict[str, Any]]:
    index = []
    for rec, detail, q in items:
        then = parse_iso(rec.get("forecast_ts")) or parse_iso(rec.get("close_time"))
        folder = out / str(q.question_id)
        folder.mkdir(parents=True, exist_ok=True)
        text = prompts.FORECAST_SYSTEM + "\n" + forecast_user_prompt(q, detail["research"]["report"], then)
        (folder / "prompt.txt").write_text(text + "\n", encoding="utf-8")
        index.append({"question_id": q.question_id, "tournament": rec.get("tournament"), "type": q.qtype, "dated": iso(then)})
    (out / "index.json").write_text(json.dumps(index, indent=1) + "\n", encoding="utf-8")
    return index


def _read_answer(q: Q, path: Path) -> Any:
    parsed = interpret(q, path.read_text(encoding="utf-8"))
    if parsed is None:
        raise ValueError("no final answer in the requested format")
    return finalise_value(q, parsed[0])[0]


def score(
    state: State, folder: Path, answer: str, model: str, against: str | None = None
) -> tuple[list[dict[str, Any]], list[str]]:
    """Points of each answer relative to the stored run of the model on the same question,
    or, with `against`, relative to a second answer file in the same folder."""
    rows: list[dict[str, Any]] = []
    problems: list[str] = []
    for entry in json.loads((folder / "index.json").read_text(encoding="utf-8")):
        qid = int(entry["question_id"])
        rec = state.load_question(qid) or {}
        detail = state.load_json(f"details/{qid}.json", None) or {}
        path = folder / str(qid) / answer
        if not path.exists():
            problems.append(f"{qid}: no answer")
            continue
        stored = _stored_run(detail, model) if against is None else None
        resolution = analyze._clean(rec.get("resolution"))
        if not resolution:
            problems.append(f"{qid}: not resolved yet")
            continue
        if not isinstance(detail.get("question"), dict) or (against is None and stored is None):
            problems.append(f"{qid}: nothing to compare with")
            continue
        if against is not None and not (folder / str(qid) / against).exists():
            problems.append(f"{qid}: no answer to compare with")
            continue
        q = from_stored(detail["question"])
        try:
            value = _read_answer(q, path)
            reference = analyze.run_value(q.qtype, stored) if against is None else _read_answer(q, folder / str(qid) / against)
        except Exception as exc:  # noqa: BLE001 - one unreadable answer must not hide the others
            problems.append(f"{qid}: {type(exc).__name__}: {str(exc)[:80]}")
            continue
        p_answer = analyze.outcome_probability(q.qtype, value, resolution, detail)
        p_stored = analyze.outcome_probability(q.qtype, reference, resolution, detail)
        difference = analyze.points(p_answer, p_stored, q.qtype)
        if difference is None:
            problems.append(f"{qid}: not scorable (resolution {resolution[:20]!r})")
            continue
        rows.append({"question_id": qid, "type": q.qtype, "p_stored": p_stored, "p_answer": p_answer, "points": difference})
    return rows, problems


def _sample(items: list[Any], size: int | None, seed: int) -> list[Any]:
    if size is None or size >= len(items):
        return items
    chosen = random.Random(seed).sample(range(len(items)), size)
    return [items[i] for i in sorted(chosen)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bot.bench")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("replay")
    p.add_argument("--out", required=True)
    p.add_argument("--model", default="fable", help="part of the name of the model whose stored run is the comparison")
    p.add_argument("--tournament", default=None)
    p.add_argument("--sample", type=int, default=None)
    p.add_argument("--seed", type=int, default=0)
    p = sub.add_parser("score")
    p.add_argument("--dir", required=True)
    p.add_argument("--answer", default="answer.txt", help="name of the answer file in each question's folder")
    p.add_argument("--model", default="fable")
    p.add_argument("--against", default=None,
                   help="compare with this second answer file instead of the stored run (two methods on closed questions)")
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
    if args.command == "replay":
        items = _sample(resolved(state, args.model, args.tournament), args.sample, args.seed)
        index = replay(items, Path(args.out))
        print(f"wrote {len(index)} forecasting prompts to {args.out}")
        return 0
    if args.command == "score":
        rows, problems = score(state, Path(args.dir), args.answer, args.model, args.against)
        other = args.against or "stored"
        for row in rows:
            print(f"{row['question_id']:>8} {row['type']:16} {other} {row['p_stored']:.3f}  {args.answer} {row['p_answer']:.3f}  {row['points']:+7.1f}")
        values = [row["points"] for row in rows]
        if values:
            what = f"{args.answer} minus {args.against}" if args.against else "answers minus stored runs"
            print(f"{len(values)} questions: {what} {analyze.summary(values)} points per question")
        for line in problems:
            print("not scored: " + line)
        return 0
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
