from datetime import datetime, timedelta, timezone

from bot import housekeeping
from bot.config import load_config
from bot.metaculus import Metaculus
from bot.state import State, iso

UTC = timezone.utc
NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)


class ScoreSource:
    """Stand-in for Metaculus that only knows resolved posts, by lookup."""

    def __init__(self, by_tournament, posts_by_id=None, fail=()):
        self.by_tournament = by_tournament  # tournament id (None = all tournaments) -> posts
        self.posts_by_id = posts_by_id or {}
        self.fail = set(fail)
        self.lookups = []
        self.read_posts = []

    def me(self):
        return {"id": 7, "username": "fake-bot"}

    def list_posts(self, tournament, statuses, extra=None):
        self.lookups.append((tournament, tuple(statuses), dict(extra or {})))
        if tournament in self.fail:
            raise RuntimeError("simulated outage")
        return list(self.by_tournament.get(tournament, []))

    def get_post(self, post_id):
        self.read_posts.append(post_id)
        return self.posts_by_id[post_id]


def resolved_post(post_id, qid, resolution="yes", score=12.5, **more):
    my = {"score_data": {} if score is None else {"spot_peer_score": score, "coverage": 1.0}}
    question = {"id": qid, "resolution": resolution, "actual_resolve_time": "2026-12-11T00:10:00Z", "my_forecasts": my}
    question.update(more)
    return {"id": post_id, "question": question}


def forecast_record(state, qid, tournament="minibench", *, closed_days_ago=10, due_days_ago=2, **more):
    record = {
        "question_id": qid, "post_id": qid - 1000, "tournament": tournament, "type": "binary", "status": "forecasted",
        "close_time": iso(NOW - timedelta(days=closed_days_ago)),
        "scheduled_resolve_time": iso(NOW - timedelta(days=due_days_ago)),
    }
    record.update(more)
    state.save_question(record)
    return record


def test_scores_are_found_after_a_round_moved_to_a_tournament_of_its_own(tmp_path):
    state = State(tmp_path)
    cfg = load_config()
    forecast_record(state, 1011)
    forecast_record(state, 1012)
    # the configured tournament name no longer lists the round, the bot's own forecasts do
    source = ScoreSource({None: [resolved_post(11, 1011), resolved_post(12, 1012, resolution="no", score=-40.0)], "minibench": []})
    assert housekeeping.update_scores(state, source, cfg, NOW, force=True) == 2
    first, second = state.load_question(1011), state.load_question(1012)
    assert first["resolved"] and first["resolution"] == "yes" and first["scores"]["spot_peer_score"] == 12.5
    assert second["resolved"] and second["resolution"] == "no" and second["scores"]["spot_peer_score"] == -40.0
    wide = source.lookups[0]
    assert wide[0] is None and wide[1] == ("resolved",) and wide[2]["forecaster_id"] == 7
    # nothing left to wait for: the next check asks Metaculus nothing
    source.lookups.clear()
    assert housekeeping.update_scores(state, source, cfg, NOW + timedelta(hours=7), force=True) == 0
    assert source.lookups == []


def test_lookup_by_tournament_still_works_when_the_wide_lookup_fails(tmp_path):
    state = State(tmp_path)
    cfg = load_config()
    forecast_record(state, 1021, tournament="fall-futureeval-2026")
    main_id = cfg.tournament("fall-futureeval-2026").id
    source = ScoreSource({main_id: [resolved_post(21, 1021)]}, fail=[None])
    assert housekeeping.update_scores(state, source, cfg, NOW, force=True) == 1
    assert state.load_question(1021)["scores"]["spot_peer_score"] == 12.5


def test_questions_of_a_group_post_are_matched_one_by_one(tmp_path):
    state = State(tmp_path)
    cfg = load_config()
    forecast_record(state, 1031)
    forecast_record(state, 1032)
    group = {"id": 31, "group_of_questions": {"questions": [
        resolved_post(31, 1031)["question"],
        {"id": 1032, "resolution": None, "my_forecasts": {"score_data": {}}},  # this one is still open for resolution
        {"id": 999, "resolution": "yes"},  # not ours
    ]}}
    source = ScoreSource({None: [group]})
    assert housekeeping.update_scores(state, source, cfg, NOW, force=True) == 1
    assert state.load_question(1031)["resolved"] is True
    assert not state.load_question(1032).get("resolved")


def test_a_score_that_arrives_after_the_resolution_is_added_later(tmp_path):
    state = State(tmp_path)
    cfg = load_config()
    forecast_record(state, 1041)
    source = ScoreSource({None: [resolved_post(41, 1041, score=None)]})
    assert housekeeping.update_scores(state, source, cfg, NOW, force=True) == 1
    record = state.load_question(1041)
    assert record["resolved"] and record["scores"] == {}
    # still waited for, and an unchanged answer is not counted as an update
    assert 1041 in housekeeping.awaiting_scores(state, NOW + timedelta(hours=6))
    assert housekeeping.update_scores(state, source, cfg, NOW + timedelta(hours=6), force=True) == 0
    source.by_tournament[None] = [resolved_post(41, 1041, score=33.0)]
    assert housekeeping.update_scores(state, source, cfg, NOW + timedelta(hours=12), force=True) == 1
    assert state.load_question(1041)["scores"]["spot_peer_score"] == 33.0
    assert 1041 not in housekeeping.awaiting_scores(state, NOW + timedelta(hours=13))


def test_waiting_for_a_score_ends(tmp_path):
    state = State(tmp_path)
    forecast_record(state, 1051, resolved=True, resolution="yes", scores={}, resolution_seen=iso(NOW))
    forecast_record(state, 1052, resolved=True, resolution="annulled", scores={}, resolution_seen=iso(NOW))
    forecast_record(state, 1053, status="missed")
    assert set(housekeeping.awaiting_scores(state, NOW + timedelta(days=1))) == {1051}
    assert set(housekeeping.awaiting_scores(state, NOW + housekeeping.SCORE_WAIT + timedelta(days=1))) == set()


def test_report_for_the_online_check_reads_only_closed_questions_that_are_due(tmp_path):
    state = State(tmp_path)
    cfg = load_config()
    forecast_record(state, 1061)  # due, found by the lookup
    forecast_record(state, 1062)  # due, not found: the report asks Metaculus about it
    forecast_record(state, 1063, closed_days_ago=1, due_days_ago=-5)  # closed, not due yet
    forecast_record(state, 1064, closed_days_ago=-0.05, due_days_ago=-9)  # still open: never looked at
    stranger = resolved_post(99, 9999, status="resolved")
    odd = {"id": 98, "conditional": {}}
    source = ScoreSource(
        {None: [resolved_post(61, 1061), stranger, odd]},
        posts_by_id={62: {"id": 62, "question": {"id": 1062, "status": "closed", "resolution": None},
                          "projects": {"default_project": {"id": 5, "slug": "minibench-2026-11-30"}}}},
    )
    lines = housekeeping.score_lookup_report(state, source, cfg, NOW)
    text = "\n".join(lines)
    assert "4 forecast question(s) without a resolution or score on record, 2 of them past" in lines[0]
    assert "lookup all tournaments: 3 resolved post(s), 1 of the questions waited for" in text
    assert "0 question(s) read one by one (at most 3 in this check); with a resolution: 1, with a score as well: 1" in text
    assert "question 1061: resolution 'yes', score fields coverage=1.0, spot_peer_score=12.5" in text
    assert "returned without a match, all tournaments: post 99: question 9999 (not waited for), status 'resolved', resolution 'yes'" in text
    assert "returned without a match, all tournaments: post 98: no question found, keys conditional,id" in text
    assert "question 1062 (minibench), due 2026-12-11: status 'closed', resolution None, project 'minibench-2026-11-30'" in text
    assert source.read_posts == [62]
    assert "1063" not in text and "1064" not in text
    # read-only: nothing was written to the records
    assert not state.load_question(1061).get("resolved")


def test_list_posts_without_a_tournament_sends_no_tournament_filter():
    client = Metaculus.__new__(Metaculus)  # no network, no token
    seen = []

    def fake_get(path, params=None):
        seen.append(dict(params))
        return {"results": [{"id": 1}], "next": None}

    client._get = fake_get
    assert client.list_posts(None, ["resolved"], {"forecaster_id": 7, "include_descriptions": "false"}) == [{"id": 1}]
    assert "tournaments" not in seen[0] and seen[0]["forecaster_id"] == 7 and seen[0]["include_descriptions"] == "false"
    client.list_posts("minibench", ["open"])
    assert seen[1]["tournaments"] == ["minibench"] and seen[1]["include_descriptions"] == "true"


def listed_as_resolved(post_id, qid):
    """What the list of posts says about a resolved tournament question: no resolution, no score."""
    return {"id": post_id, "question": {"id": qid, "status": "resolved", "resolution": None, "my_forecasts": {"score_data": {}}}}


def test_a_resolution_missing_in_the_list_is_read_from_the_post_itself(tmp_path):
    state = State(tmp_path)
    cfg = load_config()
    forecast_record(state, 1071, tournament="fall-futureeval-2026")
    forecast_record(state, 1072, tournament="fall-futureeval-2026")
    source = ScoreSource(
        {None: [listed_as_resolved(71, 1071), listed_as_resolved(72, 1072)]},
        posts_by_id={71: resolved_post(71, 1071, resolution="Zero", score=21.0)},  # post 72 cannot be read this time
    )
    assert housekeeping.update_scores(state, source, cfg, NOW, force=True) == 1
    assert source.read_posts == [71, 72]
    first = state.load_question(1071)
    assert first["resolved"] and first["resolution"] == "Zero" and first["scores"]["spot_peer_score"] == 21.0
    assert not state.load_question(1072).get("resolved")
    # the next check reads only what is still missing
    source.read_posts.clear()
    source.posts_by_id[72] = resolved_post(72, 1072, resolution="yes", score=-5.0)
    assert housekeeping.update_scores(state, source, cfg, NOW + timedelta(hours=6), force=True) == 1
    assert source.read_posts == [72]
    assert state.load_question(1072)["scores"]["spot_peer_score"] == -5.0


def test_the_number_of_single_reads_per_check_is_limited(tmp_path):
    state = State(tmp_path)
    cfg = load_config()
    posts = {}
    for i in range(5):
        forecast_record(state, 1080 + i)
        posts[80 + i] = resolved_post(80 + i, 1080 + i)
    source = ScoreSource({None: [listed_as_resolved(80 + i, 1080 + i) for i in range(5)]}, posts_by_id=posts)
    found, report = housekeeping.find_resolved(source, cfg, 7, housekeeping.awaiting_scores(state, NOW), max_reads=2)
    assert len(source.read_posts) == 2 and sorted(found) == [1080, 1081]
    assert report["read one by one"] == (2, 2)


def test_status_names_the_newest_forecast_on_record_whatever_run_writes_it(tmp_path):
    from bot.alarm import Alarms
    from bot.budget import Brake

    cfg = load_config()
    state = State(tmp_path)
    state.save_question({"question_id": 1, "tournament": "minibench", "status": "forecasted",
                         "first_seen": "2026-12-20T13:50:00+00:00", "forecast_ts": "2026-12-20T14:10:28+00:00"})
    state.save_question({"question_id": 2, "tournament": "test", "status": "forecasted",
                         "first_seen": "2026-12-20T15:00:00+00:00", "forecast_ts": "2026-12-20T15:00:00+00:00"})
    now = datetime(2026, 12, 20, 14, 32, tzinfo=timezone.utc)
    # a housekeeping run that carries the "last run" of an earlier forecasting run along
    status = housekeeping.build_status(state, Brake(cfg, state), Alarms(state), cfg, now,
                                       {"mode": "forecast", "forecasted": 1})
    assert status["last_forecast_ts"] == "2026-12-20T14:10:28+00:00"
