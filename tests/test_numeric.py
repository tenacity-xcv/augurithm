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


# ---- declared values beyond the bounds -------------------------------------------------
import warnings as _warnings
from datetime import datetime as _dt, timezone as _tz

import numpy as _np
import pytest as _pytest

from bot.fakes import sample_questions as _sample_questions
from bot.numeric import NumericError as _NumericError, percentiles_to_cdf as _to_cdf, validate_cdf as _validate

_P = [1, 5, 10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 99]
_QS = {q.title: q for q in _sample_questions()}
_OPEN = _QS["Synthetic numeric question, both bounds open?"]  # 0..100
_CLOSED = _QS["Synthetic numeric question, closed bounds?"]  # 0..100
_LOG = _QS["Synthetic numeric question, log scale?"]  # 1..100000, open above
_DISC = _QS["Synthetic discrete question (0 to 10)?"]
_DATE = _QS["Synthetic date question?"]  # 2027..2028, open above


def _ts(y, m, d):
    return _dt(y, m, d, tzinfo=_tz.utc).timestamp()


@_pytest.mark.parametrize(
    "q, vals",
    [
        (_OPEN, [10, 20, 30, 40, 45, 48, 50, 52, 55, 60, 70, 80, 95]),
        (_OPEN, [40, 60, 80, 90, 95, 99, 105, 120, 140, 160, 200, 250, 290]),
        (_OPEN, [-50, -20, -5, 0, 5, 10, 20, 30, 40, 50, 60, 70, 80]),
        (_CLOSED, [10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 100, 100, 100]),
        (_CLOSED, [0, 0, 0, 0, 10, 20, 30, 40, 50, 60, 70, 80, 90]),
        (_LOG, [3, 8, 15, 40, 80, 150, 300, 600, 1200, 2500, 6000, 12000, 40000]),
        (_DISC, [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 2, 3, 4]),
        (_DISC, [3, 4, 5, 6, 7, 8, 9, 9, 10, 10, 10, 10, 10]),
        (_DATE, [_ts(2027, 2, 1) + i * 86400 * 25 for i in range(13)]),
    ],
)
def test_same_result_as_the_library_wherever_the_library_accepts(q, vals):
    from forecasting_tools import NumericDistribution, Percentile

    with _warnings.catch_warnings():
        _warnings.simplefilter("ignore")
        expected = [
            float(p.percentile)
            for p in NumericDistribution.from_question(
                [Percentile(percentile=p / 100.0, value=float(v)) for p, v in zip(_P, vals)], q.ft
            ).get_cdf()
        ]
    assert _to_cdf(q, dict(zip(_P, vals))) == expected


def test_a_far_tail_beyond_an_open_bound_is_kept():
    # the library alone rejects this run because the 99th percentile lies far outside
    cdf = _to_cdf(_OPEN, dict(zip(_P, [10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 150, 250, 450])))
    _validate(_OPEN, cdf)
    assert 0.78 < cdf[-1] < 0.82  # 80% at the upper bound, the rest beyond it

    late = [_ts(2027, 6, 1), _ts(2027, 9, 1), _ts(2027, 12, 1), _ts(2028, 3, 1), _ts(2028, 6, 1), _ts(2028, 9, 1),
            _ts(2029, 1, 1), _ts(2029, 6, 1), _ts(2030, 1, 1), _ts(2031, 1, 1), _ts(2033, 1, 1), _ts(2035, 1, 1),
            _ts(2040, 1, 1)]
    cdf = _to_cdf(_DATE, dict(zip(_P, late)))
    _validate(_DATE, cdf)
    assert 0.10 < cdf[-1] < 0.20  # the 10th percentile is one month before the upper bound


def test_a_forecast_entirely_beyond_an_open_bound_is_kept():
    cdf = _to_cdf(_OPEN, dict(zip(_P, [130, 135, 140, 145, 150, 155, 160, 165, 170, 175, 180, 185, 190])))
    _validate(_OPEN, cdf)
    assert cdf[-1] < 0.05  # almost everything lies above the range
    all_late = [_ts(2028, 6, 1) + i * 86400 * 200 for i in range(13)]
    cdf = _to_cdf(_DATE, dict(zip(_P, all_late)))
    assert cdf[-1] < 0.05


def test_values_that_cannot_answer_the_question_are_rejected():
    with _pytest.raises(_NumericError):  # far beyond a closed bound
        _to_cdf(_CLOSED, dict(zip(_P, [10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 200, 300, 400])))
    with _pytest.raises(_NumericError):  # nothing near the range, bound closed
        _to_cdf(_CLOSED, dict(zip(_P, [130 + 5 * i for i in range(13)])))
    with _pytest.raises(_NumericError):  # before a closed lower bound of a date question
        _to_cdf(_DATE, dict(zip(_P, [_ts(2020, 1, 1) + i * 86400 * 10 for i in range(13)])))
    with _pytest.raises(_NumericError):  # straddling the range without touching it
        _to_cdf(_OPEN, dict(zip(_P, [-90, -80, -70, -60, -50, -40, 140, 150, 160, 170, 180, 190, 200])))
