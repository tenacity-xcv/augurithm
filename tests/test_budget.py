from datetime import datetime, timedelta, timezone

import pytest

from bot.budget import Brake, cycle_bounds
from bot.config import load_config
from bot.state import State, iso

UTC = timezone.utc


def dt(*args):
    return datetime(*args, tzinfo=UTC)


def make(tmp_path, **overrides):
    """Config, state and brake. The provider's limit per calendar month is switched off
    unless a test asks for it: most tests are about one billing cycle."""
    from dataclasses import replace

    overrides.setdefault("calendar_month_limit_usd", 0.0)
    cfg = replace(load_config(), **overrides)
    state = State(tmp_path)
    return cfg, state, Brake(cfg, state)


def add_question(state, qid, tournament, first_seen, status="forecasted", tier=None, cost=None):
    state.save_question(
        {"question_id": qid, "tournament": tournament, "first_seen": iso(first_seen), "status": status,
         "tier": tier, "cost_usd": cost}
    )


def spend(state, when, usd):
    state.record_spend({"ts": iso(when), "usd": usd, "model": "m"})


# ----------------------------------------------------------------------------- cycles
def test_cycle_bounds_inside_and_across_months():
    assert cycle_bounds(dt(2026, 12, 20), 14) == (dt(2026, 12, 14), dt(2027, 1, 14))
    assert cycle_bounds(dt(2026, 12, 5), 14) == (dt(2026, 11, 14), dt(2026, 12, 14))
    assert cycle_bounds(dt(2026, 12, 14), 14) == (dt(2026, 12, 14), dt(2027, 1, 14))
    assert cycle_bounds(dt(2027, 1, 3), 28) == (dt(2026, 12, 28), dt(2027, 1, 28))


def test_spend_counts_only_the_current_cycle(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=14)
    spend(state, dt(2026, 12, 10), 30.0)  # previous cycle
    spend(state, dt(2026, 12, 15), 12.5)
    spend(state, dt(2026, 12, 20), 2.5)
    now = dt(2026, 12, 21)
    assert brake.spent(now) == pytest.approx(15.0)
    assert brake.remaining(now) == pytest.approx(cfg.monthly_budget_usd - 15.0)


def test_safety_factor_scales_spend(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=14, cost_safety_factor=1.2)
    spend(state, dt(2026, 12, 15), 10.0)
    assert brake.spent(dt(2026, 12, 16)) == pytest.approx(12.0)


# ------------------------------------------------------- limit per calendar month
def test_month_bounds():
    from bot.budget import month_bounds

    assert month_bounds(dt(2026, 12, 20, 10)) == (dt(2026, 12, 1), dt(2027, 1, 1))
    assert month_bounds(dt(2027, 1, 1)) == (dt(2027, 1, 1), dt(2027, 2, 1))
    assert month_bounds(dt(2027, 2, 28, 23, 59)) == (dt(2027, 2, 1), dt(2027, 3, 1))


def test_calendar_month_limit_binds_although_the_cycle_has_money(tmp_path):
    # December 2026 as it happened: 55 USD from 1 to 8 December came out of the previous
    # cycle's credit, the new cycle started on the 9th and looked half full on the 20th.
    cfg, state, brake = make(tmp_path, cycle_day=9, calendar_month_limit_usd=100.0)
    names = [t.name for t in cfg.tiers]
    spend(state, dt(2026, 12, 2), 55.0)
    spend(state, dt(2026, 12, 15), 41.0)
    now = dt(2026, 12, 19, 12)
    assert brake.remaining(now) == pytest.approx(59.0)  # the billing cycle looks comfortable
    assert brake.month_spent(now) == pytest.approx(96.0)  # the calendar month is nearly used up
    plan = brake.plan("fall-futureeval-2026", now)
    unlimited = Brake(replace_limit(cfg, 0.0), state).plan("fall-futureeval-2026", now)
    assert names.index(plan.tier.name) < names.index(unlimited.tier.name)
    assert plan.reason.endswith("(calendar month)")
    assert plan.remaining_usd == pytest.approx(4.0)
    assert not plan.stop


def replace_limit(cfg, limit):
    from dataclasses import replace

    return replace(cfg, calendar_month_limit_usd=limit)


def test_calendar_month_limit_would_have_slowed_december_down_in_time(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9, calendar_month_limit_usd=100.0)
    names = [t.name for t in cfg.tiers]
    spend(state, dt(2026, 12, 2), 55.0)
    spend(state, dt(2026, 12, 12), 6.0)
    # 14 December, a MiniBench round starts: 39 USD are left in the calendar month for it
    now = dt(2026, 12, 14, 2)
    plan = brake.plan("minibench", now)
    by_cycle = Brake(replace_limit(cfg, 0.0), state).plan("minibench", now)
    assert names.index(plan.tier.name) < names.index(by_cycle.tier.name)
    expected = sum(brake.expected_remaining(now, dt(2027, 1, 1)).values())
    assert plan.expected_cost_usd * expected <= 39.0  # this tier fits for every question of the month


def test_cycle_binds_when_the_calendar_month_has_room(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9, calendar_month_limit_usd=100.0)
    spend(state, dt(2026, 12, 20), 95.0)  # the credit of the cycle is nearly used up ...
    now = dt(2027, 1, 3)  # ... and a new calendar month has begun
    assert brake.month_spent(now) == 0.0
    plan = brake.plan("fall-futureeval-2026", now)
    same = Brake(replace_limit(cfg, 0.0), state).plan("fall-futureeval-2026", now)
    assert plan.tier.name == same.tier.name and plan.allowance_usd == pytest.approx(same.allowance_usd)
    assert not plan.reason.endswith("(calendar month)")


def test_at_the_limit_by_the_ledger_the_cheapest_tier_goes_on(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9, calendar_month_limit_usd=100.0)
    spend(state, dt(2026, 12, 2), 55.0)
    spend(state, dt(2026, 12, 15), 47.7)  # 102.70 in the calendar month, 47.70 in the cycle
    now = dt(2026, 12, 20, 11)
    plan = brake.plan("fall-futureeval-2026", now)
    # the ledger runs a little ahead of the provider: no stop of its own, but nothing rich either
    assert not plan.stop
    assert plan.tier.name == cfg.tiers[0].name
    assert plan.reason.startswith("limit of the calendar month reached by the ledger")


def test_after_a_refusal_the_provider_decides_until_the_month_ends(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9, calendar_month_limit_usd=100.0)
    spend(state, dt(2026, 12, 2), 55.0)
    spend(state, dt(2026, 12, 15), 47.7)
    now = dt(2026, 12, 20, 11)
    by_cycle = Brake(replace_limit(cfg, 0.0), state).plan("fall-futureeval-2026", now)
    assert brake.limit_refusal(now) is None
    brake.note_limit_refusal(now)
    assert brake.limit_refusal(now)["month"] == "2026-12"
    assert brake.limit_refusal(now)["month_spent_usd"] == pytest.approx(102.7)
    # refused requests cost nothing; if one is accepted again the limit was raised:
    # either way the billing cycle sets the tier, so the bot carries on by itself
    plan = brake.plan("fall-futureeval-2026", now)
    assert not plan.stop and plan.tier.name == by_cycle.tier.name
    assert plan.tier.name != cfg.tiers[0].name
    # the record belongs to its month: January is planned with the limit again
    january = dt(2027, 1, 2)
    assert brake.limit_refusal(january) is None
    spend(state, dt(2027, 1, 1, 12), 99.95)
    assert brake.plan("fall-futureeval-2026", january).tier.name == cfg.tiers[0].name


def test_a_raised_limit_in_the_configuration_ends_the_override_of_a_refusal(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9, calendar_month_limit_usd=100.0)
    spend(state, dt(2026, 12, 2), 55.0)
    spend(state, dt(2026, 12, 15), 47.7)  # 102.70 in the calendar month
    now = dt(2026, 12, 20, 11)
    brake.note_limit_refusal(now)
    assert brake.limit_refusal(now)["limit_usd"] == 100.0
    by_cycle = Brake(replace_limit(cfg, 0.0), state).plan("fall-futureeval-2026", now)
    # the same value, or a lower one: the refusal still decides
    for value in (100.0, 90.0):
        same = Brake(replace_limit(cfg, value), state).plan("fall-futureeval-2026", now)
        assert same.tier.name == by_cycle.tier.name and not same.reason.endswith("(calendar month)")
    # raised to 104: the month is planned again, and 1.30 is left of it for all that is expected
    raised = Brake(replace_limit(cfg, 104.0), state)
    plan = raised.plan("fall-futureeval-2026", now)
    assert not plan.stop
    assert plan.reason.endswith("(calendar month)")
    assert plan.remaining_usd == pytest.approx(1.3)
    names = [t.name for t in cfg.tiers]
    assert names.index(plan.tier.name) < names.index(by_cycle.tier.name)
    # a refusal under the raised value counts against that value
    raised.note_limit_refusal(dt(2026, 12, 21))
    assert raised.limit_refusal(dt(2026, 12, 21))["limit_usd"] == 104.0
    assert raised.plan("fall-futureeval-2026", dt(2026, 12, 21)).tier.name == by_cycle.tier.name


def test_repeated_refusals_keep_the_moment_the_first_one_came(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9, calendar_month_limit_usd=100.0)
    spend(state, dt(2026, 12, 2), 102.7)
    brake.note_limit_refusal(dt(2026, 12, 20, 10, 19))
    brake.note_limit_refusal(dt(2026, 12, 20, 10, 39))
    entry = brake.limit_refusal(dt(2026, 12, 20, 11))
    assert entry["at"] == "2026-12-20T10:19:00+00:00"
    assert entry["last_at"] == "2026-12-20T10:39:00+00:00"
    # a refusal in the next month starts a new record
    brake.note_limit_refusal(dt(2027, 1, 30, 8))
    assert brake.limit_refusal(dt(2027, 1, 30, 9))["at"] == "2027-01-30T08:00:00+00:00"
    assert brake.limit_refusal(dt(2026, 12, 20, 11)) is None


def test_spend_far_beyond_the_configured_limit_means_the_value_is_out_of_date(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9, calendar_month_limit_usd=100.0)
    spend(state, dt(2026, 12, 2), 55.0)
    spend(state, dt(2026, 12, 15), 50.1)  # 105.10: the provider accepted well past 100
    now = dt(2026, 12, 20, 11)
    by_cycle = Brake(replace_limit(cfg, 0.0), state).plan("fall-futureeval-2026", now)
    assert brake.plan("fall-futureeval-2026", now).tier.name == by_cycle.tier.name


def test_tier_never_rises_while_the_rest_of_the_month_shrinks(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9, calendar_month_limit_usd=100.0)
    names = [t.name for t in cfg.tiers]
    costs = {t.name: t.est_usd for t in cfg.tiers}
    spend(state, dt(2026, 12, 2), 58.5)
    spend(state, dt(2026, 12, 12), 40.0)  # month at 98.50, the cycle has 60 left
    seen = []
    now = dt(2026, 12, 20, 12)
    for hour in range(40):
        when = now + timedelta(hours=hour)
        plan = brake.plan("fall-futureeval-2026", when)
        assert not plan.stop
        seen.append(names.index(plan.tier.name))
        spend(state, when, costs[plan.tier.name])
        if brake.month_spent(when) >= 104.9:
            break
    assert seen == sorted(seen, reverse=True), seen
    assert seen[-1] == 0 and max(seen[-10:]) == 0  # at the limit it stays on the cheapest tier


def test_questions_in_work_do_not_lift_the_tier_at_the_limit(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9, calendar_month_limit_usd=100.0)
    spend(state, dt(2026, 12, 2), 55.0)
    spend(state, dt(2026, 12, 15), 44.8)  # 0.20 left in the month by the ledger
    now = dt(2026, 12, 20, 11)
    cheapest = cfg.tiers[0].name
    assert brake.plan("fall-futureeval-2026", now).tier.name == cheapest
    # two questions of the cheapest tier are in work: the third gets the cheapest tier as well
    busy = brake.plan("fall-futureeval-2026", now, committed_usd=0.18)
    assert busy.tier.name == cheapest and not busy.stop


def test_summary_shows_the_calendar_month(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9, calendar_month_limit_usd=100.0)
    spend(state, dt(2026, 12, 2), 55.0)
    spend(state, dt(2026, 12, 15), 47.7)
    info = brake.summary(dt(2026, 12, 20, 11))
    assert info["month"] == "2026-12" and info["month_limit_usd"] == 100.0
    assert info["month_spent_usd"] == pytest.approx(102.7)
    assert info["spent_usd"] == pytest.approx(47.7)
    from bot.housekeeping import status_markdown

    text = status_markdown({"updated": "x", "budget": info, "tournaments": {}, "alarms": {}, "last_run": {}})
    assert "- Calendar month 2026-12: spent $102.70 of the provider's limit of $100.00 per calendar month" in text
    plain = Brake(replace_limit(cfg, 0.0), state).summary(dt(2026, 12, 20, 11))
    assert plain["month_limit_usd"] is None
    brake.note_limit_refusal(dt(2026, 12, 20, 10, 19))
    text = status_markdown({"updated": "x", "budget": brake.summary(dt(2026, 12, 20, 11)), "tournaments": {},
                            "alarms": {}, "last_run": {}})
    assert "the provider refused requests in this month, first at 2026-12-20T10:19:00+00:00, last at 2026-12-20T10:19:00+00:00" in text
    brake.note_limit_refusal(dt(2026, 12, 20, 13, 50))
    text = status_markdown({"updated": "x", "budget": brake.summary(dt(2026, 12, 20, 15)), "tournaments": {},
                            "alarms": {}, "last_run": {}})
    assert "first at 2026-12-20T10:19:00+00:00, last at 2026-12-20T13:50:00+00:00" in text


# ------------------------------------------------------------------- expected questions
def test_poisson_prior_then_evidence(tmp_path):
    from dataclasses import replace

    cfg, state, brake = make(tmp_path, cycle_day=14)
    main = replace(cfg.tournament("fall-futureeval-2026"), questions_until=None)
    now = dt(2026, 12, 4)
    until = dt(2026, 12, 14)
    # nothing observed yet: the prior decides (3 per day for 10 days)
    assert brake.expected_poisson(main, [], now, until) == pytest.approx(30.0)
    # ten days of observation with only one question a day pull the rate down
    records = [
        {"tournament": main.key, "first_seen": iso(now - timedelta(days=d, hours=1))} for d in range(10)
    ]
    expected = brake.expected_poisson(main, records, now, until)
    assert 15 < expected < 25


def test_no_questions_are_expected_after_the_end_of_a_question_stream(tmp_path):
    from dataclasses import replace
    from datetime import date

    cfg, state, brake = make(tmp_path, cycle_day=9)
    main = replace(cfg.tournament("fall-futureeval-2026"), questions_until=date(2026, 12, 20), prior_per_day=3.0)
    until = dt(2027, 1, 9)
    open_end = replace(main, questions_until=None)
    # a week before the end: seven and a half days of arrivals instead of almost four weeks
    now = dt(2026, 12, 13, 12)
    assert brake.expected_poisson(open_end, [], now, until) == pytest.approx(3.0 * 26.5)
    assert brake.expected_poisson(main, [], now, until) == pytest.approx(3.0 * 7.5)
    # the last day counts in full, the day after counts nothing
    assert brake.expected_poisson(main, [], dt(2026, 12, 20), until) == pytest.approx(3.0)
    assert brake.expected_poisson(main, [], dt(2026, 12, 21), until) == 0.0
    assert brake.expected_poisson(main, [], dt(2026, 12, 28), until) == 0.0
    # an end after the budget cycle changes nothing
    later = replace(main, questions_until=date(2027, 2, 1))
    assert brake.expected_poisson(later, [], now, until) == pytest.approx(3.0 * 26.5)


def test_money_planned_for_questions_that_will_not_come_goes_to_the_others(tmp_path):
    from dataclasses import replace
    from datetime import date

    cfg = load_config()
    now = dt(2026, 12, 13, 12)

    def allowance(questions_until):
        tournaments = tuple(
            replace(t, questions_until=questions_until) if t.key == "fall-futureeval-2026" else t for t in cfg.tournaments
        )
        brake = Brake(replace(cfg, tournaments=tournaments, cycle_day=9), State(tmp_path))
        return brake.plan("minibench", now).allowance_usd

    assert allowance(date(2026, 12, 20)) > allowance(None) * 1.3


def test_rounds_calendar_before_anything_was_seen(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=14)
    mb = cfg.tournament("minibench")
    # 2026-11-30 is a round start by the configured calendar (2026-06-01 + 13 * 14 days)
    now = dt(2026, 11, 30, 6)
    until = dt(2026, 12, 14)
    expected = brake.expected_rounds(mb, [], now, until)
    assert 50 < expected <= 60  # almost the whole round is still to come, the next round starts at the cycle end
    # between rounds nothing is expected until the next round starts
    assert brake.expected_rounds(mb, [], dt(2026, 12, 8), dt(2026, 12, 14)) == pytest.approx(0.0)
    # a round that opens one day before the cycle ends counts by half: its questions come
    # within about two days (arrival_spread_days)
    partly = brake.expected_rounds(mb, [], dt(2026, 12, 8), dt(2026, 12, 15))
    assert partly == pytest.approx(60 * 1 / 2)
    assert brake.expected_rounds(mb, [], dt(2026, 12, 8), dt(2026, 12, 16)) == pytest.approx(60.0)


def test_rounds_follow_the_data_not_the_calendar(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=28)
    mb = cfg.tournament("minibench")
    # the real round started 2026-12-03, which contradicts the configured calendar
    start = dt(2026, 12, 3, 9)
    records = [{"tournament": mb.key, "first_seen": iso(start + timedelta(hours=3 * i))} for i in range(20)]
    now = dt(2026, 12, 5, 21)
    expected = brake.expected_rounds(mb, records, now, dt(2026, 12, 28))
    # 40 left in the running round, plus the round expected two weeks after the observed start
    assert expected == pytest.approx(40 + 60)
    # after the arrival window the running round is considered finished
    late = brake.expected_rounds(mb, records, dt(2026, 12, 11), dt(2026, 12, 15))
    assert late == pytest.approx(0.0)


def _round(key, start, n=60, hours=48):
    return [{"tournament": key, "first_seen": iso(start + timedelta(hours=hours * i / n))} for i in range(n)]


def test_a_round_that_is_due_but_not_seen_yet_is_still_expected(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9)
    mb = cfg.tournament("minibench")
    records = _round(mb.key, dt(2026, 12, 14, 1, 30))
    until = dt(2027, 1, 9)
    due = dt(2026, 12, 28, 1, 30)  # two weeks after the start of the last round
    # up to the moment it is due, the whole next round is expected
    assert brake.expected_rounds(mb, records, due - timedelta(hours=1), until) == pytest.approx(60.0)
    # no drop to zero when that moment passes without a question ...
    assert brake.expected_rounds(mb, records, due + timedelta(minutes=1), until) == pytest.approx(60.0, abs=0.1)
    # ... the expectation fades over the arrival window (6 days) ...
    assert brake.expected_rounds(mb, records, due + timedelta(hours=16), until) == pytest.approx(60 * (1 - 16 / 144))
    assert brake.expected_rounds(mb, records, due + timedelta(days=3), until) == pytest.approx(30.0)
    # ... and after that the round is given up
    assert brake.expected_rounds(mb, records, due + timedelta(days=6, hours=1), until) == pytest.approx(0.0)
    # a late round cannot bring more questions than fit before the budget renews
    assert brake.expected_rounds(mb, records, due + timedelta(hours=16), due + timedelta(hours=16 + 36)) == pytest.approx(60 * 36 / 48)
    assert brake.expected_rounds(mb, records, due + timedelta(hours=16), due + timedelta(hours=16 + 12)) == pytest.approx(60 * 12 / 48)


def test_a_round_that_opens_the_day_before_the_budget_renews_is_counted_by_half(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9)
    mb = cfg.tournament("minibench")
    # the round before began in the evening; the next one is due on Monday 2027-02-08
    records = _round(mb.key, dt(2027, 1, 25, 17, 45))
    now = dt(2027, 2, 1)
    # the credit renews on 2027-02-09 00:00: one day of the round falls into this cycle,
    # whatever the hour at which the round before began
    assert brake.expected_rounds(mb, records, now, dt(2027, 2, 9)) == pytest.approx(30.0)
    assert brake.expected_rounds(mb, records, now, dt(2027, 2, 10)) == pytest.approx(60.0)
    assert brake.expected_rounds(mb, records, now, dt(2027, 2, 8)) == pytest.approx(0.0)


def test_on_the_first_day_of_a_split_round_only_what_can_still_come_is_expected(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9)
    mb = cfg.tournament("minibench")
    until = dt(2027, 2, 9)  # the credit renews one day into the round of Monday 2027-02-08
    for hour, minute in ((1, 30), (17, 45)):  # the hour at which the round before began
        records = _round(mb.key, dt(2027, 1, 25, hour, minute))
        # before the first question: what fits between now and the end of the cycle at the
        # pace of a round (60 questions in two days), whatever the hour of the round before
        assert brake.expected_rounds(mb, records, dt(2027, 2, 8, 0, 0), until) == pytest.approx(30.0)
        assert brake.expected_rounds(mb, records, dt(2027, 2, 8, 12, 0), until) == pytest.approx(15.0)
        assert brake.expected_rounds(mb, records, dt(2027, 2, 8, 18, 0), until) == pytest.approx(7.5)
        # the same rule once questions of the round have been seen: no jump to the whole round
        seen = records + [
            {"tournament": mb.key, "first_seen": iso(dt(2027, 2, 8, 18, 0) + timedelta(minutes=10 * i))}
            for i in range(3)
        ]
        assert brake.expected_rounds(mb, seen, dt(2027, 2, 8, 18, 30), until) == pytest.approx(60 * 5.5 / 48)
        # in the new cycle the rest of the round is expected in full, then the round of
        # 02-22 and half of the round of 03-08 (the cycle ends one day into it again)
        assert brake.expected_rounds(mb, seen, dt(2027, 2, 9, 0, 30), dt(2027, 3, 9)) == pytest.approx(57 + 60 + 30)


def test_a_running_round_is_expected_in_full_while_the_period_is_long_enough(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9)
    mb = cfg.tournament("minibench")
    start = dt(2026, 12, 28, 3, 0)
    records = [{"tournament": mb.key, "first_seen": iso(start + timedelta(minutes=30 * i))} for i in range(10)]
    now = start + timedelta(hours=6)
    # two days or more to the end of the period: the 50 that are missing
    assert brake.expected_rounds(mb, records, now, now + timedelta(days=2)) == pytest.approx(50.0)
    assert brake.expected_rounds(mb, records, now, dt(2027, 1, 1)) == pytest.approx(50.0)
    # less than that: what can still come, and never more than is missing
    assert brake.expected_rounds(mb, records, now, now + timedelta(hours=12)) == pytest.approx(15.0)
    almost_done = records + [{"tournament": mb.key, "first_seen": iso(start + timedelta(hours=5, minutes=i))} for i in range(47)]
    assert brake.expected_rounds(mb, almost_done, now, now + timedelta(hours=12)) == pytest.approx(3.0)
    # a period that has ended expects nothing
    assert brake.expected_rounds(mb, records, now, now - timedelta(hours=1)) == pytest.approx(0.0)


def test_calendar_round_is_limited_by_the_end_of_the_period_too(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9)
    mb = cfg.tournament("minibench")
    # nothing on record: 2027-02-08 is a round start by the configured calendar
    assert brake.expected_rounds(mb, [], dt(2027, 2, 8, 12), dt(2027, 2, 9)) == pytest.approx(15.0)
    # a long period: the running round by the calendar, the next one and half of the third
    assert brake.expected_rounds(mb, [], dt(2027, 2, 8, 12), dt(2027, 3, 9)) == pytest.approx(60 * (1 - 12 / 144) + 60 + 30)


def test_first_day_of_a_split_round_gets_the_standard_configuration(tmp_path):
    """The credit renews one day into a round. The questions of that first day get the floor
    tier when the money pays it for what can still come before midnight, and the money
    is not kept for questions that arrive in the new cycle."""
    cfg, state, brake = make(tmp_path, cycle_day=9)
    mb = cfg.tournament("minibench")
    for i, rec in enumerate(_round(mb.key, dt(2027, 1, 25, 17, 45))):
        state.save_question({"question_id": 7000 + i, "status": "forecasted", **rec})
    spend(state, dt(2027, 1, 20), 88.0)  # 12 USD left for the first day of the round
    first = dt(2027, 2, 8, 17, 45)
    tiers = []
    for i in range(20):  # 20 questions before midnight, as on 2026-11-30
        when = first + timedelta(minutes=18 * i)
        state.save_question({"question_id": 8000 + i, "tournament": mb.key, "first_seen": iso(when), "status": "new"})
        plan = brake.plan(mb.key, when + timedelta(minutes=5))
        assert not plan.stop
        cost = brake.expected_tier_costs()[plan.tier.name]
        spend(state, when + timedelta(minutes=5), cost)
        state.save_question(
            {"question_id": 8000 + i, "tournament": mb.key, "first_seen": iso(when), "status": "forecasted",
             "tier": plan.tier.name, "cost_usd": cost}
        )
        tiers.append(plan.tier.name)
    assert tiers == [cfg.floor_tier] * 20
    assert brake.remaining(dt(2027, 2, 8, 23, 59)) >= 0.0


def test_first_question_of_a_late_round_is_counted_like_any_new_round(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9)
    mb = cfg.tournament("minibench")
    late_start = dt(2026, 12, 28, 17, 45)
    records = _round(mb.key, dt(2026, 12, 14, 1, 30)) + [{"tournament": mb.key, "first_seen": iso(late_start)}]
    # one question of the new round has been seen: 59 more, and the round after starts after the cycle
    assert brake.expected_rounds(mb, records, late_start + timedelta(minutes=5), dt(2027, 1, 9)) == pytest.approx(59.0)


def test_question_of_another_tournament_gets_no_windfall_while_a_round_is_late(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9)
    mb = cfg.tournament("minibench")
    for i, rec in enumerate(_round(mb.key, dt(2026, 12, 14, 1, 30))):
        state.save_question({"question_id": 5000 + i, "status": "forecasted", **rec})
    spend(state, dt(2026, 12, 15), 45.0)  # 55 USD left for the round that is due
    before = brake.plan("fall-futureeval-2026", dt(2026, 12, 28, 1, 0))
    while_late = brake.plan("fall-futureeval-2026", dt(2026, 12, 28, 9, 0))
    assert while_late.allowance_usd == pytest.approx(before.allowance_usd, rel=0.1)
    assert while_late.tier.name != cfg.tiers[-1].name


# ------------------------------------------------------------------------- the decision
def test_rich_tier_when_budget_is_plentiful(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=14)
    plan = brake.plan("minibench", dt(2026, 12, 13, 12))
    assert not plan.stop
    assert plan.tier.name == cfg.tiers[-1].name  # half a day left, full budget: spend it


def test_tier_falls_as_budget_shrinks(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=14)
    now = dt(2026, 11, 30, 6)  # a MiniBench round is starting, two weeks of cycle left
    names = [t.name for t in cfg.tiers]
    seen = []
    for spent in (0, 60, 85, 95, 99.2):
        state2 = State(tmp_path / f"s{spent}")
        b = Brake(cfg, state2)
        if spent:
            spend(state2, dt(2026, 11, 20), spent)
        plan = b.plan("minibench", now)
        seen.append(names.index(plan.tier.name))
    assert seen == sorted(seen, reverse=True)  # never a richer tier with less money
    assert seen[0] > seen[-1]
    assert seen[-1] == 0


def test_stop_when_nothing_is_left(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=14)
    spend(state, dt(2026, 12, 1), cfg.monthly_budget_usd - 0.01)
    plan = brake.plan("minibench", dt(2026, 12, 2))
    assert plan.stop


def test_reserve_keeps_every_expected_question_affordable(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=14)
    now = dt(2026, 11, 30, 6)
    spend(state, dt(2026, 11, 20), 92.0)  # 8 USD left for roughly 100 questions
    plan = brake.plan("minibench", now)
    assert not plan.stop
    assert plan.tier.name == cfg.tiers[0].name
    assert plan.allowance_usd <= 0.2


def test_higher_weight_gets_more(tmp_path):
    from dataclasses import replace

    cfg = load_config()
    tournaments = tuple(replace(t, weight=1.0) if t.key == "fall-futureeval-2026" else t for t in cfg.tournaments)
    cfg = replace(cfg, tournaments=tournaments, cycle_day=14)
    state = State(tmp_path)
    brake = Brake(cfg, state)
    spend(state, dt(2026, 11, 20), 70.0)
    now = dt(2026, 11, 30, 6)
    main = brake.plan("fall-futureeval-2026", now)
    mini = brake.plan("minibench", now)
    assert main.allowance_usd > mini.allowance_usd * 1.5


def test_low_weight_question_gets_the_floor_tier_if_the_budget_pays_it_for_all(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9)
    now = dt(2026, 12, 20, 10)  # a MiniBench round and a week of Fall tournament questions ahead
    spend(state, dt(2026, 12, 15), 47.0)
    expected = sum(brake.expected_remaining(now).values())
    floor = cfg.floor_tier
    cost = brake.expected_tier_costs()[floor]
    assert floor == cfg.tiers[2].name
    assert cost * (expected * 1.15 + 1) <= brake.remaining(now)  # affordable for all, with the margin
    low = brake.plan("fall-futureeval-2026", now, question_weight=0.3)
    assert low.allowance_usd < cost  # its own allowance would not pay for the tier
    assert low.tier.name == floor and low.reason.startswith("floor")
    assert low.expected_cost_usd == pytest.approx(cost)
    # without a floor tier the same question drops to a cheaper tier
    from dataclasses import replace

    plain = Brake(replace(cfg, floor_tier=None), state).plan("fall-futureeval-2026", now, question_weight=0.3)
    names = [t.name for t in cfg.tiers]
    assert names.index(plain.tier.name) < names.index(floor)


def test_floor_never_lifts_a_question_above_the_floor_tier(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9)
    names = [t.name for t in cfg.tiers]
    # plenty of money and nothing expected any more: the floor still stops at its tier
    spend(state, dt(2026, 12, 15), 60.0)
    plan = brake.plan("fall-futureeval-2026", dt(2027, 1, 7), question_weight=0.1)
    if plan.reason.startswith("floor"):
        assert names.index(plan.tier.name) <= names.index(cfg.floor_tier)
    for spent in (0, 40, 80):
        st = State(tmp_path / f"f{spent}")
        if spent:
            spend(st, dt(2026, 12, 15), spent)
        p = Brake(cfg, st).plan("fall-futureeval-2026", dt(2026, 12, 20, 10), question_weight=0.1)
        assert not p.reason.startswith("floor") or names.index(p.tier.name) <= names.index(cfg.floor_tier)


def test_last_questions_of_a_cycle_are_not_starved(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9)
    mb = cfg.tournament("minibench")
    start = dt(2026, 12, 28, 17, 45)
    for i, rec in enumerate(_round(mb.key, start, n=56)):
        state.save_question({"question_id": 6000 + i, "status": "forecasted", **rec})
    spend(state, dt(2026, 12, 15), 95.5)  # 4.50 USD left for the four questions still expected
    now = start + timedelta(hours=50)
    plan = brake.plan("minibench", now)
    cost = brake.expected_tier_costs()[cfg.floor_tier]
    assert plan.allowance_usd < cost  # the demand never drops below a minimum, so the allowance is small
    assert plan.tier.name == cfg.floor_tier


def test_floor_falls_with_the_budget_and_never_spends_what_is_not_there(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=9)
    names = [t.name for t in cfg.tiers]
    now = dt(2026, 12, 20, 10)
    seen = []
    for spent in (0, 47, 75, 90, 97, 99.5):
        state2 = State(tmp_path / f"s{spent}")
        b = Brake(cfg, state2)
        if spent:
            spend(state2, dt(2026, 12, 15), spent)
        plan = b.plan("fall-futureeval-2026", now, question_weight=0.3)
        expected = sum(b.expected_remaining(now).values())
        if not plan.stop and plan.reason.startswith("floor"):
            assert plan.expected_cost_usd * (expected + 1) <= b.remaining(now)
        seen.append(names.index(plan.tier.name))
    assert seen == sorted(seen, reverse=True)
    assert seen[-1] == 0


def test_floor_respects_the_limits_per_question(tmp_path):
    from dataclasses import replace

    cfg = replace(load_config(), cycle_day=14, max_usd_per_question=0.30)
    brake = Brake(cfg, State(tmp_path))
    # half a day before the budget renews with everything left: the cap per question still holds
    plan = brake.plan("minibench", dt(2026, 12, 13, 12), question_weight=0.3)
    assert brake.expected_tier_costs()[plan.tier.name] <= 0.30


def test_rush_uses_a_fast_tier(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=14)
    plan = brake.plan("minibench", dt(2026, 12, 13, 12), minutes_to_close=10)
    assert plan.tier.name in (cfg.tiers[0].name, cfg.tiers[1].name)


def test_real_costs_replace_the_configured_estimate(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=14)
    name = cfg.tiers[2].name
    before = brake.expected_tier_costs()[name]
    for i in range(12):
        add_question(state, 1000 + i, "minibench", dt(2026, 12, 1), tier=name, cost=cfg.tiers[2].est_usd * 3)
    after = brake.expected_tier_costs()
    assert after[name] > before * 2
    assert list(after.values()) == sorted(after.values())  # ladder stays monotone


def test_questions_of_the_testing_area_do_not_move_the_cost_estimates(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=14)
    before = brake.expected_tier_costs()
    name = cfg.tiers[1].name
    for i in range(7):
        # forecast in several test runs: the record holds the sum of all of them
        add_question(state, 2000 + i, "test", dt(2026, 12, 13), tier=name, cost=cfg.tiers[1].est_usd * 4)
    assert brake.expected_tier_costs() == before


def test_budget_override_counts_only_this_run(tmp_path):
    cfg = load_config()
    state = State(tmp_path)
    spend(state, datetime.now(UTC), 50.0)  # real spend must not matter for the demonstration
    brake = Brake(cfg, state, budget_override_usd=0.30)
    now = datetime.now(UTC)
    first = brake.plan("test", now)
    assert not first.stop and first.tier.name == cfg.tiers[0].name
    brake.note_spend(0.28)
    second = brake.plan("test", now)
    assert second.stop


def test_parallel_commitments_reduce_the_allowance(tmp_path):
    cfg, state, brake = make(tmp_path, cycle_day=14)
    spend(state, dt(2026, 12, 1), 97.0)
    now = dt(2026, 12, 13, 12)
    free = brake.plan("minibench", now)
    busy = brake.plan("minibench", now, committed_usd=2.5)
    assert busy.allowance_usd < free.allowance_usd
