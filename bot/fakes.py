"""Stand-ins for the model API and for Metaculus. Used by the offline self-test and
the unit tests, so the whole pipeline can run without network, keys or cost."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from .llm import LLMResult, ProviderBlockedError
from .pricing import Usage, cost_usd
from .questions import Q, from_forecasting_tools

UTC = timezone.utc


def sample_questions(now: datetime | None = None, tournament: str = "test") -> list[Q]:
    """One synthetic question of every supported type, plus variants that are easy to get wrong."""
    from forecasting_tools import BinaryQuestion, DateQuestion, MultipleChoiceQuestion, NumericQuestion
    from forecasting_tools.data_models.questions import DiscreteQuestion, QuestionState

    now = now or datetime.now(UTC)
    common = dict(
        state=QuestionState.OPEN,
        open_time=now - timedelta(minutes=30),
        close_time=now + timedelta(hours=2, minutes=30),
        scheduled_resolution_time=now + timedelta(days=20),
        background_info="Synthetic background.",
        resolution_criteria="Synthetic resolution criteria.",
        fine_print="",
        already_forecasted=False,
        question_weight=1.0,
    )
    ft = [
        BinaryQuestion(question_text="Synthetic binary question?", id_of_post=101, id_of_question=1101, **common),
        MultipleChoiceQuestion(
            question_text="Synthetic multiple choice question?", id_of_post=102, id_of_question=1102,
            options=["Up", "Down", "No change (within 3%)"], **common,
        ),
        NumericQuestion(
            question_text="Synthetic numeric question, both bounds open?", id_of_post=103, id_of_question=1103,
            lower_bound=0.0, upper_bound=100.0, open_lower_bound=True, open_upper_bound=True,
            zero_point=None, cdf_size=201, unit_of_measure="index points", **common,
        ),
        NumericQuestion(
            question_text="Synthetic numeric question, closed bounds?", id_of_post=104, id_of_question=1104,
            lower_bound=0.0, upper_bound=100.0, open_lower_bound=False, open_upper_bound=False,
            zero_point=None, cdf_size=201, unit_of_measure="%", **common,
        ),
        NumericQuestion(
            question_text="Synthetic numeric question, log scale?", id_of_post=105, id_of_question=1105,
            lower_bound=1.0, upper_bound=100000.0, open_lower_bound=False, open_upper_bound=True,
            zero_point=0.0, cdf_size=201, unit_of_measure="USD", **common,
        ),
        DiscreteQuestion(
            question_text="Synthetic discrete question (0 to 10)?", id_of_post=106, id_of_question=1106,
            lower_bound=-0.5, upper_bound=10.5, open_lower_bound=False, open_upper_bound=True,
            zero_point=None, cdf_size=12, nominal_lower_bound=0.0, nominal_upper_bound=10.0,
            unit_of_measure="events", **common,
        ),
        DateQuestion(
            question_text="Synthetic date question?", id_of_post=107, id_of_question=1107,
            lower_bound=datetime(2027, 1, 1, tzinfo=UTC), upper_bound=datetime(2028, 1, 1, tzinfo=UTC),
            open_lower_bound=False, open_upper_bound=True, zero_point=None, cdf_size=201, **common,
        ),
    ]
    return [from_forecasting_tools(q, tournament) for q in ft]


# Canned answers in the format the prompts ask for.
def canned_answer(q: Q, variant: int = 0) -> str:
    shift = (variant % 3) - 1  # -1, 0, 1
    if q.qtype == "binary":
        return f"(a) ... (e) ...\n\nProbability: {30 + 5 * shift}%"
    if q.qtype == "multiple_choice":
        options = q.options or []
        if len(options) == 3:
            base = [50 + 5 * shift, 30 - 5 * shift, 20]
        else:
            rest = round((60 - 5 * shift) / max(1, len(options) - 1), 2)
            base = [40 + 5 * shift] + [rest] * (len(options) - 1)
        return "analysis\n\n" + "\n".join(f"{o}: {p}%" for o, p in zip(options, base))
    if q.qtype == "date":
        days = [20, 40, 60, 90, 120, 150, 180, 210, 240, 270, 300, 330, 350]
        start = datetime(2027, 1, 1, tzinfo=UTC) + timedelta(days=5 * shift)
        pcts = [1, 5, 10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 99]
        return "analysis\n\n" + "\n".join(
            f"Percentile {p}: {(start + timedelta(days=d)).strftime('%Y-%m-%d')}" for p, d in zip(pcts, days)
        )
    lo, hi = float(q.lower_bound), float(q.upper_bound)
    pcts = [1, 5, 10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 99]
    if q.zero_point is not None:
        values = [3, 8, 15, 40, 80, 150, 300, 600, 1200, 2500, 6000, 12000, 40000]
        values = [v * (1 + 0.1 * shift) for v in values]
    else:
        centre = lo + (hi - lo) * (0.45 + 0.05 * shift)
        width = (hi - lo) * 0.25
        zs = [-2.33, -1.64, -1.28, -0.84, -0.52, -0.25, 0.0, 0.25, 0.52, 0.84, 1.28, 1.64, 2.33]
        values = [centre + z * width / 1.64 for z in zs]
    return "analysis\n\n" + "\n".join(f"Percentile {p}: {v:.4f}" for p, v in zip(pcts, values))


class FakeLLM:
    """Answers research and forecast calls with canned text and plausible token usage."""

    def __init__(self, on_spend: Any = None, *, questions: list[Q] | None = None):
        self.on_spend = on_spend
        self.calls: list[dict[str, Any]] = []
        self.fail_models: set[str] = set()  # models whose forecast answers are unparseable
        self.block_after_calls: int | None = None  # simulate "credit exhausted" after N calls
        self.block_is_usage_limit = False  # ... or a reached spend limit of the account
        self._questions = {q.title: q for q in (questions or [])}
        self._counter = 0

    def _question_for(self, user: str) -> Q | None:
        for title, q in self._questions.items():
            if title in user:
                return q
        return None

    async def call(self, *, model: str, system: str, user: str, meta: dict[str, Any] | None = None, **kwargs: Any) -> LLMResult:
        self._counter += 1
        if self.block_after_calls is not None and self._counter > self.block_after_calls:
            if self.block_is_usage_limit:
                raise ProviderBlockedError("simulated: usage limits reached", "credit", usage_limit=True)
            raise ProviderBlockedError("simulated: no credit", "credit")
        stage = (meta or {}).get("stage", "?")
        self.calls.append({"model": model, "stage": stage, "kwargs": kwargs})
        q = self._question_for(user)
        if stage == "research":
            text = "<report>CURRENT STATE\n" + ("Synthetic fact with a date and a source. " * 12) + "</report>"
            usage = Usage(input_tokens=30000, output_tokens=1500, web_searches=4, web_fetches=1)
        elif stage == "parse":
            text = json.dumps({"found": False})
            usage = Usage(input_tokens=2000, output_tokens=50)
        else:
            if model in self.fail_models or q is None:
                text = "I cannot decide."
            else:
                text = canned_answer(q, self._counter)
            usage = Usage(input_tokens=6000, output_tokens=3000, thinking_tokens=2200)
        usd = cost_usd(model, usage)
        if self.on_spend is not None:
            entry = dict(meta or {})
            entry.update({"model": model, "usage": usage.as_dict(), "usd": round(usd, 6)})
            self.on_spend(entry)
        return LLMResult(text=text, stop_reason="end_turn", model=model, usage=usage, usd=usd,
                         search_queries=["synthetic query"] * usage.web_searches)


class FakeMetaculus:
    def __init__(self, questions: list[Q]):
        self.questions = {q.question_id: q for q in questions}
        self.forecasts: dict[int, Any] = {}
        self.comments: dict[int, list[str]] = {}
        self.fail_comment = False

    def me(self) -> dict[str, Any]:
        return {"id": 1, "username": "fake-bot"}

    def list_posts(self, tournament: Any, statuses: list[str], extra: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if statuses == ["open"]:
            return [{"id": q.post_id, "_q": q} for q in self.questions.values() if q.status == "open"]
        return []

    def get_post(self, post_id: int) -> dict[str, Any]:
        for q in self.questions.values():
            if q.post_id == post_id:
                return {"id": post_id, "_q": q}
        raise KeyError(post_id)

    def questions_from_post(self, post: dict[str, Any], tournament: str) -> tuple[list[Q], str | None]:
        q = post["_q"]
        q.tournament = tournament
        q.already_forecasted = q.question_id in self.forecasts
        return [q], None

    def submit(self, q: Q, value: Any) -> None:
        self.forecasts[q.question_id] = value

    def comment(self, post_id: int, text: str) -> None:
        if self.fail_comment:
            raise RuntimeError("simulated comment failure")
        self.comments.setdefault(post_id, []).append(text)
