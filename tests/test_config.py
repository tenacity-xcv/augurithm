from bot.config import load_config
from bot.pricing import price_for


def test_tiers_are_ordered_and_usable():
    cfg = load_config()
    names = [t.name for t in cfg.tiers]
    assert len(names) == len(set(names))
    costs = [t.est_usd for t in cfg.tiers]
    assert costs == sorted(costs) and costs[0] > 0
    for tier in cfg.tiers:
        assert tier.total_runs >= 1
        for alias in [tier.research.model] + [f.model for f in tier.forecasters]:
            price_for(cfg.model_id(alias))  # every model that is used has a price


def test_tiers_above_the_two_cheapest_forecast_with_one_model_only():
    cfg = load_config()
    rich = cfg.tiers[2:]
    assert rich and all(len(t.forecasters) == 1 for t in rich)
    assert len({t.forecasters[0].model for t in rich}) == 1
    runs = [t.total_runs for t in rich]
    assert runs[0] == 1 and runs == sorted(set(runs))  # a single run first, more only above it


def test_a_failed_single_run_can_be_rescued_by_a_model_the_tier_does_not_use():
    cfg = load_config()
    for tier in cfg.tiers:
        used = {f.model for f in tier.forecasters}
        assert any(alias in cfg.models and alias not in used for alias in ("opus", "sonnet", "haiku")), tier.name


def test_floor_tier_is_the_cheapest_tier_with_the_single_model():
    cfg = load_config()
    assert cfg.floor_tier == cfg.tiers[2].name


def test_unknown_floor_tier_is_rejected():
    from dataclasses import replace

    import pytest

    from bot.config import validate_config

    with pytest.raises(ValueError):
        validate_config(replace(load_config(), floor_tier="no-such-tier"))


def test_round_settings_that_would_divide_by_zero_or_never_end_are_rejected():
    from dataclasses import replace

    import pytest

    from bot.config import validate_config

    for bad in (
        {"minibench_arrival_spread_days": 0.0},
        {"minibench_arrival_spread_days": -1.0},
        {"minibench_arrival_window_days": 0},
        {"minibench_round_days": 0},
    ):
        with pytest.raises(ValueError):
            validate_config(replace(load_config(), **bad))


def test_repository_variables_that_are_not_numbers_are_ignored(monkeypatch, capsys):
    base = load_config()
    for raw in ("100 USD", "100,5", "-1", "nan", "inf"):
        monkeypatch.setenv("BOT_CALENDAR_MONTH_LIMIT_USD", raw)
        monkeypatch.setenv("BOT_MONTHLY_BUDGET_USD", raw)
        cfg = load_config()  # must not raise: a typing mistake would stop every run
        assert cfg.calendar_month_limit_usd == base.calendar_month_limit_usd
        assert cfg.monthly_budget_usd == base.monthly_budget_usd
    assert "ignoring BOT_CALENDAR_MONTH_LIMIT_USD" in capsys.readouterr().err
    monkeypatch.setenv("BOT_CALENDAR_MONTH_LIMIT_USD", " 250 ")
    monkeypatch.setenv("BOT_MONTHLY_BUDGET_USD", "")
    cfg = load_config()
    assert cfg.calendar_month_limit_usd == 250.0 and cfg.monthly_budget_usd == base.monthly_budget_usd
    monkeypatch.setenv("BOT_CALENDAR_MONTH_LIMIT_USD", "0")  # zero switches the limit off
    assert load_config().calendar_month_limit_usd == 0.0
