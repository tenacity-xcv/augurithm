"""Combine the individual runs into the forecast that gets submitted."""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Any

from .config import Config
from .forecast import Run
from .numeric import mixture, validate_cdf
from .questions import Q


class AggregationError(ValueError):
    pass


@dataclass
class Final:
    value: Any  # float | dict[str, float] | list[float]
    raw: Any  # the aggregate before clamping / flooring (for later analysis)
    method: str
    n_runs: int
    spread: float | None  # disagreement between runs (binary: max - min)


def aggregate_binary(values: list[float], cfg: Config) -> Final:
    if cfg.binary_aggregation == "mean":
        raw = statistics.fmean(values)
    else:
        raw = statistics.median(values)
    clamped = min(cfg.p_max, max(cfg.p_min, raw))
    return Final(
        value=clamped,
        raw=raw,
        method=cfg.binary_aggregation,
        n_runs=len(values),
        spread=(max(values) - min(values)) if len(values) > 1 else None,
    )


def aggregate_multiple_choice(dicts: list[dict[str, float]], options: list[str], cfg: Config) -> Final:
    combined: dict[str, float] = {}
    for option in options:
        column = [d[option] for d in dicts]
        if cfg.mc_aggregation == "median":
            combined[option] = statistics.median(column)
        else:
            combined[option] = statistics.fmean(column)
    total = sum(combined.values())
    if total <= 0:
        raise AggregationError("multiple choice probabilities sum to zero")
    raw = {o: v / total for o, v in combined.items()}
    final = apply_floor(raw, cfg.mc_floor)
    spread = max(max(d[o] for d in dicts) - min(d[o] for d in dicts) for o in options) if len(dicts) > 1 else None
    return Final(value=final, raw=raw, method=cfg.mc_aggregation, n_runs=len(dicts), spread=spread)


def apply_floor(probs: dict[str, float], floor: float) -> dict[str, float]:
    """Give every option at least `floor`, taking the mass proportionally from the rest."""
    n = len(probs)
    if n == 0:
        raise AggregationError("no options")
    floor = min(floor, 0.5 / n)
    pinned: set[str] = set()
    result = dict(probs)
    while True:
        newly = {o for o, p in result.items() if p < floor and o not in pinned}
        if not newly:
            break
        pinned |= newly
        free_mass = 1.0 - floor * len(pinned)
        free_total = sum(p for o, p in probs.items() if o not in pinned)
        result = {
            o: (floor if o in pinned else probs[o] * free_mass / free_total) for o in probs
        }
    # remove rounding drift on the largest option
    largest = max(result, key=result.get)  # type: ignore[arg-type]
    result[largest] = 1.0 - sum(p for o, p in result.items() if o != largest)
    return result


def aggregate(q: Q, runs: list[Run], cfg: Config) -> Final:
    ok = [r for r in runs if r.ok]
    if not ok:
        raise AggregationError("no successful runs")
    if q.qtype == "binary":
        return aggregate_binary([float(r.value) for r in ok], cfg)
    if q.qtype == "multiple_choice":
        return aggregate_multiple_choice([r.value for r in ok], q.options or [], cfg)
    if q.is_continuous:
        cdf = mixture(q, [r.value for r in ok])
        return Final(value=cdf, raw=None, method="mixture", n_runs=len(ok), spread=None)
    raise AggregationError(f"unsupported question type {q.qtype}")


def validate_final(q: Q, final: Final, cfg: Config) -> None:
    """Last check before anything is sent to Metaculus."""
    if q.qtype == "binary":
        p = final.value
        if not isinstance(p, float) or not (0.001 <= p <= 0.999):
            raise AggregationError(f"binary probability out of range: {p!r}")
    elif q.qtype == "multiple_choice":
        probs = final.value
        if set(probs) != set(q.options or []):
            raise AggregationError("multiple choice options do not match the question")
        if any(p <= 0 or p >= 1 for p in probs.values()):
            raise AggregationError("multiple choice probability outside (0, 1)")
        if abs(sum(probs.values()) - 1.0) > 1e-6:
            raise AggregationError("multiple choice probabilities do not sum to 1")
    elif q.is_continuous:
        validate_cdf(q, final.value)
    else:
        raise AggregationError(f"unsupported question type {q.qtype}")
