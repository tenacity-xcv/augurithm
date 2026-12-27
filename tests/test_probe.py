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


def test_research_retries_the_same_model_once_when_it_did_not_search(tmp_path):
    from bot.config import ResearchSpec
    from bot.forecast import run_research
    from bot.llm import LLMResult, Usage
    from bot.state import utcnow

    cfg = load_config()
    q = probe_questions()[0]
    calls = []

    class Lazy:
        async def call(self, *, model, **kwargs):
            calls.append(model)
            if len(calls) == 1:  # first answer: a plan instead of a report, no search
                return LLMResult(text="I will search for the latest decision.", stop_reason="end_turn",
                                 model=model, usage=Usage(), usd=0.01)
            return LLMResult(text="<report>CURRENT STATE\n" + "fact " * 80 + "</report>", stop_reason="end_turn",
                             model=model, usage=Usage(), usd=0.1, search_queries=["a", "b"])

    spec = ResearchSpec("sonnet", 8, 3, "high")
    research = asyncio.run(run_research(Lazy(), cfg, q, spec, utcnow(), {}))
    assert research.ok
    assert calls == [cfg.model_id("sonnet"), cfg.model_id("sonnet")]  # retried, no fallback to the small model
    assert abs(research.usd - 0.11) < 1e-9


def test_research_goes_on_with_the_cached_page_fetch_when_the_api_rejects_the_fresh_one(tmp_path):
    from bot.config import ResearchSpec
    from bot.forecast import run_research
    from bot.llm import LLMRequestRejected, LLMResult, Usage
    from bot.state import utcnow

    cfg = load_config()
    q = probe_questions()[0]
    seen = []

    class OldApi:
        async def call(self, *, model, tools, **kwargs):
            fetch = next(t for t in tools if t["name"] == "web_fetch")
            seen.append((model, fetch["type"], fetch.get("use_cache")))
            if "use_cache" in fetch:
                raise LLMRequestRejected("bad request: tools.1: Input tag 'web_fetch_20260309' found using 'type' does not match")
            return LLMResult(text="<report>CURRENT STATE\n" + "fact " * 80 + "</report>", stop_reason="end_turn",
                             model=model, usage=Usage(), usd=0.1, search_queries=["a"],
                             fetches=[{"url": "https://example.org", "ok": True, "chars": 10}])

    research = asyncio.run(run_research(OldApi(), cfg, q, ResearchSpec("sonnet", 8, 3, "high"), utcnow(), {}))
    assert research.ok and research.fresh_pages is False
    assert research.fetches == [{"url": "https://example.org", "ok": True, "chars": 10}]
    # the same model again with the first version of the tool, not the small model and not no research
    assert seen == [(cfg.model_id("sonnet"), "web_fetch_20260309", False), (cfg.model_id("sonnet"), "web_fetch_20250910", None)]


def test_the_cached_page_fetch_is_only_for_a_request_the_api_did_not_take(tmp_path):
    from bot.config import ResearchSpec
    from bot.forecast import run_research
    from bot.llm import LLMError, LLMRequestRejected, LLMResult, LLMTransientError, Usage
    from bot.state import utcnow

    cfg = load_config()
    q = probe_questions()[0]
    spec = ResearchSpec("sonnet", 8, 3, "high")
    report = LLMResult(text="<report>CURRENT STATE\n" + "fact " * 80 + "</report>", stop_reason="end_turn",
                       model="m", usage=Usage(), usd=0.1, search_queries=["a"])

    def run(failures):
        """failures: what the first calls raise, in order; after them the call succeeds."""
        seen = []

        class Api:
            async def call(self, *, model, tools, **kwargs):
                fetch = next(t for t in tools if t["name"] == "web_fetch")
                seen.append((model, "use_cache" in fetch))
                if len(seen) <= len(failures):
                    raise failures[len(seen) - 1]
                return report

        research = asyncio.run(run_research(Api(), cfg, q, spec, utcnow(), {}))
        return research, seen

    sonnet, haiku = cfg.model_id("sonnet"), cfg.model_id("haiku")
    # a call that broke after its first step (plain error with the same words) was paid for:
    # it is not run again on the same model; the small model takes over and reads pages fresh
    research, seen = run([LLMError("bad request: messages.1: unexpected block")])
    assert research.ok and research.fresh_pages is True
    assert seen == [(sonnet, True), (haiku, True)]
    # the same for a temporary failure
    research, seen = run([LLMTransientError("API still failing after retries")])
    assert seen == [(sonnet, True), (haiku, True)]
    # rejected, and the cached fetch fails for another reason: the small model starts with the
    # fresh fetch again, and gets its own single retry with the cached one
    research, seen = run([LLMRequestRejected("bad request: tools.1"), LLMTransientError("down"), LLMRequestRejected("bad request: tools.1")])
    assert research.ok and research.fresh_pages is False
    assert seen == [(sonnet, True), (sonnet, False), (haiku, True), (haiku, False)]
    # rejected whatever the tool: four requests at most, then no research (never a loop)
    research, seen = run([LLMRequestRejected("bad request: system")] * 10)
    assert not research.ok
    assert seen == [(sonnet, True), (sonnet, False), (haiku, True), (haiku, False)]


def test_research_reads_pages_fresh_by_default(tmp_path):
    from bot.config import ResearchSpec
    from bot.forecast import run_research
    from bot.llm import LLMResult, Usage
    from bot.state import utcnow

    cfg = load_config()
    seen = []

    class Api:
        async def call(self, *, model, tools, **kwargs):
            seen.append(next(t for t in tools if t["name"] == "web_fetch"))
            return LLMResult(text="<report>CURRENT STATE\n" + "fact " * 80 + "</report>", stop_reason="end_turn",
                             model=model, usage=Usage(), usd=0.1, search_queries=["a"])

    research = asyncio.run(run_research(Api(), cfg, probe_questions()[0], ResearchSpec("sonnet", 8, 3, "high"), utcnow(), {}))
    assert research.ok and research.fresh_pages is True
    assert seen[0]["use_cache"] is False and seen[0]["allowed_callers"] == ["direct"]
