"""Learn from resolved questions.

    python -m bot.analyze STATE_DIR [--tournament KEY] [--worst N]

Reads the bot's own records (the `state` branch) and prints a report: results per
tournament, a paired comparison of every model and aggregation variant on the same
questions, calibration, and costs. It only uses questions that have resolved.

Why paired comparisons: the tournament score of a forecast is
100 * (ln(our probability of what happened) - average of the same for the other bots).
The part about the other bots is identical for any two forecasts of the same question,
so the score difference between two candidate forecasts is simply
100 * (ln p_a - ln p_b). That can be computed from our own records alone, and it
removes the question-to-question noise that makes raw averages slow to learn from.

Numeric, discrete and date questions count half: Metaculus divides their log score by
two (see POINT_SCALE). All differences in the report are in tournament points.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .llm import MAX_FETCH_TOKENS

UNRESOLVED = {"", "annulled", "ambiguous", "none", "null"}
CONTINUOUS = ("numeric", "discrete", "date")
# Tournament points per unit of log score. Metaculus halves the log score of continuous
# questions. Checked on 2026-12-20 against the bot's own records: the recorded baseline
# score of all 33 resolved continuous questions equals 100 * ln(mass / baseline) / 2, and
# their recorded peer scores change about half as much per unit of log score as those of
# the binary questions.
POINT_SCALE = {"binary": 100.0, "multiple_choice": 100.0, "numeric": 50.0, "discrete": 50.0, "date": 50.0}
# Bounds and floor the bot applies when it combines runs (config.toml, [postprocess]).
P_MIN, P_MAX, MC_FLOOR = 0.01, 0.99, 0.005
MAX_MODELS_FOR_LINEUPS = 4
MAX_COMBINATIONS = 20
ALT_CLAMPS = [(0.001, 0.999), (0.005, 0.995), (0.01, 0.99), (0.02, 0.98), (0.03, 0.97), (0.05, 0.95)]
LOGIT_FACTORS = [0.7, 0.8, 0.9, 1.1, 1.25, 1.5]
CALIBRATION_EDGES = [0.0, 0.05, 0.15, 0.30, 0.50, 0.70, 0.85, 0.95, 1.0000001]
EPS = 1e-9
# What a research report says about pages it could not use, as a rough count: the words of a
# report, not what the page fetch itself returned (that is recorded since 2026-12-27).
# What a research report says about the pages it tried to read: a pattern, and words of which
# one must stand in the same sentence. Reports also speak of news ("refused to sign", "output
# was cut"), prices and polls ("stale"), and search results carry an age of their own.
REPORT_SAYS = {
    "a page was an old copy": (
        r"stale|cached|\bcache\b|older (?:copy|version|snapshot)|old(?:er)? snapshot",
        r"fetch|page|copy|returned|version|snapshot",
    ),
    "a page was cut off": (
        r"truncat|cut off",
        r"fetch|page|output|table|rows?\b|text|loaded|file|pdf|csv|snippet|tool",
    ),
    "an address was refused": (
        r"refus|not allowed|not permitted|only (?:opens|accepts) URLs",
        r"fetch|page|url|address|tool|link|site",
    ),
    "a page could not be opened or read": (
        r"could not (?:open|read|load|access|fetch|retrieve)|couldn.t (?:open|read|load|access|fetch)|"
        r"unable to (?:open|read|load|access|fetch|retrieve)|failed to load|did not load",
        None,
    ),
}
URL_RE = re.compile(r"https?://[^\s\)\]>\"'`]+")


def report_says(report: str, label: str) -> bool:
    """True if one sentence of the report says what the label names. Addresses are left out
    of the sentence first: their words are not the report's."""
    pattern, context = REPORT_SAYS[label]
    rx = re.compile(pattern, re.IGNORECASE)
    near = re.compile(context, re.IGNORECASE) if context else None
    for sentence in re.split(r"(?<=[.!?])\s+|\n", report or ""):
        sentence = URL_RE.sub(" ", sentence)
        if rx.search(sentence) and (near is None or near.search(sentence)):
            return True
    return False


# ------------------------------------------------------------------------- loading
def load_state(root: Path) -> list[dict[str, Any]]:
    """Question records joined with their published details (if any)."""
    out = []
    for path in sorted((root / "questions").glob("*.json")):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        detail_path = root / "details" / path.name
        if detail_path.exists():
            try:
                rec["_detail"] = json.loads(detail_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        out.append(rec)
    return out


def score_of(rec: dict[str, Any]) -> float | None:
    scores = rec.get("scores") or {}
    for key in ("spot_peer_score", "peer_score"):
        if scores.get(key) is not None:
            return float(scores[key])
    return None


# ------------------------------------------------------ probability of what happened
def _clean(resolution: Any) -> str:
    return str(resolution if resolution is not None else "").strip()


def _to_number(resolution: str, qtype: str) -> float | None:
    try:
        return float(resolution)
    except ValueError:
        pass
    if qtype == "date":
        try:
            dt = datetime.fromisoformat(resolution.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _location(scale: dict[str, Any], resolution: str, qtype: str) -> float | str | None:
    """Where the resolution lies in the question's range: 0 at the lower bound, 1 at the
    upper bound, "below" / "above" outside of it, None if it cannot be read."""
    lo, hi = float(scale["lower_bound"]), float(scale["upper_bound"])
    zero = scale.get("zero_point")
    low = resolution.lower()
    if low == "below_lower_bound":
        return "below"
    if low == "above_upper_bound":
        return "above"
    x = _to_number(resolution, qtype)
    if x is None:
        return None
    if x < lo:
        return "below"
    if x > hi:
        return "above"
    if zero is None:
        return (x - lo) / (hi - lo)
    zero = float(zero)
    try:
        return math.log((x - zero) / (lo - zero)) / math.log((hi - zero) / (lo - zero))
    except (ValueError, ZeroDivisionError):
        return None


def continuous_mass(cdf: list[float], scale: dict[str, Any], resolution: str, qtype: str) -> float | None:
    """Probability mass a CDF puts on the bucket that contains the resolution."""
    if not cdf or not scale:
        return None
    loc = _location(scale, resolution, qtype)
    if loc is None:
        return None
    if loc == "below":
        return max(cdf[0], 0.0)
    if loc == "above":
        return max(1.0 - cdf[-1], 0.0)
    inbound = len(cdf) - 1
    index = min(inbound - 1, max(0, int(math.floor(loc * inbound))))
    return max(cdf[index + 1] - cdf[index], 0.0)


def outcome_interval(
    cdf: list[float], scale: dict[str, Any], resolution: str, qtype: str
) -> tuple[float, float] | None:
    """The stretch of a CDF that belongs to the bucket of the resolution: (height at the
    lower edge, height at the upper edge). For a calibrated forecast the outcome is
    equally likely to sit anywhere in that stretch. Numeric questions have 200 narrow
    buckets; a discrete question may put most of its probability into one."""
    if not cdf or not scale:
        return None
    loc = _location(scale, resolution, qtype)
    if loc is None:
        return None
    if loc == "below":
        return 0.0, max(cdf[0], 0.0)
    if loc == "above":
        return min(cdf[-1], 1.0), 1.0
    inbound = len(cdf) - 1
    index = min(inbound - 1, max(0, int(math.floor(loc * inbound))))
    return cdf[index], cdf[index + 1]


def share_inside(interval: tuple[float, float], lo: float, hi: float) -> float:
    """Share of the interval that lies between the CDF heights lo and hi."""
    a, b = interval
    if b - a <= 1e-12:
        return 1.0 if lo <= a <= hi else 0.0
    return max(0.0, min(b, hi) - max(a, lo)) / (b - a)


def outcome_probability(qtype: str, value: Any, resolution: str, detail: dict[str, Any]) -> float | None:
    """The probability a forecast `value` gave to what actually happened."""
    if value is None:
        return None
    low = resolution.lower()
    if qtype == "binary":
        if low not in ("yes", "no"):
            return None
        p = float(value)
        return p if low == "yes" else 1.0 - p
    if qtype == "multiple_choice":
        if not isinstance(value, dict):
            return None
        for name, p in value.items():
            if name.strip().lower() == low:
                return float(p)
        return None
    if isinstance(value, list):
        return continuous_mass(value, detail.get("scale") or {}, resolution, qtype)
    return None


def point_scale(qtype: str | None) -> float:
    return POINT_SCALE.get(str(qtype), 100.0)


def points(p_a: float | None, p_b: float | None, qtype: str | None = "binary") -> float | None:
    """Score difference (a minus b) in tournament points."""
    if p_a is None or p_b is None:
        return None
    return point_scale(qtype) * (math.log(max(p_a, EPS)) - math.log(max(p_b, EPS)))


def run_value(qtype: str | None, run: dict[str, Any]) -> Any:
    return run.get("cdf") if qtype in CONTINUOUS else run.get("value")


def combine(detail: dict[str, Any], runs: list[dict[str, Any]]) -> Any:
    """The forecast the bot would have submitted from these runs alone. Same rules as
    bot/aggregate.py, with the method recorded for the question."""
    from .aggregate import apply_floor

    qtype = detail.get("type")
    method = detail.get("method")
    values = [run_value(qtype, r) for r in runs]
    if not values or any(v is None for v in values):
        return None
    if qtype == "binary":
        raw = statistics.fmean(values) if method == "mean" else statistics.median(values)
        return _clamp(float(raw), P_MIN, P_MAX)
    if qtype == "multiple_choice":
        options = list(detail.get("options") or detail.get("final") or [])
        pick = statistics.median if method == "median" else statistics.fmean
        try:
            combined = {o: pick([float(v[o]) for v in values]) for o in options}
        except (KeyError, TypeError):
            return None
        total = sum(combined.values())
        if total <= 0:
            return None
        return apply_floor({o: p / total for o, p in combined.items()}, MC_FLOOR)
    if qtype in CONTINUOUS:
        size = len(values[0])
        if any(len(v) != size for v in values):
            return None
        out = [statistics.fmean(v[i] for v in values) for i in range(size)]
        scale = detail.get("scale") or {}
        if not scale.get("open_lower_bound"):
            out[0] = 0.0
        if not scale.get("open_upper_bound"):
            out[-1] = 1.0
        return [round(x, 10) for x in out]
    return None


def short_model(name: str) -> str:
    return str(name).replace("claude-", "")


# ---------------------------------------------------------------------- statistics
def summary(values: list[float]) -> str:
    n = len(values)
    if n == 0:
        return "n=0"
    mean = statistics.fmean(values)
    if n < 2:
        return f"{mean:+7.2f} (n=1)"
    se = statistics.stdev(values) / math.sqrt(n)
    verdict = ""
    if n >= 20 and abs(mean) > 2 * se:
        verdict = "  <- outside two standard errors"
    return f"{mean:+7.2f} ± {se:5.2f} (n={n}){verdict}"


def _logit_scale(p: float, k: float) -> float:
    p = min(1 - 1e-6, max(1e-6, p))
    z = math.log(p / (1 - p)) * k
    return 1.0 / (1.0 + math.exp(-z))


def _clamp(p: float, lo: float, hi: float) -> float:
    return min(hi, max(lo, p))


# ------------------------------------------------------------------------ line-ups
def _type_group(qtype: str | None) -> str:
    return "continuous" if qtype in CONTINUOUS else str(qtype)


def _row(label: str, values: dict[str, list[float]]) -> str:
    return (
        f"| {label} | {summary(values.get('all', []))} | {summary(values.get('binary', []))} | "
        f"{summary(values.get('multiple_choice', []))} | {summary(values.get('continuous', []))} |"
    )


def _lineup_tables(resolved: list[tuple[dict[str, Any], dict[str, Any], str]]) -> list[str]:
    """What the bot would have scored with fewer runs: only some of the models, or fewer
    runs of one model. The runs are combined the way the bot combined them."""
    from itertools import combinations

    lines: list[str] = []
    add = lines.append
    usable = []  # (detail, resolution, probability of the submitted forecast, ok runs by model)
    not_reproduced = 0
    for _r, detail, res in resolved:
        qtype = detail.get("type")
        p_final = outcome_probability(qtype, detail.get("final"), res, detail)
        ok_runs = [run for run in detail.get("runs", []) if run.get("ok") and run_value(qtype, run) is not None]
        if p_final is None or not ok_runs:
            continue
        # Only questions whose submitted forecast these rules reproduce from all runs.
        p_again = outcome_probability(qtype, combine(detail, ok_runs), res, detail)
        if p_again is None or abs(math.log(max(p_again, EPS)) - math.log(max(p_final, EPS))) > 1e-6:
            not_reproduced += 1
            continue
        by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for run in ok_runs:
            by_model[str(run.get("model", "?"))].append(run)
        usable.append((detail, res, p_final, dict(by_model)))

    def diff(detail: dict[str, Any], res: str, p_final: float, runs: list[dict[str, Any]]) -> float | None:
        qtype = detail.get("type")
        return points(outcome_probability(qtype, combine(detail, runs), res, detail), p_final, qtype)

    add("### Line-ups")
    add("")
    add("The forecast the bot would have submitted from a part of its runs, minus the submitted forecast,")
    add("in tournament points per question. The runs are combined by the bot's own rules.")
    if not_reproduced:
        add(f"Left out: {not_reproduced} question(s) whose submitted forecast these rules do not reproduce.")
    add("")

    # a) only some of the models, on the questions where the same set of models ran
    groups: dict[tuple[str, ...], list[tuple[dict[str, Any], str, float, dict[str, list[dict[str, Any]]]]]] = defaultdict(list)
    for item in usable:
        groups[tuple(sorted(item[3]))].append(item)
    shown = False
    for models in sorted(groups, key=lambda m: -len(groups[m])):
        items = groups[models]
        if len(models) < 2 or len(models) > MAX_MODELS_FOR_LINEUPS:
            continue
        shown = True
        add(f"Questions forecast by {', '.join(short_model(m) for m in models)} (n={len(items)}), "
            "using all runs of the models named:")
        add("")
        add("| Models used | All types | Binary | Multiple choice | Numeric/discrete/date |")
        add("|---|---|---|---|---|")
        for size in range(1, len(models)):
            for subset in combinations(models, size):
                values: dict[str, list[float]] = defaultdict(list)
                for detail, res, p_final, by_model in items:
                    d = diff(detail, res, p_final, [run for m in subset for run in by_model[m]])
                    if d is not None:
                        values["all"].append(d)
                        values[_type_group(detail.get("type"))].append(d)
                add(_row(" + ".join(short_model(m) for m in subset), values))
        add("")
    if not shown:
        add("No question was forecast by more than one model.")
        add("")

    # b) fewer runs of the same model
    max_runs: dict[str, int] = defaultdict(int)
    for _detail, _res, _p, by_model in usable:
        for model, runs in by_model.items():
            max_runs[model] = max(max_runs[model], len(runs))
    rows: list[str] = []
    for model in sorted(max_runs):
        if max_runs[model] < 2:
            continue
        for k in range(1, max_runs[model] + 1):
            values = defaultdict(list)
            for detail, res, p_final, by_model in usable:
                runs = by_model.get(model, [])
                if len(runs) < max(k, 2):
                    continue
                subsets = list(combinations(runs, k))[:MAX_COMBINATIONS]
                ds = [diff(detail, res, p_final, list(subset)) for subset in subsets]
                ds = [d for d in ds if d is not None]
                if ds:
                    d = statistics.fmean(ds)
                    values["all"].append(d)
                    values[_type_group(detail.get("type"))].append(d)
            rows.append(_row(f"{short_model(model)}: {k} run{'s' if k != 1 else ''}", values))
    if rows:
        add("Runs of one model only, on the questions where it ran at least twice (average over the")
        add("possible choices of runs):")
        add("")
        add("| Runs used | All types | Binary | Multiple choice | Numeric/discrete/date |")
        add("|---|---|---|---|---|")
        lines.extend(rows)
        add("")
    return lines


def _continuous_calibration(resolved: list[tuple[dict[str, Any], dict[str, Any], str]]) -> list[str]:
    lines: list[str] = []
    add = lines.append
    add("## 4. Numeric, discrete and date questions: calibration")
    add("")
    intervals: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for _r, detail, res in resolved:
        qtype = detail.get("type")
        if qtype not in CONTINUOUS:
            continue
        scale = detail.get("scale") or {}
        kind = "discrete" if qtype == "discrete" else "numeric and date"
        found = outcome_interval(detail.get("final") or [], scale, res, qtype)
        if found is not None:
            intervals["submitted forecast"].append(found)
            intervals[f"submitted forecast, {kind} only"].append(found)
        for run in detail.get("runs", []):
            if not run.get("ok"):
                continue
            found = outcome_interval(run.get("cdf") or [], scale, res, qtype)
            if found is not None:
                intervals[f"single runs of {short_model(run.get('model', '?'))}"].append(found)
    if not intervals.get("submitted forecast"):
        add("No resolved numeric, discrete or date questions yet.")
        add("")
        return lines
    add("Where the outcome fell in the forecast distribution. With calibrated forecasts half of the")
    add("outcomes lie inside the central 50% interval, nine in ten inside the central 90% interval, and")
    add("half below the median. More inside means the distributions are too wide, fewer too narrow.")
    add("An outcome counts in proportion to the part of its bucket that lies in a band, so that a")
    add("discrete question with much probability on one value is not counted as a hit by default.")
    add("")
    add("| Forecast | Outcomes | Inside the 50% interval | Inside the 90% interval | Below the 5th percentile | Above the 95th percentile | Below the median |")
    add("|---|---|---|---|---|---|---|")
    first = [k for k in intervals if k.startswith("submitted forecast")]
    for label in sorted(first, key=len) + sorted(k for k in intervals if k not in first):
        found_all = intervals[label]
        n = len(found_all)

        def share(lo: float, hi: float) -> float:
            return sum(share_inside(x, lo, hi) for x in found_all) / n

        add(
            f"| {label} | {n} | {share(0.25, 0.75):.0%} | {share(0.05, 0.95):.0%} | {share(0.0, 0.05):.0%} | "
            f"{share(0.95, 1.0):.0%} | {share(0.0, 0.5):.0%} |"
        )
    add("")
    return lines


# -------------------------------------------------------------------------- report
def named_sources(detail: dict[str, Any]) -> list[str]:
    """The addresses that a question's resolution criteria and fine print name."""
    q = detail.get("question") or {}
    text = f"{q.get('resolution_criteria') or ''} {q.get('fine_print') or ''}"
    return [u.rstrip(".,;:") for u in URL_RE.findall(text) if "metaculus.com" not in u]


def _hours_old(fetch: dict[str, Any], rec: dict[str, Any]) -> float | None:
    """How old the copy of a page was when the research ran (0 for a page read on the spot)."""
    try:
        got = datetime.fromisoformat(str(fetch["retrieved_at"]).replace("Z", "+00:00"))
        ran = datetime.fromisoformat(str(rec.get("last_attempt") or rec.get("forecast_ts")).replace("Z", "+00:00"))
        if got.tzinfo is None:
            got = got.replace(tzinfo=timezone.utc)
        if ran.tzinfo is None:
            ran = ran.replace(tzinfo=timezone.utc)
        return max(0.0, (ran - got).total_seconds() / 3600)
    except (KeyError, ValueError, TypeError):
        return None


def _research_pages(records: list[dict[str, Any]]) -> list[str]:
    """Did the research read the pages it needed? Questions of all states that have published
    details, split by how pages were fetched: from the provider's cache (all research up to
    2026-12-27) or fresh."""
    lines: list[str] = []
    add = lines.append
    add("## 8. Research: the pages it opened")
    add("")
    with_report = [
        (r, r["_detail"]) for r in records
        if r.get("tournament") != "test" and isinstance(r.get("_detail"), dict)
        and ((r["_detail"].get("research") or {}).get("report"))
    ]
    if not with_report:
        add("No published research reports yet.")
        add("")
        return lines
    groups = {
        "pages from the provider's cache": [(r, d) for r, d in with_report if not (d.get("research") or {}).get("fresh_pages")],
        "pages read fresh": [(r, d) for r, d in with_report if (d.get("research") or {}).get("fresh_pages")],
    }
    groups = {name: rows for name, rows in groups.items() if rows}
    add("What the reports themselves say (share of reports with such a sentence; a rough count by words):")
    add("")
    add("| A report says that ... | " + " | ".join(f"{name} (n={len(rows)})" for name, rows in groups.items()) + " |")
    add("|---|" + "---|" * len(groups))
    for label in REPORT_SAYS:
        cells = []
        for rows in groups.values():
            hits = sum(1 for _r, d in rows if report_says(d["research"]["report"], label))
            cells.append(f"{hits} ({hits / len(rows):.0%})")
        add(f"| {label} | " + " | ".join(cells) + " |")
    add("")

    add("The page that decides the question (an address named in the resolution criteria or the fine print):")
    add("")
    add("| Page fetch | Questions | Criteria name an address | Research asked for exactly that address | ... and got it |")
    add("|---|---|---|---|---|")
    for name, rows in groups.items():
        named = [(r, d, set(named_sources(d))) for r, d in rows]
        named = [(r, d, urls) for r, d, urls in named if urls]
        asked = sum(1 for _r, d, urls in named if urls & set((d.get("research") or {}).get("fetched") or []))
        recorded = [(d, urls) for _r, d, urls in named if (d.get("research") or {}).get("fetches")]
        got = sum(
            1 for d, urls in recorded
            if any(isinstance(f, dict) and f.get("ok") and f.get("url") in urls for f in d["research"]["fetches"])
        )
        got_text = f"{got} of {len(recorded)} with recorded fetches" if recorded else "not recorded"
        share = f" ({asked / len(named):.0%})" if named else ""
        add(f"| {name} | {len(rows)} | {len(named)} | {asked}{share} | {got_text} |")
    add("")

    fetches = [(f, r) for r, d in with_report for f in ((d.get("research") or {}).get("fetches") or []) if isinstance(f, dict)]
    if not fetches:
        add("What each page fetch returned is recorded from 2026-12-27 on; none of these questions has such records yet.")
        add("")
        return lines
    add(f"What the page fetches returned ({len(fetches)} fetches on "
        f"{sum(1 for _r, d in with_report if (d.get('research') or {}).get('fetches'))} questions):")
    add("")
    add("| Outcome | Fetches | Share |")
    add("|---|---|---|")
    outcomes: dict[str, int] = defaultdict(int)
    for f, _r in fetches:
        outcomes["page returned" if f.get("ok") else f"error: {f.get('error') or 'unknown'}"] += 1
    for label, n in sorted(outcomes.items(), key=lambda kv: (-kv[1], kv[0])):
        add(f"| {label} | {n} | {n / len(fetches):.0%} |")
    add("")
    sizes = sorted(int(f["chars"]) for f, _r in fetches if f.get("ok") and isinstance(f.get("chars"), int)
                   and str(f.get("media_type") or "text").startswith("text"))
    if sizes:
        # characters per token: about 1.4 for a page of figures, about 4 for prose
        may_be_cut = sum(1 for c in sizes if c >= 1.3 * MAX_FETCH_TOKENS)
        surely_cut = sum(1 for c in sizes if c >= 3.8 * MAX_FETCH_TOKENS)
        add(f"- Text per page returned, in characters: median {statistics.median(sizes):,.0f}, largest {sizes[-1]:,} "
            f"(n={len(sizes)}). The limit for a page counts tokens ({MAX_FETCH_TOKENS:,}), not characters: a page of "
            f"figures reaches it at about {1.4 * MAX_FETCH_TOKENS:,.0f} characters, a page of prose at about "
            f"{4 * MAX_FETCH_TOKENS:,.0f}. Cut at the limit: at least {surely_cut} pages "
            f"({surely_cut / len(sizes):.0%}, as long as prose at the limit), at most {may_be_cut} "
            f"({may_be_cut / len(sizes):.0%}, as long as figures at the limit).")
    ages = [a for a in (_hours_old(f, r) for f, r in fetches if f.get("ok")) if a is not None]
    if ages:
        add(f"- Age of the copy when the research ran: {sum(1 for a in ages if a > 1) / len(ages):.0%} older than an hour, "
            f"{sum(1 for a in ages if a > 24) / len(ages):.0%} older than a day (n={len(ages)}).")
    add("")
    return lines


def build_report(records: list[dict[str, Any]], tournament: str | None = None, worst: int = 10) -> str:
    if tournament:
        records = [r for r in records if r.get("tournament") == tournament]
    lines: list[str] = []
    add = lines.append

    # ---- 1. overview
    add("# Analysis of resolved questions")
    add("")
    add("## 1. Overview")
    add("")
    add("| Tournament | Forecast | Missed | Resolved with score | Score sum | Avg | Cost | Cost per question |")
    add("|---|---|---|---|---|---|---|---|")
    by_t: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        by_t[str(r.get("tournament", "?"))].append(r)
    for key in sorted(by_t):
        rs = by_t[key]
        forecast = [r for r in rs if r.get("status") == "forecasted"]
        missed = sum(1 for r in rs if r.get("status") == "missed")
        scored = [s for s in (score_of(r) for r in forecast if r.get("resolved")) if s is not None]
        cost = sum(float(r.get("cost_usd") or 0.0) for r in rs)
        avg = f"{statistics.fmean(scored):.2f}" if scored else "-"
        per_q = f"${cost / len(forecast):.2f}" if forecast else "-"
        add(f"| {key} | {len(forecast)} | {missed} | {len(scored)} | {sum(scored):.1f} | {avg} | ${cost:.2f} | {per_q} |")
    add("")

    add("Actual tournament score by question type. A type that stays negative over many questions costs")
    add("prize money: an unanswered question counts zero, a bad answer counts below zero.")
    add("")
    add("| Tournament | Type | Scored | Avg score | Score sum |")
    add("|---|---|---|---|---|")
    by_type: dict[tuple[str, str], list[float]] = defaultdict(list)
    for r in records:
        s_val = score_of(r) if r.get("resolved") else None
        if s_val is not None:
            by_type[(str(r.get("tournament", "?")), str(r.get("type", "?")))].append(s_val)
    for (t_key, q_type) in sorted(by_type):
        vals = by_type[(t_key, q_type)]
        add(f"| {t_key} | {q_type} | {len(vals)} | {summary(vals)} | {sum(vals):.1f} |")
    add("")

    resolved = []
    for r in records:
        detail = r.get("_detail")
        res = _clean(r.get("resolution"))
        if r.get("status") != "forecasted" or not r.get("resolved") or not detail or detail.get("failed"):
            continue
        if res.lower() in UNRESOLVED:
            continue
        resolved.append((r, detail, res))
    add(f"Questions usable for the comparisons below (resolved, details published): {len(resolved)}")
    if len(resolved) < 30:
        add("")
        add("**Fewer than 30 questions: treat everything below as anecdote, not as evidence.**")
    add("")

    # ---- 2. paired comparison: single models vs the submitted forecast
    add("## 2. Each model alone versus the submitted forecast")
    add("")
    add("Average score of this model's single runs minus the score of the submitted (combined) forecast, in")
    add("tournament points per question, on the questions where the model ran. A single run is noisier than")
    add("a combination, so negative numbers are normal here; what matters is how the models compare.")
    add("")
    per_model: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    per_question: list[dict[str, float]] = []
    run_cost: dict[str, list[float]] = defaultdict(list)
    for r, detail, res in resolved:
        qtype = detail.get("type")
        p_final = outcome_probability(qtype, detail.get("final"), res, detail)
        if p_final is None:
            continue
        grouped: dict[str, list[float]] = defaultdict(list)
        for run in detail.get("runs", []):
            if not run.get("ok"):
                continue
            p_run = outcome_probability(qtype, run_value(qtype, run), res, detail)
            if p_run is not None:
                grouped[run.get("model", "?")].append(p_run)
            run_cost[run.get("model", "?")].append(float(run.get("usd") or 0.0))
        row: dict[str, float] = {}
        for model, ps in grouped.items():
            # average in log space = the average score of this model's runs
            mean_log = statistics.fmean(math.log(max(p, EPS)) for p in ps)
            diff = point_scale(qtype) * (mean_log - math.log(max(p_final, EPS)))
            per_model[model][qtype].append(diff)
            per_model[model]["all"].append(diff)
            row[model] = diff
        per_question.append(row)
    if per_model:
        add("| Model | All types | Binary | Multiple choice | Numeric/discrete/date | Avg cost per run |")
        add("|---|---|---|---|---|---|")
        for model in sorted(per_model):
            d = per_model[model]
            cont = d.get("numeric", []) + d.get("discrete", []) + d.get("date", [])
            cost = statistics.fmean(run_cost[model]) if run_cost[model] else 0.0
            add(
                f"| {model} | {summary(d.get('all', []))} | {summary(d.get('binary', []))} | "
                f"{summary(d.get('multiple_choice', []))} | {summary(cont)} | ${cost:.3f} |"
            )
        models = sorted(per_model)
        pairs = [(a, b) for i, a in enumerate(models) for b in models[i + 1:]]
        if pairs:
            add("")
            add("Model against model, only on questions both forecast (first minus second):")
            add("")
            add("| Pair | Difference |")
            add("|---|---|")
            for a, b in pairs:
                diffs = [row[a] - row[b] for row in per_question if a in row and b in row]
                add(f"| {a} minus {b} | {summary(diffs)} |")
    else:
        add("No data yet.")
    add("")
    lines.extend(_lineup_tables(resolved))

    # ---- 3. binary: aggregation and bounds
    binaries = [(r, d, res) for r, d, res in resolved if d.get("type") == "binary" and res.lower() in ("yes", "no")]
    add("## 3. Binary questions: aggregation, bounds, calibration")
    add("")
    if binaries:
        def delta(transform: Callable[[dict[str, Any]], float | None]) -> list[float]:
            out = []
            for _r, d, res in binaries:
                alt = transform(d)
                base = outcome_probability("binary", d.get("final"), res, d)
                if alt is None:
                    continue
                pts = points(outcome_probability("binary", alt, res, d), base)
                if pts is not None:
                    out.append(pts)
            return out

        def run_values(d: dict[str, Any]) -> list[float]:
            return [float(x["value"]) for x in d.get("runs", []) if x.get("ok") and isinstance(x.get("value"), (int, float))]

        def raw(d: dict[str, Any]) -> float | None:
            value = d.get("final_raw")
            return float(value) if isinstance(value, (int, float)) else None

        add("Points per question versus what was submitted:")
        add("")
        add("| Variant | Difference |")
        add("|---|---|")
        add(f"| mean of the runs instead of the median (same bounds as submitted) | "
            f"{summary(delta(lambda d: _clamp(statistics.fmean(run_values(d)), 0.01, 0.99) if run_values(d) else None))} |")
        for lo, hi in ALT_CLAMPS:
            add(f"| bounds {lo:.1%} to {hi:.1%} on the raw aggregate | "
                f"{summary(delta(lambda d, lo=lo, hi=hi: _clamp(raw(d), lo, hi) if raw(d) is not None else None))} |")
        for k in LOGIT_FACTORS:
            label = "more extreme" if k > 1 else "closer to 50%"
            add(f"| every forecast moved {label} (log-odds x {k}) | "
                f"{summary(delta(lambda d, k=k: _logit_scale(float(d['final']), k)))} |")
        add("")
        yes_share = sum(1 for _r, _d, res in binaries if res.lower() == "yes") / len(binaries)
        add(f"Share of binary questions that resolved Yes: {yes_share:.0%} (n={len(binaries)})")
        add("")
        add("| Forecast range | Questions | Average forecast | Resolved Yes |")
        add("|---|---|---|---|")
        for lo, hi in zip(CALIBRATION_EDGES, CALIBRATION_EDGES[1:]):
            bucket = [(float(d["final"]), res.lower() == "yes") for _r, d, res in binaries if lo <= float(d["final"]) < hi]
            if not bucket:
                continue
            avg_p = statistics.fmean(p for p, _ in bucket)
            share = sum(1 for _, y in bucket if y) / len(bucket)
            add(f"| {lo:.0%} to {min(hi, 1.0):.0%} | {len(bucket)} | {avg_p:.1%} | {share:.0%} |")
    else:
        add("No resolved binary questions yet.")
    add("")

    # ---- 4. continuous questions: calibration
    lines.extend(_continuous_calibration(resolved))

    # ---- 5. tiers
    add("## 5. Configurations (tiers)")
    add("")
    add("Actual tournament score by tier. Not paired: different tiers saw different questions.")
    add("Questions of the testing area are left out: they are forecast again in every test run,")
    add("so their recorded cost is the sum of several runs.")
    add("")
    add("| Tier | Questions forecast | Avg cost | Scored | Avg score |")
    add("|---|---|---|---|---|")
    by_tier: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        if r.get("status") == "forecasted" and r.get("tier") and (r.get("tournament") != "test" or tournament == "test"):
            by_tier[r["tier"]].append(r)
    for tier in sorted(by_tier):
        rs = by_tier[tier]
        costs = [float(r.get("cost_usd") or 0.0) for r in rs]
        scored = [s for s in (score_of(r) for r in rs if r.get("resolved")) if s is not None]
        avg_score = f"{statistics.fmean(scored):.2f}" if scored else "-"
        add(f"| {tier} | {len(rs)} | ${statistics.fmean(costs):.3f} | {len(scored)} | {avg_score} |")
    add("")

    # ---- 6. reliability
    forecasted = [r for r in records if r.get("status") == "forecasted"]
    fallbacks = sum(int(r.get("parse_fallbacks") or 0) for r in forecasted)
    failed_runs = sum(int(r.get("n_runs_failed") or 0) for r in forecasted)
    ok_runs = sum(int(r.get("n_runs_ok") or 0) for r in forecasted)
    add("## 6. Reliability")
    add("")
    add(f"- Runs: {ok_runs} succeeded, {failed_runs} failed, {fallbacks} needed the fallback parser.")
    add(f"- Questions missed: {sum(1 for r in records if r.get('status') == 'missed')}; "
        f"still failing: {sum(1 for r in records if r.get('status') == 'failed')}.")
    add("")

    # ---- 7. worst questions
    add(f"## 7. The {worst} worst scores (read these one by one)")
    add("")
    scored_records = [(score_of(r), r) for r in records if r.get("resolved") and score_of(r) is not None]
    scored_records.sort(key=lambda pair: pair[0])
    if scored_records:
        add("| Score | Type | Tier | Question | Forecast | Resolution |")
        add("|---|---|---|---|---|---|")
        for score, r in scored_records[:worst]:
            title = (r.get("title") or "").replace("|", "/")[:90]
            add(f"| {score:.1f} | {r.get('type')} | {r.get('tier')} | [{title or r.get('question_id')}]({r.get('url')}) | "
                f"{(r.get('summary') or '-')[:80]} | {_clean(r.get('resolution'))[:40]} |")
    else:
        add("No scored questions yet.")
    add("")

    # ---- 8. research: pages
    lines.extend(_research_pages(records))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bot.analyze")
    parser.add_argument("state_dir", help="path to a checkout of the state branch")
    parser.add_argument("--tournament", default=None, help="only this tournament key")
    parser.add_argument("--worst", type=int, default=10)
    args = parser.parse_args(argv)
    root = Path(args.state_dir)
    if not (root / "questions").is_dir():
        print(f"no questions directory in {root}", file=sys.stderr)
        return 2
    print(build_report(load_state(root), args.tournament, args.worst))
    return 0


if __name__ == "__main__":
    sys.exit(main())
