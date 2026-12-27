"""Loads config.toml into typed objects. Environment variables can override a few
operational settings so that they can be changed without a commit."""

from __future__ import annotations

import math
import os
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config.toml"

EFFORTS = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class ResearchSpec:
    model: str  # alias from [models]
    max_searches: int
    max_fetches: int
    effort: str


@dataclass(frozen=True)
class ForecasterSpec:
    model: str  # alias from [models]
    runs: int
    effort: str


@dataclass(frozen=True)
class Tier:
    name: str
    est_usd: float
    research: ResearchSpec
    forecasters: tuple[ForecasterSpec, ...]

    @property
    def total_runs(self) -> int:
        return sum(f.runs for f in self.forecasters)


@dataclass(frozen=True)
class Tournament:
    id: str | int
    name: str
    enabled: bool
    weight: float
    model: str  # "poisson" or "rounds"
    prior_per_day: float = 0.0
    slug: str | None = None
    # Last day (UTC) on which new questions are expected; None = no known end.
    questions_until: date | None = None

    @property
    def key(self) -> str:
        return str(self.slug or self.id)


@dataclass(frozen=True)
class Config:
    monthly_budget_usd: float
    cycle_day: int
    cost_safety_factor: float
    max_usd_per_question: float
    max_share_of_remaining: float
    # No question gets less than this tier while the budget can pay it for every question
    # still expected (None = no such floor).
    floor_tier: str | None
    # The provider's spend limit per calendar month (UTC); 0 = none.
    calendar_month_limit_usd: float

    live: bool
    max_parallel_questions: int
    max_parallel_llm_calls: int
    min_minutes_before_close: float
    rush_minutes_before_close: float
    per_question_timeout_minutes: float
    research_timeout_seconds: float
    forecast_timeout_seconds: float
    max_attempts_per_question: int

    p_min: float
    p_max: float
    mc_floor: float
    binary_aggregation: str
    mc_aggregation: str

    tournaments: tuple[Tournament, ...]
    minibench_round_anchor: date
    minibench_round_days: int
    minibench_questions_per_round: int
    minibench_arrival_window_days: int
    # A round's questions are counted as arriving evenly over this many days from 00:00 UTC of
    # its first day, when a round is split between two budget periods.
    minibench_arrival_spread_days: float
    test_tournament: str

    models: dict[str, str] = field(default_factory=dict)
    tiers: tuple[Tier, ...] = ()

    # A public page with a notice the bot watches (see bot/notice.py); None = not watched.
    credit_form_url: str | None = None
    credit_page_marker: str = ""
    credit_closed_notice: str = ""

    # Where the next season and its free LLM credits are announced (see bot/news.py): the
    # series behind the news page (None = not watched), the notebook with the resources
    # and the address of the next tournament.
    news_series: str | None = None
    news_resources: int | None = None
    news_next: str | None = None

    def model_id(self, alias: str) -> str:
        return self.models.get(alias, alias)

    def tier(self, name: str) -> Tier:
        for t in self.tiers:
            if t.name == name:
                return t
        raise KeyError(f"unknown tier {name!r}")

    def tournament(self, key: str | int) -> Tournament | None:
        for t in self.tournaments:
            if str(t.id) == str(key) or (t.slug and t.slug == str(key)):
                return t
        return None


def _env_float(name: str) -> float | None:
    """A setting from the environment (a repository variable). Empty means not set. A
    value that is not a plain number of at least zero is ignored with a warning: a typing
    mistake in a repository variable must not stop every run."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = float(raw.strip())
    except ValueError:
        value = float("nan")
    if not math.isfinite(value) or value < 0:
        print(f"config: ignoring {name}: not a number of at least zero", file=sys.stderr)
        return None
    return value


def _env_int(name: str) -> int | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    return int(raw)


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    path = Path(path or os.getenv("BOT_CONFIG") or DEFAULT_CONFIG_PATH)
    with open(path, "rb") as fh:
        raw: dict[str, Any] = tomllib.load(fh)

    b, r, p = raw["budget"], raw["run"], raw["postprocess"]
    mb = raw["minibench"]
    credits = raw.get("credits", {})

    tiers = []
    for t in raw["tier"]:
        rm, rs, rf, re_ = t["research"]
        forecasters = tuple(ForecasterSpec(m, int(n), e) for m, n, e in t["forecasters"])
        tiers.append(
            Tier(
                name=t["name"],
                est_usd=float(t["est_usd"]),
                research=ResearchSpec(rm, int(rs), int(rf), re_),
                forecasters=forecasters,
            )
        )

    tournaments = tuple(
        Tournament(
            id=t["id"],
            name=t.get("name", str(t["id"])),
            enabled=bool(t.get("enabled", True)),
            weight=float(t.get("weight", 1.0)),
            model=t.get("model", "poisson"),
            prior_per_day=float(t.get("prior_per_day", 0.0)),
            slug=t.get("slug"),
            questions_until=date.fromisoformat(str(t["questions_until"])) if t.get("questions_until") else None,
        )
        for t in raw["tournament"]
    )

    cfg = Config(
        monthly_budget_usd=_env_float("BOT_MONTHLY_BUDGET_USD") or float(b["monthly_budget_usd"]),
        cycle_day=_env_int("BOT_CYCLE_DAY") or int(b["cycle_day"]),
        cost_safety_factor=float(b.get("cost_safety_factor", 1.0)),
        max_usd_per_question=float(b["max_usd_per_question"]),
        max_share_of_remaining=float(b["max_share_of_remaining"]),
        floor_tier=(str(b["floor_tier"]) if b.get("floor_tier") else None),
        calendar_month_limit_usd=(
            _env_float("BOT_CALENDAR_MONTH_LIMIT_USD")
            if _env_float("BOT_CALENDAR_MONTH_LIMIT_USD") is not None
            else float(b.get("calendar_month_limit_usd", 0.0))
        ),
        live=bool(r.get("live", False)),
        max_parallel_questions=int(r["max_parallel_questions"]),
        max_parallel_llm_calls=int(r["max_parallel_llm_calls"]),
        min_minutes_before_close=float(r["min_minutes_before_close"]),
        rush_minutes_before_close=float(r["rush_minutes_before_close"]),
        per_question_timeout_minutes=float(r["per_question_timeout_minutes"]),
        research_timeout_seconds=float(r["research_timeout_seconds"]),
        forecast_timeout_seconds=float(r["forecast_timeout_seconds"]),
        max_attempts_per_question=int(r["max_attempts_per_question"]),
        p_min=float(p["p_min"]),
        p_max=float(p["p_max"]),
        mc_floor=float(p["mc_floor"]),
        binary_aggregation=p["binary_aggregation"],
        mc_aggregation=p["mc_aggregation"],
        tournaments=tournaments,
        minibench_round_anchor=date.fromisoformat(mb["round_anchor"]),
        minibench_round_days=int(mb["round_days"]),
        minibench_questions_per_round=int(mb["questions_per_round"]),
        minibench_arrival_window_days=int(mb["arrival_window_days"]),
        minibench_arrival_spread_days=float(mb.get("arrival_spread_days", mb["arrival_window_days"])),
        test_tournament=str(raw["test"]["tournament"]),
        models=dict(raw["models"]),
        tiers=tuple(tiers),
        credit_form_url=(str(credits["form_url"]) if credits.get("form_url") else None),
        credit_page_marker=str(credits.get("page_marker", "")),
        credit_closed_notice=str(credits.get("closed_notice", "")),
        news_series=(str(credits["news_series"]) if credits.get("news_series") else None),
        news_resources=(int(credits["resources_notebook"]) if credits.get("resources_notebook") else None),
        news_next=(str(credits["next_tournament"]) if credits.get("next_tournament") else None),
    )
    validate_config(cfg)
    return cfg


def validate_config(cfg: Config) -> None:
    if not cfg.tiers:
        raise ValueError("config: at least one tier is required")
    if not (0 < cfg.p_min < cfg.p_max < 1):
        raise ValueError("config: need 0 < p_min < p_max < 1")
    if not (1 <= cfg.cycle_day <= 28):
        raise ValueError("config: cycle_day must be between 1 and 28")
    if cfg.minibench_arrival_window_days <= 0 or cfg.minibench_arrival_spread_days <= 0:
        raise ValueError("config: [minibench] arrival_window_days and arrival_spread_days must be positive")
    if cfg.minibench_round_days <= 0:
        raise ValueError("config: [minibench] round_days must be positive")
    if cfg.monthly_budget_usd < 0:
        raise ValueError("config: monthly_budget_usd must not be negative")
    if cfg.calendar_month_limit_usd < 0:
        raise ValueError("config: calendar_month_limit_usd must not be negative")
    costs = [t.est_usd for t in cfg.tiers]
    if costs != sorted(costs):
        raise ValueError("config: tiers must be listed from cheapest to most expensive")
    if cfg.floor_tier is not None and cfg.floor_tier not in [t.name for t in cfg.tiers]:
        raise ValueError(f"config: floor_tier {cfg.floor_tier!r} is not a tier")
    if cfg.credit_form_url and not (cfg.credit_page_marker and cfg.credit_closed_notice):
        raise ValueError("config: [credits] needs page_marker and closed_notice next to form_url")
    for t in cfg.tiers:
        if t.total_runs < 1:
            raise ValueError(f"config: tier {t.name} has no forecast runs")
        specs = [(t.research.model, t.research.effort)] + [(f.model, f.effort) for f in t.forecasters]
        for model, effort in specs:
            if model not in cfg.models:
                raise ValueError(f"config: tier {t.name} uses unknown model alias {model!r}")
            if effort not in EFFORTS:
                raise ValueError(f"config: tier {t.name} uses unknown effort {effort!r}")
    for t in cfg.tournaments:
        if t.model not in ("poisson", "rounds"):
            raise ValueError(f"config: tournament {t.key}: unknown model {t.model!r}")
        if t.weight <= 0:
            raise ValueError(f"config: tournament {t.key}: weight must be positive")
    if cfg.binary_aggregation not in ("median", "mean"):
        raise ValueError("config: binary_aggregation must be 'median' or 'mean'")
    if cfg.mc_aggregation not in ("median", "mean"):
        raise ValueError("config: mc_aggregation must be 'median' or 'mean'")
