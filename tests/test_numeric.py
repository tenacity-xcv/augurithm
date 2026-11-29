import numpy as np
import pytest

from bot.fakes import canned_answer, sample_questions
from bot.forecast import finalise_value, interpret
from bot.numeric import NumericError, cdf_rules, mixture, percentiles_to_cdf, quantiles_from_cdf, validate_cdf


def by_title(fragment):
    return next(q for q in sample_questions() if fragment in q.title)


@pytest.mark.parametrize("fragment", ["both bounds open", "closed bounds", "log scale", "discrete", "date"])
def test_every_continuous_type_gives_a_valid_cdf(fragment):
    q = by_title(fragment)
    for variant in range(3):
        parsed, _ = interpret(q, canned_answer(q, variant))
        cdf, declared = finalise_value(q, parsed)
        size, min_step, max_step = cdf_rules(q)
        assert len(cdf) == size
        validate_cdf(q, cdf)
        assert declared is not None


def test_closed_bounds_are_exact_and_open_bounds_leave_mass():
    closed = by_title("closed bounds")
    cdf = percentiles_to_cdf(closed, {5: 10, 25: 30, 50: 45, 75: 60, 95: 85})
    assert cdf[0] == 0.0 and cdf[-1] == 1.0
    opened = by_title("both bounds open")
    cdf = percentiles_to_cdf(opened, {5: 10, 25: 30, 50: 45, 75: 60, 95: 85})
    assert cdf[0] >= 0.001 and cdf[-1] <= 0.999


def test_quantiles_round_trip():
    q = by_title("both bounds open")
    declared = {5: 20.0, 25: 35.0, 50: 45.0, 75: 55.0, 95: 70.0}
    cdf = percentiles_to_cdf(q, declared)
    back = quantiles_from_cdf(q, cdf, levels=(25, 50, 75))
    for level in (25, 50, 75):
        assert back[level] == pytest.approx(declared[level], abs=1.5)


def test_mass_beyond_open_bound_when_forecast_exceeds_range():
    q = by_title("both bounds open")  # range 0..100
    cdf = percentiles_to_cdf(q, {5: 60, 25: 80, 50: 95, 75: 110, 95: 140})
    assert cdf[-1] < 0.75  # a good part of the mass lies above the upper bound
    validate_cdf(q, cdf)


def test_wrong_unit_is_rejected_not_submitted():
    q = by_title("both bounds open")  # range 0..100, answer given a million times too large
    with pytest.raises(NumericError):
        percentiles_to_cdf(q, {5: 10e6, 25: 30e6, 50: 45e6, 75: 60e6, 95: 85e6})


def test_point_mass_like_forecast_is_capped_but_valid():
    q = by_title("closed bounds")
    cdf = percentiles_to_cdf(q, {1: 49.9, 5: 49.95, 25: 49.99, 50: 50.0, 75: 50.01, 95: 50.05, 99: 50.1})
    validate_cdf(q, cdf)


def test_discrete_point_mass_on_lower_bound():
    q = by_title("discrete")  # outcomes 0..10
    cdf = percentiles_to_cdf(q, {5: 0, 25: 0, 50: 0, 75: 0, 95: 1})
    validate_cdf(q, cdf)
    assert cdf[1] - cdf[0] > 0.5  # most of the mass sits on the outcome 0


def test_mixture_is_valid_and_widens():
    q = by_title("both bounds open")
    a = percentiles_to_cdf(q, {5: 10, 25: 15, 50: 20, 75: 25, 95: 30})
    b = percentiles_to_cdf(q, {5: 60, 25: 65, 50: 70, 75: 75, 95: 80})
    mix = mixture(q, [a, b])
    validate_cdf(q, mix)
    qs = quantiles_from_cdf(q, mix, levels=(5, 50, 95))
    assert qs[5] < 20 and qs[95] > 70  # the mixture keeps both modes instead of averaging them away
    assert np.allclose(mix, (np.array(a) + np.array(b)) / 2, atol=1e-9)


def test_mixture_of_closed_bound_cdfs_keeps_exact_ends():
    q = by_title("closed bounds")
    cdfs = [percentiles_to_cdf(q, {5: 10 + i, 25: 30 + i, 50: 45 + i, 75: 60 + i, 95: 85 + i}) for i in range(3)]
    mix = mixture(q, cdfs)
    assert mix[0] == 0.0 and mix[-1] == 1.0


def test_validate_catches_broken_cdfs():
    q = by_title("closed bounds")
    good = percentiles_to_cdf(q, {5: 10, 25: 30, 50: 45, 75: 60, 95: 85})
    with pytest.raises(NumericError):
        validate_cdf(q, good[:-1])  # wrong length
    flat = list(good)
    flat[100] = flat[99]  # not increasing
    with pytest.raises(NumericError):
        validate_cdf(q, flat)
    bad_end = list(good)
    bad_end[-1] = 0.98  # closed bound must end at 1
    with pytest.raises(NumericError):
        validate_cdf(q, bad_end)
    spike = [0.0] + [0.0 + 0.00005 * i for i in range(1, 100)] + [1.0 - 0.00005 * (200 - i) for i in range(100, 201)]
    with pytest.raises(NumericError):
        validate_cdf(q, spike)  # one step far above the 0.2 cap


# ------------------------------------------------------------------- unit mix-up guard
def test_magnitude_guard_rejects_answers_in_the_wrong_unit():
    from bot.fakes import sample_questions
    from bot.forecast import check_magnitude, finalise_value
    from bot.numeric import NumericError

    q = next(x for x in sample_questions() if x.qtype == "numeric" and x.open_upper_bound and x.zero_point is None)
    pcts = [1, 5, 10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 99]
    inside = dict(zip(pcts, [10, 20, 25, 30, 35, 40, 45, 50, 55, 60, 70, 80, 95]))
    check_magnitude(q, inside)
    beyond = {p: v + 150 for p, v in inside.items()}  # beyond the open upper bound: allowed
    check_magnitude(q, beyond)
    thousandfold = {p: v * 1000 for p, v in inside.items()}  # answered in the wrong unit
    with pytest.raises(NumericError):
        check_magnitude(q, thousandfold)
    with pytest.raises(NumericError):
        finalise_value(q, thousandfold)
    with pytest.raises(NumericError):
        check_magnitude(q, {p: -v * 1000 for p, v in inside.items()})


def test_magnitude_guard_ignores_dates():
    from bot.fakes import sample_questions
    from bot.forecast import check_magnitude

    q = next(x for x in sample_questions() if x.qtype == "date")
    check_magnitude(q, {50.0: 1.0})  # no exception: dates are checked by the conversion itself


def test_fallback_parser_rejects_contradictory_percentiles():
    from bot.fakes import sample_questions
    from bot.forecast import _from_llm_parse

    q = next(x for x in sample_questions() if x.qtype == "numeric")
    good = {"found": True, "percentiles": [{"percentile": p, "value": v} for p, v in zip([5, 25, 50, 75, 95], [10, 20, 30, 40, 50])]}
    assert _from_llm_parse(q, good) == {5.0: 10.0, 25.0: 20.0, 50.0: 30.0, 75.0: 40.0, 95.0: 50.0}
    bad = {"found": True, "percentiles": [{"percentile": p, "value": v} for p, v in zip([5, 25, 50, 75, 95], [10, 20, 30, 40, -4000])]}
    assert _from_llm_parse(q, bad) is None
