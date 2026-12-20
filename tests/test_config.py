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
