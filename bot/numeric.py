"""Continuous questions (numeric, discrete, date): percentiles -> CDF, validation
against the Metaculus API rules, and aggregation.

The conversion itself is delegated to forecasting-tools (the code Metaculus uses for
its own bots). On top of that this module checks the final CDF against the published
API rules, so that a malformed forecast is caught before it is submitted.
"""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np

from .questions import Q

DEFAULT_INBOUND = 200


class NumericError(ValueError):
    pass


def percentiles_to_cdf(q: Q, declared: dict[float, float]) -> list[float]:
    """declared: percentile (0-100) -> value in question units (timestamps for dates).

    Returns the CDF heights at the question's evaluation points.
    """
    from forecasting_tools import NumericDistribution, Percentile

    if len(declared) < 2:
        raise NumericError("need at least two percentiles")
    items = sorted(declared.items())
    pcts = [p for p, _ in items]
    vals = [float(v) for _, v in items]
    if any(not np.isfinite(v) for v in vals):
        raise NumericError("non-finite percentile value")
    if any(p <= 0 or p >= 100 for p in pcts):
        raise NumericError("percentiles must lie strictly between 0 and 100")
    check_against_bounds(q, pcts, vals)
    try:
        # The library's own check of the declared percentiles also rejects honest
        # forecasts whose tail lies far beyond an OPEN bound (typical for "when will X
        # happen" questions). That one check is replaced by check_against_bounds above;
        # everything else, including the library's check of the finished CDF, stays.
        dist = NumericDistribution(
            declared_percentiles=[Percentile(percentile=p / 100.0, value=v) for p, v in zip(pcts, vals)],
            open_upper_bound=bool(q.open_upper_bound),
            open_lower_bound=bool(q.open_lower_bound),
            upper_bound=float(q.upper_bound),
            lower_bound=float(q.lower_bound),
            zero_point=q.zero_point,
            cdf_size=q.cdf_size,
            is_date=q.qtype == "date",
            strict_validation=False,
        )
        dist._check_percentile_spacing()
        dist.declared_percentiles = dist._check_and_update_repeating_values(dist.declared_percentiles)
        cdf = [float(point.percentile) for point in dist.get_cdf()]
    except NumericError:
        raise
    except Exception as exc:  # the library raises ValueError / ValidationError
        raise NumericError(_short(str(exc))) from exc
    validate_cdf(q, cdf)
    return cdf


# A median this many range-widths outside the range is a unit mix-up, not a forecast.
MAX_WIDTHS_OUTSIDE_RANGE = 10.0


def check_against_bounds(q: Q, pcts: list[float], vals: list[float]) -> None:
    """Reject declared values that cannot be a sensible answer to this question.

    Beyond a closed bound nothing can happen, so values far beyond it mean the question
    was misread. Beyond an open bound anything can happen: the tail may reach as far as
    the forecaster likes, and the whole forecast may lie there. Only a median that is
    many range-widths away (thousands instead of units, and the like) is rejected.
    """
    lo, hi = float(q.lower_bound), float(q.upper_bound)
    width = hi - lo
    if width <= 0:
        raise NumericError("question range is empty")
    if q.qtype != "date":
        median = vals[min(range(len(pcts)), key=lambda i: abs(pcts[i] - 50.0))]
        if median > hi + MAX_WIDTHS_OUTSIDE_RANGE * width or median < lo - MAX_WIDTHS_OUTSIDE_RANGE * width:
            raise NumericError("values far outside the question's range (unit mix-up?)")
    if not q.open_upper_bound and max(vals) > hi + 2 * width:
        raise NumericError("values far beyond the closed upper bound")
    if not q.open_lower_bound and min(vals) < lo - 2 * width:
        raise NumericError("values far beyond the closed lower bound")
    near = [v for v in vals if lo - 0.25 * width <= v <= hi + 0.25 * width]
    if not near:
        all_above_open = q.open_upper_bound and all(v > hi for v in vals)
        all_below_open = q.open_lower_bound and all(v < lo for v in vals)
        if not (all_above_open or all_below_open):
            raise NumericError("no declared value is near the question's range")


def _short(text: str, limit: int = 240) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def cdf_rules(q: Q) -> tuple[int, float, float]:
    """(number of points, minimum step, maximum step) for this question."""
    size = int(q.cdf_size or DEFAULT_INBOUND + 1)
    inbound = size - 1
    min_step = 0.01 / inbound
    max_step = 0.2 * (DEFAULT_INBOUND / inbound)
    return size, min_step, max_step


def validate_cdf(q: Q, cdf: list[float]) -> None:
    """Raise NumericError unless the CDF satisfies the Metaculus API rules."""
    size, min_step, max_step = cdf_rules(q)
    if len(cdf) != size:
        raise NumericError(f"CDF has {len(cdf)} points, question needs {size}")
    arr = np.asarray(cdf, dtype=float)
    if not np.all(np.isfinite(arr)):
        raise NumericError("CDF contains non-finite values")
    if arr.min() < 0.0 or arr.max() > 1.0:
        raise NumericError("CDF values must lie in [0, 1]")
    steps = np.diff(arr)
    tol = 1e-9
    if steps.min() < min_step - tol:
        raise NumericError(f"CDF step {steps.min():.3g} below minimum {min_step:.3g}")
    if steps.max() > max_step + tol:
        raise NumericError(f"CDF step {steps.max():.3g} above maximum {max_step:.3g}")
    if q.open_lower_bound:
        if arr[0] < 0.001 - tol:
            raise NumericError("open lower bound needs at least 0.1% below it")
    elif abs(arr[0]) > tol:
        raise NumericError("closed lower bound requires cdf[0] == 0")
    if q.open_upper_bound:
        if arr[-1] > 0.999 + tol:
            raise NumericError("open upper bound needs at least 0.1% above it")
    elif abs(arr[-1] - 1.0) > tol:
        raise NumericError("closed upper bound requires cdf[-1] == 1")


def mixture(q: Q, cdfs: list[list[float]]) -> list[float]:
    """Average the CDFs point by point (a mixture of the individual distributions).

    Every rule the API imposes is linear in the CDF, so the average of valid CDFs is
    valid again; disagreement between runs widens the result instead of being cut off.
    """
    if not cdfs:
        raise NumericError("no CDFs to aggregate")
    arr = np.mean(np.asarray(cdfs, dtype=float), axis=0)
    if not q.open_lower_bound:
        arr[0] = 0.0
    if not q.open_upper_bound:
        arr[-1] = 1.0
    out = [float(x) for x in np.round(arr, 10)]
    validate_cdf(q, out)
    return out


def x_axis(q: Q) -> list[float]:
    """Nominal values at the CDF evaluation points (handles log-scaled questions)."""
    size, _, _ = cdf_rules(q)
    lo, hi, zero = float(q.lower_bound), float(q.upper_bound), q.zero_point
    xs = []
    for i in range(size):
        loc = i / (size - 1)
        if zero is None:
            xs.append(lo + (hi - lo) * loc)
        else:
            ratio = (hi - zero) / (lo - zero)
            xs.append(lo + (hi - lo) * (ratio**loc - 1) / (ratio - 1))
    return xs


def quantiles_from_cdf(q: Q, cdf: list[float], levels: tuple[float, ...] = (5, 25, 50, 75, 95)) -> dict[float, float | None]:
    """Read quantiles off a CDF. None means the quantile lies outside the question range."""
    xs = x_axis(q)
    ys = np.asarray(cdf, dtype=float)
    out: dict[float, float | None] = {}
    for level in levels:
        target = level / 100.0
        if target < ys[0] or target > ys[-1]:
            out[level] = None
        else:
            out[level] = float(np.interp(target, ys, xs))
    return out


def format_value(q: Q, value: float | None) -> str:
    if value is None:
        return "outside range"
    if q.qtype == "date":
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d")
    if abs(value) >= 1000:
        return f"{value:,.0f}"
    if abs(value) >= 10:
        return f"{value:.1f}"
    return f"{value:.3g}"
