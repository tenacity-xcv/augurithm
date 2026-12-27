"""The private comment that accompanies every forecast (tournament rule: each
forecast needs a comment with the reasoning)."""

from __future__ import annotations

from typing import Any

from .aggregate import Final
from .forecast import Research, Run
from .numeric import format_value, quantiles_from_cdf
from .questions import Q, as_stored

# Metaculus asks bots to keep comments within reasonable limits, also private ones. The
# comment carries the reasoning of the run closest to the combined forecast and the
# research report; the full record of every run is kept in the bot's own state.
MAX_COMMENT_CHARS = 9500
MAIN_RATIONALE_CHARS = 4000
RESEARCH_CHARS = 4000


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + " […]"


def _short_model(model: str) -> str:
    return model.replace("claude-", "")


def describe_final(q: Q, final: Final) -> str:
    if q.qtype == "binary":
        return f"{final.value:.1%} Yes"
    if q.qtype == "multiple_choice":
        ranked = sorted(final.value.items(), key=lambda kv: -kv[1])
        return "; ".join(f"{name}: {p:.1%}" for name, p in ranked)
    qs = quantiles_from_cdf(q, final.value)
    return (
        f"median {format_value(q, qs[50])}, 50% interval {format_value(q, qs[25])} to {format_value(q, qs[75])}, "
        f"90% interval {format_value(q, qs[5])} to {format_value(q, qs[95])}"
    )


def describe_run(q: Q, run: Run) -> str:
    if not run.ok:
        return f"failed ({run.error})"
    if q.qtype == "binary":
        return f"{run.value:.1%}"
    if q.qtype == "multiple_choice":
        ranked = sorted(run.value.items(), key=lambda kv: -kv[1])
        return ", ".join(f"{name} {p:.0%}" for name, p in ranked[:4])
    qs = quantiles_from_cdf(q, run.value, levels=(5, 50, 95))
    return f"median {format_value(q, qs[50])} (90%: {format_value(q, qs[5])} to {format_value(q, qs[95])})"


def pick_main_run(q: Q, runs: list[Run], final: Final) -> Run | None:
    """The run whose answer is closest to the aggregate: its reasoning represents the forecast."""
    ok = [r for r in runs if r.ok]
    if not ok:
        return None
    if q.qtype == "binary":
        return min(ok, key=lambda r: abs(r.value - final.raw))
    if q.qtype == "multiple_choice":
        return min(ok, key=lambda r: sum(abs(r.value[o] - final.raw[o]) for o in final.raw))
    return min(ok, key=lambda r: sum(abs(a - b) for a, b in zip(r.value, final.value)))


def build_comment(q: Q, final: Final, runs: list[Run], research: Research, tier: str) -> str:
    ok = [r for r in runs if r.ok]
    main = pick_main_run(q, runs, final)
    parts: list[str] = []
    parts.append(f"**Forecast: {describe_final(q, final)}**")
    how = (
        f"Method: web research ({_short_model(research.model) if research.model else 'none'}, "
        f"{len(research.queries)} searches), then "
    )
    if len(ok) == 1:
        how += "one forecast."
    else:
        how += f"{len(ok)} independent forecasts combined by {final.method}."
    if q.qtype == "binary" and abs(final.value - final.raw) > 1e-9:
        how += f" {'Aggregate' if len(ok) > 1 else 'Forecast'} before the bounds were applied: {final.raw:.1%}."
    parts.append(how + f" Configuration: {tier}.")

    lines = [f"- {_short_model(r.model)} ({r.effort}): {describe_run(q, r)}" for r in runs]
    parts.append("**Individual forecasts**\n" + "\n".join(lines))

    if main is not None:
        which = "the run closest to the combined forecast, " if len(ok) > 1 else ""
        parts.append(
            f"**Reasoning** ({which}{_short_model(main.model)})\n\n"
            + _clip(main.rationale, MAIN_RATIONALE_CHARS)
        )
    if research.report:
        parts.append("**Research report**\n\n" + _clip(research.report, RESEARCH_CHARS))
    text = "\n\n".join(parts)
    return _clip(text, MAX_COMMENT_CHARS)


def detail_record(
    q: Q,
    final: Final,
    runs: list[Run],
    research: Research,
    tier: str,
    plan: dict[str, Any],
    comment: str,
) -> dict[str, Any]:
    """Everything needed to analyse this forecast later. Stored sealed until the question closes."""

    def run_dict(r: Run) -> dict[str, Any]:
        value: Any = r.value
        if q.is_continuous and r.ok:
            value = {str(k): v for k, v in quantiles_from_cdf(q, r.value, levels=(1, 5, 25, 50, 75, 95, 99)).items()}
        return {
            "model": r.model,
            "effort": r.effort,
            "ok": r.ok,
            "value": value,
            "declared": r.declared,
            "parse_path": r.parse_path,
            "repaired": r.repaired,
            "error": r.error,
            "usd": round(r.usd, 5),
            "seconds": round(r.seconds, 1),
            "rationale": r.rationale,
            "cdf": r.value if (q.is_continuous and r.ok) else None,
        }

    scale = None
    if q.is_continuous:
        scale = {
            "lower_bound": q.lower_bound,
            "upper_bound": q.upper_bound,
            "zero_point": q.zero_point,
            "open_lower_bound": q.open_lower_bound,
            "open_upper_bound": q.open_upper_bound,
            "cdf_size": q.cdf_size,
            "unit": q.unit,
        }
    return {
        "title": q.title,
        "type": q.qtype,
        "options": q.options,
        "question": as_stored(q),
        "scale": scale,
        "tier": tier,
        "plan": plan,
        "final": final.value,
        "final_raw": final.raw,
        "method": final.method,
        "spread": final.spread,
        "summary": describe_final(q, final),
        "research": {
            "ok": research.ok,
            "model": research.model,
            "usd": round(research.usd, 5),
            "seconds": round(research.seconds, 1),
            "queries": research.queries,
            "fetched": research.fetched,
            "fetches": research.fetches,
            "fresh_pages": research.fresh_pages,
            "n_sources": research.n_sources,
            "report": research.report,
            "error": research.error,
        },
        "runs": [run_dict(r) for r in runs],
        "comment": comment,
    }
