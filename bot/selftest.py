"""Offline self-test: runs the complete pipeline on synthetic questions of every type
with a fake model and a fake Metaculus. No network, no keys, no cost. The scheduled
workflow runs it before every forecasting round, so a broken change cannot forecast."""

from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timezone

from .aggregate import aggregate, validate_final
from .alarm import Alarms
from .budget import Brake
from .config import load_config
from .fakes import FakeLLM, FakeMetaculus, canned_answer, sample_questions
from .forecast import finalise_value, interpret
from .numeric import validate_cdf
from .pipeline import Context, new_record, process_question
from .pricing import price_for
from .state import State

UTC = timezone.utc


def run_selftest() -> int:
    problems: list[str] = []

    def check(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    cfg = load_config()
    for alias, model in cfg.models.items():
        try:
            price_for(model)
        except KeyError:
            problems.append(f"no price for model {model} ({alias})")

    now = datetime.now(UTC)
    questions = sample_questions(now)
    types = {q.qtype for q in questions}
    check(types == {"binary", "multiple_choice", "numeric", "discrete", "date"}, f"sample types incomplete: {types}")

    # 1. parsing and distributions for every question type
    for q in questions:
        parsed = interpret(q, canned_answer(q))
        check(parsed is not None, f"{q.title}: canned answer not parsed")
        if parsed is None:
            continue
        value, _ = finalise_value(q, parsed[0])
        if q.is_continuous:
            try:
                validate_cdf(q, value)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{q.title}: {exc}")

    # 2. whole pipeline with fakes, including the sealed record
    async def pipeline() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = State(tmp, seal_secret="selftest")
            metaculus = FakeMetaculus(questions)
            ctx = Context(
                cfg=cfg, state=state, brake=Brake(cfg, state), alarms=Alarms(state),
                llm=None, metaculus=metaculus, publish=True,
            )
            ctx.alarms.repo = None  # never talk to GitHub from a self-test
            ctx.llm = FakeLLM(on_spend=ctx.on_spend, questions=questions)
            for q in questions:
                record = new_record(q)
                outcome = await process_question(ctx, q, record)
                check(outcome.get("result") == "forecasted", f"{q.title}: {outcome}")
                check(q.question_id in metaculus.forecasts, f"{q.title}: nothing submitted")
                check(bool(metaculus.comments.get(q.post_id)), f"{q.title}: no comment")
                check(state.read_sealed(q.question_id) is not None, f"{q.title}: detail not sealed")
            check(state.spent_between(datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC)) > 0, "nothing in the ledger")

    asyncio.run(pipeline())

    if problems:
        print("SELFTEST FAILED")
        for p in problems:
            print(" -", p)
        return 1
    print(f"selftest ok: {len(questions)} synthetic questions, all types, pipeline and ledger")
    return 0
