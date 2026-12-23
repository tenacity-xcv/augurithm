import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from bot import housekeeping
from bot.alarm import Alarms
from bot.budget import Brake
from bot.config import load_config
from bot.fakes import FakeLLM, FakeMetaculus, sample_questions
from bot.pipeline import Context, new_record, process_question
from bot.run import forecast_round
from bot.state import State, iso

UTC = timezone.utc


def make_ctx(tmp_path, questions=None, *, publish=True, budget_override=None, seal="secret"):
    cfg = load_config()
    questions = questions if questions is not None else sample_questions()
    state = State(tmp_path, seal_secret=seal)
    metaculus = FakeMetaculus(questions)
    ctx = Context(
        cfg=cfg, state=state, brake=Brake(cfg, state, budget_override_usd=budget_override),
        alarms=Alarms(state), llm=None, metaculus=metaculus, publish=publish,
    )
    ctx.alarms.repo = None
    ctx.llm = FakeLLM(on_spend=ctx.on_spend, questions=questions)
    return ctx, questions, metaculus


def run(coro):
    return asyncio.run(coro)


def binary(questions):
    return next(q for q in questions if q.qtype == "binary")


def test_all_types_are_forecast_with_comment_and_sealed_detail(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path)
    for q in questions:
        outcome = run(process_question(ctx, q, new_record(q)))
        assert outcome["result"] == "forecasted", outcome
        assert q.question_id in metaculus.forecasts
        assert len(metaculus.comments[q.post_id]) == 1
        record = ctx.state.load_question(q.question_id)
        assert record["status"] == "forecasted" and record["comment_posted"] and record["sealed"]
        assert record["cost_usd"] > 0
        # nothing about the forecast itself is in the public record while the question is open
        assert "final" not in record and "summary" not in record and "title" not in record
    assert 0.01 <= metaculus.forecasts[binary(questions).question_id] <= 0.99


def test_dry_run_submits_nothing(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path, publish=False)
    q = binary(questions)
    outcome = run(process_question(ctx, q, new_record(q)))
    assert outcome["result"] == "dry-run"
    assert metaculus.forecasts == {} and metaculus.comments == {}


def test_failed_runs_never_become_a_default_forecast(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path)
    ctx.llm.fail_models = set(ctx.cfg.models.values())  # every model answers without a forecast
    q = binary(questions)
    outcome = run(process_question(ctx, q, new_record(q)))
    assert outcome["result"] == "failed"
    assert q.question_id not in metaculus.forecasts  # no 50% fallback, nothing submitted
    record = ctx.state.load_question(q.question_id)
    assert record["status"] == "failed" and "all forecast runs failed" in record["last_error"]


def test_partial_failure_still_forecasts_from_the_good_runs(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path)
    # a tier with forecasters of two models, whatever the brake would pick on today's date
    tier = next(t for t in ctx.cfg.tiers if len({f.model for f in t.forecasters}) > 1)
    ctx.force_tier = tier.name
    failing = tier.forecasters[-1].model
    ctx.llm.fail_models = {ctx.cfg.model_id(failing)}
    q = binary(questions)
    outcome = run(process_question(ctx, q, new_record(q)))
    assert outcome["result"] == "forecasted"
    record = ctx.state.load_question(q.question_id)
    assert record["n_runs_failed"] >= 1 and record["n_runs_ok"] >= 1
    assert ctx.cfg.model_id(failing) not in record["run_models"]


def single_model_tier(cfg, *, several_runs):
    """A tier whose forecasts all come from one model, in one run or in several."""
    return next(t for t in cfg.tiers if len(t.forecasters) == 1 and (t.total_runs > 1) == several_runs)


def test_tier_with_a_single_run_submits_that_run(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path)
    tier = single_model_tier(ctx.cfg, several_runs=False)
    ctx.force_tier = tier.name
    for q in questions:
        outcome = run(process_question(ctx, q, new_record(q)))
        assert outcome["result"] == "forecasted" and outcome["runs"] == 1, outcome
        record = ctx.state.load_question(q.question_id)
        assert record["tier"] == tier.name and record["n_runs_ok"] == 1 and record["n_runs_failed"] == 0
        assert record["run_models"] == [ctx.cfg.model_id(tier.forecasters[0].model)]
        comment = metaculus.comments[q.post_id][0]
        assert "then one forecast." in comment and "combined by" not in comment
        assert "**Reasoning** (" in comment and "closest to the combined forecast" not in comment
        detail = ctx.state.read_sealed(q.question_id)
        assert len(detail["runs"]) == 1 and detail["spread"] is None
    # the one run is the forecast: the canned binary answer lies between 25% and 35%
    assert 0.25 <= metaculus.forecasts[binary(questions).question_id] <= 0.35


def test_tier_with_several_runs_of_one_model_combines_them(tmp_path):
    import statistics

    ctx, questions, metaculus = make_ctx(tmp_path)
    tier = single_model_tier(ctx.cfg, several_runs=True)
    ctx.force_tier = tier.name
    q = binary(questions)
    outcome = run(process_question(ctx, q, new_record(q)))
    assert outcome["result"] == "forecasted" and outcome["runs"] == tier.total_runs
    detail = ctx.state.read_sealed(q.question_id)
    values = [r["value"] for r in detail["runs"]]
    assert len(values) == tier.total_runs
    assert metaculus.forecasts[q.question_id] == pytest.approx(statistics.median(values))
    comment = metaculus.comments[q.post_id][0]
    assert f"then {tier.total_runs} independent forecasts combined by median." in comment
    assert "closest to the combined forecast" in comment


def test_single_run_tier_is_rescued_by_another_model(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path)
    tier = single_model_tier(ctx.cfg, several_runs=False)
    ctx.force_tier = tier.name
    only_model = ctx.cfg.model_id(tier.forecasters[0].model)
    ctx.llm.fail_models = {only_model}
    q = binary(questions)
    outcome = run(process_question(ctx, q, new_record(q)))
    # the only run failed: one run of another model is tried before the question is given up
    assert outcome["result"] == "forecasted"
    record = ctx.state.load_question(q.question_id)
    assert record["n_runs_failed"] == 1 and record["n_runs_ok"] == 1
    assert record["run_models"] and only_model not in record["run_models"]
    assert q.question_id in metaculus.forecasts


def test_provider_block_stops_cleanly(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path)
    ctx.llm.block_after_calls = 0
    q = binary(questions)
    outcome = run(process_question(ctx, q, new_record(q)))
    assert outcome["result"] == "provider-blocked"
    assert ctx.provider_blocked == "credit"
    assert ctx.provider_message == "simulated: no credit"  # the provider's words are kept for the alarm
    assert metaculus.forecasts == {}
    # a refusal by the provider does not use up the question's attempts
    assert ctx.state.load_question(q.question_id)["attempts"] == 0
    calls_before = len(ctx.llm.calls) + ctx.llm._counter
    for _ in range(ctx.cfg.max_attempts_per_question + 2):
        ctx.provider_blocked = None  # every scheduled run starts fresh and tries again
        run(forecast_round(ctx, [("fake", "minibench")], mode="forecast", limit=None, types=None))
        assert ctx.provider_blocked == "credit"
    assert len(ctx.llm.calls) + ctx.llm._counter > calls_before  # the rounds really asked the provider
    assert all((ctx.state.load_question(x.question_id) or {}).get("attempts", 0) == 0 for x in questions)
    ctx.llm.block_after_calls = None  # requests work again: the open questions are still forecast
    ctx.provider_blocked = None
    run(forecast_round(ctx, [("fake", "minibench")], mode="forecast", limit=None, types=None))
    assert len(metaculus.forecasts) == len(questions)


def test_refusal_for_a_usage_limit_is_remembered_for_the_brake(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path)
    ctx.llm.block_after_calls = 0
    run(forecast_round(ctx, [("fake", "minibench")], mode="forecast", limit=None, types=None))
    # used-up credit is not a limit of the calendar month
    assert ctx.brake.limit_refusal(datetime.now(UTC)) is None
    ctx.provider_blocked = None
    ctx.llm.block_is_usage_limit = True
    run(forecast_round(ctx, [("fake", "minibench")], mode="forecast", limit=None, types=None))
    assert ctx.provider_usage_limit
    refusal = ctx.brake.limit_refusal(datetime.now(UTC))
    assert refusal is not None and refusal["month"] == datetime.now(UTC).strftime("%Y-%m")
    assert metaculus.forecasts == {}


def test_alarm_for_a_blocked_provider_quotes_the_provider(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path)
    ctx.llm.block_after_calls = 0
    bodies = []
    ctx.alarms.raise_alarm = lambda key, title, body: bodies.append((key, title, body))
    run(forecast_round(ctx, [("fake", "minibench")], mode="forecast", limit=None, types=None))
    assert metaculus.forecasts == {}
    key, title, body = next(b for b in bodies if b[0] == "api-credit")
    assert "credit or spend limit" in title
    assert "The provider's message: simulated: no credit" in body


def test_comment_failure_is_retried_later(tmp_path):
    from bot.run import retry_pending_comments

    ctx, questions, metaculus = make_ctx(tmp_path)
    metaculus.fail_comment = True
    q = binary(questions)
    outcome = run(process_question(ctx, q, new_record(q)))
    assert outcome["result"] == "forecasted"
    record = ctx.state.load_question(q.question_id)
    assert record["forecast_posted"] and record["comment_posted"] is False
    metaculus.fail_comment = False
    assert run(retry_pending_comments(ctx)) == 1
    assert len(metaculus.comments[q.post_id]) == 1
    assert ctx.state.load_question(q.question_id)["comment_posted"] is True


def test_question_about_to_close_is_not_started(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path)
    q = binary(questions)
    q.close_time = datetime.now(UTC) + timedelta(minutes=1)
    outcome = run(process_question(ctx, q, new_record(q)))
    assert outcome["result"] == "missed"
    assert metaculus.forecasts == {}


def test_budget_override_brakes_and_then_stops(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path, budget_override=0.25)
    tiers = []
    results = []
    for q in questions:
        outcome = run(process_question(ctx, q, new_record(q)))
        results.append(outcome["result"])
        tiers.append(outcome.get("tier"))
    assert results[0] == "forecasted" and tiers[0] == ctx.cfg.tiers[0].name  # cheapest tier under a tiny budget
    assert "budget-stop" in results  # and a hard stop once it is used up
    assert results.index("budget-stop") >= 1
    assert all(r == "budget-stop" for r in results[results.index("budget-stop"):])
    assert ctx.budget_stopped


def test_round_skips_what_is_already_forecast_and_records_status(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path)
    targets = [("fake", "minibench")]
    run(forecast_round(ctx, targets, mode="forecast", limit=None, types=None))
    assert len(metaculus.forecasts) == len(questions)
    calls_after_first = len(ctx.llm.calls)
    # second round: everything is already forecast, no model call may happen
    run(forecast_round(ctx, targets, mode="forecast", limit=None, types=None))
    assert len(ctx.llm.calls) == calls_after_first
    assert all(len(c) == 1 for c in metaculus.comments.values())
    status = ctx.state.load_json("status.json", {})
    assert status["tournaments"]["minibench"]["forecasted"] == len(questions)
    assert status["budget"]["spent_usd"] > 0
    assert (tmp_path / "STATUS.md").read_text().startswith("# Bot status")


def test_missed_questions_raise_an_alarm_and_details_unseal_after_close(tmp_path):
    ctx, questions, metaculus = make_ctx(tmp_path)
    q = binary(questions)
    run(process_question(ctx, q, new_record(q)))
    # a second question was seen but never forecast and has closed meanwhile
    other = questions[1]
    record = new_record(other)
    record["tournament"] = "minibench"
    record["close_time"] = iso(datetime.now(UTC) - timedelta(minutes=5))
    ctx.state.save_question(record)
    missed = housekeeping.mark_missed(ctx.state, datetime.now(UTC))
    assert [m["question_id"] for m in missed] == [other.question_id]

    # details stay sealed while the question is open ...
    assert housekeeping.unseal_closed(ctx.state, datetime.now(UTC)) == 0
    # ... and become readable once it has closed
    later = datetime.now(UTC) + timedelta(hours=4)
    assert housekeeping.unseal_closed(ctx.state, later) == 1
    record = ctx.state.load_question(q.question_id)
    assert record["sealed"] is False and record["title"] and record["summary"]
    detail = ctx.state.load_json(f"details/{q.question_id}.json", None)
    assert detail["runs"] and detail["research"]["report"]
    assert not ctx.state.has_sealed(q.question_id)


def test_sealed_detail_is_unreadable_without_the_secret(tmp_path):
    ctx, questions, _ = make_ctx(tmp_path)
    q = binary(questions)
    run(process_question(ctx, q, new_record(q)))
    blob = (tmp_path / "sealed" / f"{q.question_id}.bin").read_bytes()
    assert b"Probability" not in blob and b"Synthetic" not in blob
    stranger = State(tmp_path, seal_secret="another secret")
    assert stranger.read_sealed(q.question_id) is None


def test_unsupported_type_is_skipped_with_alarm(tmp_path):
    questions = sample_questions()
    questions[0].qtype = "conditional"
    ctx, questions, metaculus = make_ctx(tmp_path, questions)
    run(forecast_round(ctx, [("fake", "minibench")], mode="forecast", limit=None, types=None))
    assert questions[0].question_id not in metaculus.forecasts
    assert "unsupported-type" in ctx.alarms.raised_now
    assert len(metaculus.forecasts) == len(questions) - 1


def test_status_page_says_when_the_bot_is_switched_off(tmp_path, monkeypatch):
    from dataclasses import replace

    from bot import run as run_module

    monkeypatch.setenv("BOT_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(run_module, "_state_dir", lambda: str(tmp_path))
    cfg = replace(load_config(), live=False)
    run_module._write_idle_status(cfg, "not live")
    text = (tmp_path / "STATUS.md").read_text()
    assert "**Not live:**" in text
    assert "Nothing done: not live." in text
    assert "Spent: $0.00 of $100.00" in text
    # written once per heartbeat, not on every idle run
    before = (tmp_path / "status.json").read_text()
    run_module._write_idle_status(cfg, "not live")
    assert (tmp_path / "status.json").read_text() == before


def test_alarm_when_the_notice_about_credit_applications_is_gone(tmp_path, monkeypatch):
    from bot import notice
    from bot.run import watch_credit_notice

    ctx, _questions, _metaculus = make_ctx(tmp_path)
    form = "<title>FutureEval Participation and Credits Form</title>"
    pages = {"now": form + "Credit requests are now closed for the Fall season."}
    monkeypatch.setattr(notice, "fetch_page", lambda url, timeout=20.0: pages["now"])
    watch_credit_notice(ctx, force=True)
    assert "credit-applications" not in ctx.alarms.active()
    pages["now"] = form + "Applications are open."
    watch_credit_notice(ctx, force=True)
    watch_credit_notice(ctx, force=True)
    assert "credit-applications" in ctx.alarms.active()
    assert ctx.alarms.raised_now.count("credit-applications") == 1  # once, no reminders
    # a page that cannot be read neither raises nor closes anything, and never fails the run
    monkeypatch.setattr(notice, "fetch_page", lambda url, timeout=20.0: 1 / 0)
    watch_credit_notice(ctx, force=True)
    assert "credit-applications" in ctx.alarms.active()
    pages["now"] = form + "Credit requests are now closed for the Spring season."
    monkeypatch.setattr(notice, "fetch_page", lambda url, timeout=20.0: pages["now"])
    watch_credit_notice(ctx, force=True)
    assert "credit-applications" not in ctx.alarms.active()


def test_alarm_about_credit_applications_names_changed_questions_and_comes_again_when_the_form_changes(tmp_path, monkeypatch):
    import json

    from bot import notice
    from bot.run import watch_credit_notice

    ctx, _questions, _metaculus = make_ctx(tmp_path)
    questions = [[1, "Bot name", None, 0, [[11, None, 1]]], [2, "Apply for credits?", "closed", 2, [[12, [["Yes"], ["No"]], 1]]]]

    def page(items, words):
        data = [None, ["About", items], "/forms"]
        return (f"<title>FutureEval Participation and Credits Form</title><p>{words}</p>"
                f"<script>var FB_PUBLIC_LOAD_DATA_ = {json.dumps(data)};</script>")

    pages = {"now": page(questions, "Credit requests are now closed for the Fall season.")}
    monkeypatch.setattr(notice, "fetch_page", lambda url, timeout=20.0: pages["now"])
    notice.record_fields(ctx.state, ctx.cfg, datetime(2026, 12, 21, tzinfo=UTC), pages["now"])
    raised, cleared = [], []
    ctx.alarms.raise_alarm = lambda key, title, body: raised.append(body)
    ctx.alarms.clear = lambda key, note="": cleared.append(note)
    ctx.alarms.active = lambda: {"credit-applications": {}} if raised else {}
    watch_credit_notice(ctx, force=True)
    assert raised == [] and len(cleared) == 1  # closed: nothing raised, an old alarm would be closed
    more = questions + [[3, "Which season?", None, 0, [[13, None, 1]]]]
    pages["now"] = page(more, "Applications are open.")
    watch_credit_notice(ctx, force=True)
    assert len(raised) == 1 and 'differ from those of 2026-12-21: new question "Which season?"' in raised[0]
    watch_credit_notice(ctx, force=True)
    assert len(raised) == 1  # the same form: not again
    pages["now"] = page(more + [[4, "Anything else?", None, 1, [[14, None, 0]]]], "Applications are open.")
    watch_credit_notice(ctx, force=True)
    assert len(raised) == 2 and cleared[-1].startswith("The form has changed again")  # a new issue for the new version


def test_alarms_when_the_form_reads_differently_or_cannot_be_found(tmp_path, monkeypatch):
    import json

    from bot import notice, run
    from bot.run import watch_credit_notice

    ctx, _questions, _metaculus = make_ctx(tmp_path)
    clock = {"now": datetime(2026, 12, 23, 9, tzinfo=UTC)}
    monkeypatch.setattr(run, "utcnow", lambda: clock["now"])
    monkeypatch.setattr("bot.alarm.utcnow", lambda: clock["now"])

    def page(words):
        items = [[1, "Apply for credits?", words, 2, [[12, [["Yes"], ["No"]], 1]]]]
        return (f"<title>FutureEval Participation and Credits Form</title><p>{words}</p>"
                f"<script>var FB_PUBLIC_LOAD_DATA_ = {json.dumps([None, ['About', items], '/forms', 'Form'])};</script>")

    pages = {"now": page("Credit requests are now closed for the Fall season.")}
    monkeypatch.setattr(notice, "fetch_page", lambda url, timeout=20.0: pages["now"])
    bodies = []
    write = ctx.alarms.raise_alarm
    monkeypatch.setattr(ctx.alarms, "raise_alarm", lambda key, title, body: (bodies.append((key, title, body)), write(key, title, body)))

    def look(**later):
        clock["now"] += timedelta(**later)
        watch_credit_notice(ctx, force=True)
        return set(ctx.alarms.active())

    assert look() == set()
    pages["now"] = page("Credit requests are now closed for the Fall season. Spring is open.")
    assert look(minutes=20) == {"credit-notice"}
    key, title, body = bodies[-1]
    assert "free LLM credits" in title and 'New: "Spring is open."' in body and "form.txt" in body
    assert look(minutes=20) == {"credit-notice"} and len(bodies) == 1  # told once
    assert look(days=1) == set()  # closes by itself after a day

    pages["now"] = "<html>Sorry, the file you have requested does not exist.</html>"
    assert look(minutes=20) == set()
    assert look(hours=1) == {"credit-form"}
    assert "Since 2026-12-24T10:00:00+00:00" in bodies[-1][2]
    pages["now"] = page("Applications are open.")
    assert look(minutes=20) == {"credit-applications"}


def test_an_alarm_that_reached_nobody_is_raised_again(tmp_path, monkeypatch):
    from bot import notice
    from bot.alarm import Alarms
    from bot.run import watch_credit_notice

    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    ctx, _questions, _metaculus = make_ctx(tmp_path)
    ctx.alarms = Alarms(ctx.state)
    form = "<title>FutureEval Participation and Credits Form</title>"
    monkeypatch.setattr(notice, "fetch_page", lambda url, timeout=20.0: form + "Applications are open.")
    down, posted = {"now": True}, []

    def post(path, payload):
        if down["now"]:
            raise OSError("GitHub is down")
        posted.append(path)
        return {"number": 7}

    monkeypatch.setattr(ctx.alarms, "_post", post)
    monkeypatch.setattr(ctx.alarms, "_ensure_label", lambda: None)
    watch_credit_notice(ctx, force=True)
    assert posted == [] and "credit-applications" in ctx.alarms.active()
    down["now"] = False
    watch_credit_notice(ctx, force=True)
    watch_credit_notice(ctx, force=True)
    assert posted == ["/repos/owner/repo/issues"]  # one issue, once GitHub answers again
