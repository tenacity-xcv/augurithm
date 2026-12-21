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
    assert len(index) == 3 and {"question_id", "tournament", "type", "close_time", "scheduled_resolve_time", "exported"} == set(index[0])
    q = next(q for q in qs if q.question_id == index[0]["question_id"])
    text = (out / str(q.question_id) / "question.txt").read_text()
    assert text.startswith("Today is 2026-12-21") and f"QUESTION: {q.title}" in text and "RESOLUTION CRITERIA:" in text
    assert (out / str(q.question_id) / "task.txt").read_text().strip()
    everything = "".join(p.read_text() for p in out.rglob("*") if p.is_file())
    assert "secret until compared" not in everything and '"final"' not in everything
