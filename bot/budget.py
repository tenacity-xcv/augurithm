"""The budget brake.

Goal: spend the monthly budget (use it or lose it) where it buys the most expected
prize money, without ever running dry before the cycle ends.

How it decides, per question:
  1. remaining = monthly budget - spend recorded in the current billing cycle
  2. demand    = expected number of further questions until the cycle ends,
                 weighted by how much a question of each tournament is worth
  3. allowance = remaining * weight / (demand + weight), minus a reserve that keeps
                 the cheapest tier affordable for every question still expected
  4. tier      = the richest tier whose expected cost fits the allowance
                 (expected cost = real average from the ledger, config value as prior),
                 and not less than the floor tier while the remaining budget can pay
                 that tier for every question still expected

The expected number of questions is a prior from the tournament pages that is updated
with what the bot actually observes, so the plan corrects itself over time.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable

from .config import Config, Tier, Tournament
from .state import UTC, State, parse_iso

PRIOR_WEIGHT_DAYS = 10.0  # how many days of evidence the prior rate is worth
OBSERVATION_WINDOW_DAYS = 14.0
TIER_COST_PRIOR_WEIGHT = 3.0  # how many observed questions the config estimate is worth
MIN_WEIGHTED_DEMAND = 5.0  # never assume fewer weighted questions than this are still coming
# Margin of the floor in Brake.plan: "affordable for every question still expected" allows
# for this many more questions than expected (whichever is larger).
FLOOR_MARGIN_QUESTIONS = 2.0
FLOOR_MARGIN_SHARE = 0.15
ROUND_GAP_DAYS = 5.0  # a gap this long between arrivals marks a new round


def _month_add(year: int, month: int, delta: int) -> tuple[int, int]:
    idx = year * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


def cycle_bounds(now: datetime, cycle_day: int) -> tuple[datetime, datetime]:
    """Start (inclusive) and end (exclusive) of the billing cycle that contains `now`."""
    now = now.astimezone(UTC)
    start = datetime(now.year, now.month, cycle_day, tzinfo=UTC)
    if now < start:
        y, m = _month_add(now.year, now.month, -1)
        start = datetime(y, m, cycle_day, tzinfo=UTC)
    y, m = _month_add(start.year, start.month, 1)
    end = datetime(y, m, cycle_day, tzinfo=UTC)
    return start, end


@dataclass
class Plan:
    tier: Tier
    allowance_usd: float
    remaining_usd: float
    expected_cost_usd: float
    weighted_demand: float
    reason: str
    stop: bool = False  # True = budget exhausted, do not forecast

    def as_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier.name,
            "allowance_usd": round(self.allowance_usd, 4),
            "remaining_usd": round(self.remaining_usd, 4),
            "expected_cost_usd": round(self.expected_cost_usd, 4),
            "weighted_demand": round(self.weighted_demand, 2),
            "reason": self.reason,
            "stop": self.stop,
        }


class Brake:
    def __init__(
        self,
        cfg: Config,
        state: State,
        *,
        budget_override_usd: float | None = None,
    ):
        self.cfg = cfg
        self.state = state
        # With an override the brake only counts what this process spends (used to
        # demonstrate the brake on test questions without touching the real plan).
        self.budget_override_usd = budget_override_usd
        self._session_spend = 0.0
        self._session_committed = 0.0

    # ------------------------------------------------------------------ accounting
    def note_spend(self, usd: float) -> None:
        self._session_spend += usd

    def budget(self) -> float:
        if self.budget_override_usd is not None:
            return self.budget_override_usd
        return self.cfg.monthly_budget_usd

    def spent(self, now: datetime) -> float:
        if self.budget_override_usd is not None:
            return self._session_spend * self.cfg.cost_safety_factor
        start, end = cycle_bounds(now, self.cfg.cycle_day)
        return self.state.spent_between(start, end) * self.cfg.cost_safety_factor

    def remaining(self, now: datetime) -> float:
        return self.budget() - self.spent(now)

    # ------------------------------------------------------- expected question flow
    def _arrivals(self, records: Iterable[dict[str, Any]], tournament: Tournament) -> list[datetime]:
        times = []
        for rec in records:
            if rec.get("tournament") != tournament.key:
                continue
            ts = parse_iso(rec.get("first_seen"))
            if ts is not None:
                times.append(ts)
        return sorted(times)

    def _first_observation(self, records: Iterable[dict[str, Any]]) -> datetime | None:
        times = [parse_iso(r.get("first_seen")) for r in records if r.get("tournament") != "test"]
        times = [t for t in times if t is not None]
        return min(times) if times else None

    def expected_poisson(
        self, tournament: Tournament, records: list[dict[str, Any]], now: datetime, until: datetime
    ) -> float:
        if tournament.questions_until is not None:
            # the question stream of this tournament ends with that day
            last_day = tournament.questions_until + timedelta(days=1)
            until = min(until, datetime(last_day.year, last_day.month, last_day.day, tzinfo=UTC))
        days_left = max(0.0, (until - now).total_seconds() / 86400)
        first = self._first_observation(records)
        observed_days = 0.0
        if first is not None:
            observed_days = min(OBSERVATION_WINDOW_DAYS, max(0.0, (now - first).total_seconds() / 86400))
        window_start = now - timedelta(days=observed_days)
        n_obs = sum(1 for t in self._arrivals(records, tournament) if t >= window_start)
        rate = (tournament.prior_per_day * PRIOR_WEIGHT_DAYS + n_obs) / (PRIOR_WEIGHT_DAYS + observed_days)
        return rate * days_left

    def _config_round_start(self, day: date) -> date:
        anchor = self.cfg.minibench_round_anchor
        n = (day - anchor).days // self.cfg.minibench_round_days
        return anchor + timedelta(days=n * self.cfg.minibench_round_days)

    def expected_rounds(
        self, tournament: Tournament, records: list[dict[str, Any]], now: datetime, until: datetime
    ) -> float:
        """Questions arrive in rounds: a burst in the first days, then nothing.

        The current round is detected from the data (a burst after a quiet gap). Only
        if nothing has been seen yet does the configured calendar decide. The next
        rounds are expected every `round_days` after the start of the latest one.
        """
        cfg = self.cfg
        per_round = float(cfg.minibench_questions_per_round)
        window = timedelta(days=cfg.minibench_arrival_window_days)
        round_len = timedelta(days=cfg.minibench_round_days)
        arrivals = self._arrivals(records, tournament)

        expected = 0.0
        if arrivals:
            # latest cluster of arrivals = current (or most recent) round
            cluster_start = arrivals[-1]
            count = 1
            for earlier, later in zip(reversed(arrivals[:-1]), reversed(arrivals)):
                if (later - earlier) >= timedelta(days=ROUND_GAP_DAYS):
                    break
                cluster_start = earlier
                count += 1
            if now - cluster_start < window:
                expected += max(0.0, per_round - count)
            next_start = cluster_start + round_len
            while next_start <= now:
                # A round that is due and has not shown a question yet is most likely
                # late, not cancelled: keep expecting it, with less weight the longer it
                # stays away, and give it up once its arrival window has passed.
                overdue = now - next_start
                if overdue < window:
                    still_possible = min(1.0, max(0.0, (until - now) / window))
                    expected += per_round * min(1.0 - overdue / window, still_possible)
                next_start += round_len
        else:
            start_day = self._config_round_start(now.date())
            current_start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=UTC)
            if now - current_start < window:
                share_left = 1.0 - (now - current_start) / window
                expected += per_round * share_left
            next_start = current_start + round_len

        while next_start < until:
            share = min(1.0, (until - next_start) / window)
            expected += per_round * share
            next_start += round_len
        return expected

    def expected_remaining(self, now: datetime) -> dict[str, float]:
        """Expected number of further questions per tournament until the cycle ends."""
        _, end = cycle_bounds(now, self.cfg.cycle_day)
        records = self.state.all_questions()
        out: dict[str, float] = {}
        for t in self.cfg.tournaments:
            if not t.enabled:
                continue
            if t.model == "rounds":
                out[t.key] = self.expected_rounds(t, records, now, end)
            else:
                out[t.key] = self.expected_poisson(t, records, now, end)
        return out

    # --------------------------------------------------------------- tier economics
    def expected_tier_costs(self) -> dict[str, float]:
        """Posterior mean cost per question for each tier (config value as prior)."""
        sums: dict[str, float] = {}
        counts: dict[str, int] = {}
        for rec in self.state.all_questions():
            tier = rec.get("tier")
            cost = rec.get("cost_usd")
            if not tier or cost is None or rec.get("status") != "forecasted":
                continue
            if rec.get("tournament") == "test":
                # Questions of the testing area are forecast again in every test run and
                # their record adds the costs up: not the cost of one question.
                continue
            sums[tier] = sums.get(tier, 0.0) + float(cost)
            counts[tier] = counts.get(tier, 0) + 1
        out = {}
        for tier in self.cfg.tiers:
            n = counts.get(tier.name, 0)
            total = sums.get(tier.name, 0.0)
            mean = (tier.est_usd * TIER_COST_PRIOR_WEIGHT + total) / (TIER_COST_PRIOR_WEIGHT + n)
            out[tier.name] = mean * self.cfg.cost_safety_factor
        # keep the ladder monotone so a noisy estimate cannot make a richer tier look cheaper
        running = 0.0
        for tier in self.cfg.tiers:
            running = max(running, out[tier.name])
            out[tier.name] = running
        return out

    # ------------------------------------------------------------------- the decision
    def plan(
        self,
        tournament_key: str,
        now: datetime,
        *,
        question_weight: float = 1.0,
        minutes_to_close: float | None = None,
        committed_usd: float = 0.0,
    ) -> Plan:
        """Decide the tier for one question.

        committed_usd: allowances already handed to questions that are being worked
        on in parallel and have not been booked in the ledger yet.
        """
        cfg = self.cfg
        tiers = list(cfg.tiers)
        cheapest = tiers[0]
        costs = self.expected_tier_costs()
        remaining = self.remaining(now) - committed_usd

        t = cfg.tournament(tournament_key)
        weight = (t.weight if t else 0.5) * max(0.1, min(2.0, question_weight or 1.0))

        if self.budget_override_usd is not None:
            expected = {}
        else:
            expected = self.expected_remaining(now)
        demand = 0.0
        count = 0.0
        for key, n in expected.items():
            tt = cfg.tournament(key)
            demand += n * (tt.weight if tt else 0.5)
            count += n
        demand = max(demand, MIN_WEIGHTED_DEMAND)

        if remaining < costs[cheapest.name]:
            return Plan(
                tier=cheapest,
                allowance_usd=max(0.0, remaining),
                remaining_usd=remaining,
                expected_cost_usd=costs[cheapest.name],
                weighted_demand=demand,
                reason="budget exhausted for this cycle",
                stop=True,
            )

        share = remaining * weight / (demand + weight)
        reserve = count * costs[cheapest.name]
        allowance = min(
            share,
            remaining - reserve,
            remaining * cfg.max_share_of_remaining,
            cfg.max_usd_per_question,
        )
        allowance = max(allowance, costs[cheapest.name])

        chosen = cheapest
        for tier in tiers:
            if costs[tier.name] <= allowance:
                chosen = tier
        reason = "richest tier within allowance"

        # The allowance is small for a question of low weight, and for the last questions
        # of a cycle (the demand above never drops below MIN_WEIGHTED_DEMAND). Such a
        # question still gets the configured floor tier, or the richest tier below it,
        # if the budget can pay that tier for every question still expected, this one
        # and a margin included: the steps of the ladder up to the floor tier add far
        # more to a forecast than the steps above it.
        if cfg.floor_tier is not None:
            floor_index = [t.name for t in tiers].index(cfg.floor_tier)
            ahead = count + max(FLOOR_MARGIN_QUESTIONS, FLOOR_MARGIN_SHARE * count) + 1.0
            ceiling = min(cfg.max_usd_per_question, remaining * cfg.max_share_of_remaining)
            for tier in tiers[tiers.index(chosen) + 1: floor_index + 1]:
                cost = costs[tier.name]
                if cost * ahead <= remaining and cost <= ceiling:
                    chosen = tier
                    reason = "floor: the budget pays this tier for every expected question"

        if minutes_to_close is not None and minutes_to_close < cfg.rush_minutes_before_close:
            # little time left: prefer a tier that finishes fast
            rush_index = min(1, len(tiers) - 1)
            if tiers.index(chosen) > rush_index:
                chosen = tiers[rush_index]
                reason = "question closes soon: fast tier"

        return Plan(
            tier=chosen,
            allowance_usd=allowance,
            remaining_usd=remaining,
            expected_cost_usd=costs[chosen.name],
            weighted_demand=demand,
            reason=reason,
        )

    def summary(self, now: datetime) -> dict[str, Any]:
        start, end = cycle_bounds(now, self.cfg.cycle_day)
        spent = self.spent(now)
        expected = self.expected_remaining(now) if self.budget_override_usd is None else {}
        days_left = (end - now).total_seconds() / 86400
        return {
            "cycle_start": start.date().isoformat(),
            "cycle_end": end.date().isoformat(),
            "days_left": round(days_left, 1),
            "budget_usd": round(self.budget(), 2),
            "spent_usd": round(spent, 2),
            "remaining_usd": round(self.budget() - spent, 2),
            "expected_questions": {k: round(v, 1) for k, v in expected.items()},
            "tier_costs_usd": {k: round(v, 3) for k, v in self.expected_tier_costs().items()},
        }


def is_finite_probability(p: float) -> bool:
    return isinstance(p, (int, float)) and math.isfinite(p) and 0.0 < p < 1.0
