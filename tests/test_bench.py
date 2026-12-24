import json
from datetime import datetime, timedelta, timezone

from bot import bench
from bot.fakes import sample_questions
from bot.questions import as_stored
from bot.state import State, iso

UTC = timezone.utc
NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)


def put(state, q, *, close, resolve, tournament="minibench", resolution=None, text=True, sealed=False, status="forecasted"):
    rec = {"question_id": q.question_id, "post_id": q.post_id, "tournament": tournament, "status": status,
           "close_time": iso(close), "scheduled_resolve_time": iso(resolve), "sealed": sealed}
    if resolution is not None:
        rec["resolution"] = resolution
    state.save_question(rec)
    detail = {"title": q.title, "type": q.qtype, "final": 0.5, "research": {"report": "secret until compared"}}
    if text:
        detail["question"] = as_stored(q)
    state.save_json(f"details/{q.question_id}.json", detail)


def test_only_closed_unresolved_questions_with_their_text_are_offered(tmp_path):
    state = State(tmp_path)
    qs = sample_questions(NOW)
    hour, day = timedelta(hours=1), timedelta(days=1)
    put(state, qs[0], close=NOW - hour, resolve=NOW + 10 * day)                      # offered
    put(state, qs[1], close=NOW + hour, resolve=NOW + 10 * day)                      # still open
    put(state, qs[2], close=NOW - hour, resolve=NOW + 10 * day, resolution="yes")    # outcome known
    put(state, qs[3], close=NOW - hour, resolve=NOW + 10 * day, text=False)          # no text on record
    put(state, qs[4], close=NOW - hour, resolve=NOW + 10 * day, tournament="test")   # practice question
    put(state, qs[5], close=NOW - 2 * hour, resolve=NOW + 2 * day)                   # offered, resolves soon
    put(state, qs[6], close=NOW - hour, resolve=NOW + 10 * day, sealed=True)         # details not published yet
    ids = [q.question_id for _rec, q in bench.candidates(state, NOW)]
    assert ids == [qs[5].question_id, qs[0].question_id]
    late = bench.candidates(state, NOW, resolves_after=NOW + 5 * day)
    assert [q.question_id for _rec, q in late] == [qs[0].question_id]
    assert bench.candidates(state, NOW, tournament="fall-futureeval-2026") == []
    assert bench.candidates(state, NOW, closed_after=NOW - 90 * timedelta(minutes=1))[0][1].question_id == qs[0].question_id


def test_export_writes_the_question_as_the_models_see_it_and_nothing_of_the_forecast(tmp_path, monkeypatch, capsys):
    state_dir, out = tmp_path / "state", tmp_path / "out"
    state = State(state_dir)
    qs = sample_questions(NOW)
    for q in qs[:4]:
        put(state, q, close=NOW - timedelta(hours=1), resolve=NOW + timedelta(days=9))
    monkeypatch.setenv("BOT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(bench, "utcnow", lambda: NOW)
    assert bench.main(["export", "--out", str(out), "--sample", "3", "--seed", "1"]) == 0
    assert "exported 3 questions" in capsys.readouterr().out
    index = json.loads((out / "index.json").read_text())
    assert len(index) == 3 and {"question_id", "url", "tournament", "type", "close_time", "scheduled_resolve_time", "exported"} == set(index[0])
    q = next(q for q in qs if q.question_id == index[0]["question_id"])
    text = (out / str(q.question_id) / "question.txt").read_text()
    assert text.startswith("Today is 2026-12-21") and f"QUESTION: {q.title}" in text and "RESOLUTION CRITERIA:" in text
    assert (out / str(q.question_id) / "task.txt").read_text().strip()
    research = (out / str(q.question_id) / "research_prompt.txt").read_text()
    assert research.startswith("You are the research assistant") and f"QUESTION: {q.title}" in research
    assert research.rstrip().endswith("SEARCH BUDGET: up to 8 web searches and 3 page fetches.")
    assert (out / str(q.question_id) / "forecast_head.txt").read_text().startswith("You are a professional forecaster")
    everything = "".join(p.read_text() for p in out.rglob("*") if p.is_file())
    assert "secret until compared" not in everything and '"final"' not in everything


def test_replay_and_score_compare_new_answers_with_the_stored_run_on_resolved_questions(tmp_path, monkeypatch, capsys):
    import math

    state_dir, out = tmp_path / "state", tmp_path / "replay"
    state = State(state_dir)
    qs = sample_questions(NOW)
    binary = next(q for q in qs if q.qtype == "binary")
    choice = next(q for q in qs if q.qtype == "multiple_choice")
    forecast_day = NOW - timedelta(days=9)

    def resolved(q, resolution, stored_value, runs_model="claude-fable-5-2"):
        state.save_question({"question_id": q.question_id, "post_id": q.post_id, "tournament": "minibench", "status": "forecasted",
                             "close_time": iso(forecast_day + timedelta(hours=3)), "forecast_ts": iso(forecast_day),
                             "sealed": False, "resolution": resolution})
        state.save_json(f"details/{q.question_id}.json", {
            "title": q.title, "type": q.qtype, "options": q.options, "question": as_stored(q),
            "research": {"report": "CURRENT STATE: the stored report"},
            "runs": [{"model": "claude-sonnet-5-5", "ok": True, "value": 0.2},
                     {"model": runs_model, "ok": True, "value": stored_value}],
        })

    resolved(binary, "yes", 0.7)
    resolved(choice, choice.options[0], {o: 1 / len(choice.options) for o in choice.options})
    other = next(q for q in qs if q.qtype == "numeric")
    resolved(other, "12", None, runs_model="claude-opus-5-5")  # no run of the model to compare with: left out
    monkeypatch.setenv("BOT_STATE_DIR", str(state_dir))
    assert bench.main(["replay", "--out", str(out)]) == 0
    assert "wrote 2 forecasting prompts" in capsys.readouterr().out
    prompt = (out / str(binary.question_id) / "prompt.txt").read_text()
    assert prompt.startswith("You are a professional forecaster") and "CURRENT STATE: the stored report" in prompt
    assert f"Today is {forecast_day:%Y-%m-%d}" in prompt and "Probability: ZZ%" in prompt  # dated as on the day of the forecast
    assert "0.7" not in prompt  # nothing of the stored forecast

    (out / str(binary.question_id) / "answer.txt").write_text("(a) ...\nProbability: 80%\n")
    assert bench.main(["score", "--dir", str(out)]) == 0
    printed = capsys.readouterr().out
    assert f"{100 * math.log(0.8 / 0.7):+7.1f}" in printed and "1 questions: answers minus stored runs" in printed
    assert f"not scored: {choice.question_id}: no answer" in printed
    (out / str(choice.question_id) / "answer.txt").write_text("no final lines here")
    rows, problems = bench.score(State(state_dir), out, "answer.txt", "fable")
    assert len(rows) == 1 and any("no final answer" in line for line in problems)
    # two methods on the same question: one answer file against the other
    (out / str(binary.question_id) / "other.txt").write_text("Probability: 40%\n")
    assert bench.main(["score", "--dir", str(out), "--answer", "answer.txt", "--against", "other.txt"]) == 0
    printed = capsys.readouterr().out
    assert f"{100 * math.log(0.8 / 0.4):+7.1f}" in printed and "answer.txt minus other.txt" in printed
    assert f"not scored: {choice.question_id}: no answer to compare with" in printed
