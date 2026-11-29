import asyncio

from bot.alarm import Alarms
from bot.budget import Brake
from bot.config import load_config
from bot.fakes import FakeLLM, FakeMetaculus
from bot.pipeline import Context, new_record, process_question
from bot.probe import probe_questions
from bot.state import State


def test_practice_questions_cover_every_type_and_submit_nothing(tmp_path):
    cfg = load_config()
    questions = probe_questions()
    assert {q.qtype for q in questions} == {"binary", "multiple_choice", "numeric", "discrete", "date"}
    assert all(q.tournament == "probe" for q in questions)

    state = State(tmp_path, seal_secret=None)
    metaculus = FakeMetaculus([])
    ctx = Context(
        cfg=cfg, state=state, brake=Brake(cfg, state), alarms=Alarms(state), llm=None,
        metaculus=metaculus, publish=False, reforecast=True, show=True, max_tier="T1-lean",
    )
    ctx.alarms.repo = None
    ctx.llm = FakeLLM(on_spend=ctx.on_spend, questions=questions)

    async def go():
        return [await process_question(ctx, q, new_record(q)) for q in questions]

    outcomes = asyncio.run(go())
    assert [o["result"] for o in outcomes] == ["dry-run"] * len(questions)
    assert all(o.get("shown") for o in outcomes)
    assert metaculus.forecasts == {}
    assert ctx.brake.spent(__import__("bot.state", fromlist=["utcnow"]).utcnow()) > 0
