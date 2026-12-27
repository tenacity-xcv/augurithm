from datetime import datetime, timezone

from bot import standing
from bot.config import load_config


def entry(user_id, name, score, prize=None, questions=59, excluded=False):
    return {"user": {"id": user_id, "username": name}, "score": score, "rank": None, "prize": prize,
            "take": None, "percent_prize": None, "coverage": questions, "contribution_count": questions,
            "excluded": excluded}


BOARD = {
    "prize_pool": "1000.00", "finalized": True, "score_type": "spot_peer_tournament",
    "entries": [
        entry(1, "first", 1500.0, prize=120.0),
        entry(2, "metac-agent", 1100.0),            # a bot of the tournament itself: no prize
        entry(3, "second", 1000.0, prize=53.33),
        entry(7, "augurithm-bot", 600.0, prize=0.0),
        entry(8, "left-out", 5000.0, excluded=True),
        entry(9, "no-score", None),
        entry(10, "loser", -300.0),
    ],
}


def test_summary_says_where_the_bot_stands_and_what_scores_are_paid():
    s = standing.summarize({"id": 5, "name": "Round", "slug": "round"}, BOARD, 7, "augurithm-bot")
    assert s["participants"] == 5 and s["participants_with_positive_score"] == 4
    assert s["best_score"] == 1500.0 and s["median_score"] == 1000.0
    assert s["paid_participants"] == 2 and s["lowest_paid_score"] == 1000.0
    assert [h["username"] for h in s["house_bots"]] == ["metac-agent"] and s["house_bot_count"] == 1
    mine = s["mine"]
    assert mine["position"] == 4 and mine["score"] == 600.0 and mine["points_per_question"] == 10.2
    # share by the squared scores of all with a positive score
    total = 1500.0**2 + 1100.0**2 + 1000.0**2 + 600.0**2
    assert abs(mine["share_by_scores"] - 600.0**2 / total) < 1e-3
    # 600 points at the winner's price of a squared point are 19.20 USD: below the minimum payout
    assert mine["prize_at_this_average_on_all_questions_usd"] == 0.0
    assert mine["best_score_is_x_times_mine"] == 2.5


def test_a_late_starter_sees_what_its_average_would_earn_on_all_questions():
    board = dict(BOARD, entries=[entry(1, "first", 3000.0, prize=1500.0, questions=120),
                                 entry(7, "augurithm-bot", 200.0, prize=0.0, questions=10)])
    mine = standing.summarize({"id": 5}, board, 7, None)["mine"]
    # 20 points per question on 120 questions are 2400 points; (2400 / 3000)^2 * 1500 = 960
    assert mine["points_per_question"] == 20.0
    assert mine["prize_at_this_average_on_all_questions_usd"] == 960.0


def test_lines_for_the_status_page():
    s = standing.summarize({"id": 5, "name": "Round"}, BOARD, 7, "augurithm-bot")
    text = standing.lines({"boards": {"round": s}})[0]
    assert "number 4 with 600.0 points on 59 questions" in text
    assert "2 participants are paid, from 1000.0 points" in text
    assert "prize at this standing $0.00 (below the minimum payout of $50 nothing is paid)" in text
    assert standing.lines(None) == []
    missing = standing.summarize({"id": 5, "name": "Round"}, BOARD, 99, "nobody")
    assert "not on the leaderboard" in standing.lines({"boards": {"round": missing}})[0]


def test_round_slugs_follow_the_calendar_of_rounds():
    cfg = load_config()
    slugs = standing.round_slugs(cfg, datetime(2026, 12, 20, 15, tzinfo=timezone.utc))
    assert slugs == ["minibench-2026-12-14", "minibench-2026-11-30", "minibench-2026-11-16"]


def test_the_course_of_the_season_is_kept_and_shown():
    project = {"id": 5, "name": "Season", "start_date": "2026-09-28T16:00:00Z", "close_date": "2027-01-06T17:00:00Z",
               "forecasting_end_date": "2027-01-04T12:00:00Z", "questions_count": 340, "is_ongoing": True,
               "timeline": {"all_questions_closed": False, "latest_scheduled_resolve_time": "2027-01-08T00:00:00Z",
                            "nested": {"dropped": 1}}, "description": "long text that is not kept"}
    s = standing.summarize(project, BOARD, 7, "augurithm-bot")
    assert s["season"] == {"start_date": "2026-09-28T16:00:00Z", "forecasting_end_date": "2027-01-04T12:00:00Z",
                           "close_date": "2027-01-06T17:00:00Z", "is_ongoing": True, "questions_count": 340,
                           "timeline": {"all_questions_closed": False,
                                        "latest_scheduled_resolve_time": "2027-01-08T00:00:00Z"}}
    text = standing.lines({"boards": {"season": s}})[0]
    assert "340 questions listed, forecasting ends 2027-01-04; the bot is number 4" in text
    # the close of the last question listed is a day of its own, shown first; one day is said once
    s["season"]["timeline"]["last_spot_scoring_time"] = "2026-12-30T12:00:00Z"
    text = standing.lines({"boards": {"season": s}})[0]
    assert "340 questions listed, the last one listed closes 2026-12-30, forecasting ends 2027-01-04; the bot" in text
    s["season"]["timeline"]["last_spot_scoring_time"] = "2027-01-04T09:00:00Z"
    assert "340 questions listed, the last one listed closes 2027-01-04; the bot" in standing.lines({"boards": {"season": s}})[0]
    # a project that says nothing about its course changes nothing
    assert standing.summarize({"id": 5}, BOARD, 7, None)["season"] == {}
    assert "questions listed" not in standing.lines({"boards": {"round": standing.summarize({"id": 5}, BOARD, 7, None)}})[0]
