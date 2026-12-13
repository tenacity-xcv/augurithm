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
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

UNRESOLVED = {"", "annulled", "ambiguous", "none", "null"}
ALT_CLAMPS = [(0.001, 0.999), (0.005, 0.995), (0.01, 0.99), (0.02, 0.98), (0.03, 0.97), (0.05, 0.95)]
LOGIT_FACTORS = [0.7, 0.8, 0.9, 1.1, 1.25, 1.5]
CALIBRATION_EDGES = [0.0, 0.05, 0.15, 0.30, 0.50, 0.70, 0.85, 0.95, 1.0000001]
EPS = 1e-9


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


def continuous_mass(cdf: list[float], scale: dict[str, Any], resolution: str, qtype: str) -> float | None:
    """Probability mass a CDF puts on the bucket that contains the resolution."""
    if not cdf or not scale:
        return None
    lo, hi = float(scale["lower_bound"]), float(scale["upper_bound"])
    zero = scale.get("zero_point")
    inbound = len(cdf) - 1
    low = resolution.lower()
    if low == "below_lower_bound":
        return max(cdf[0], 0.0)
    if low == "above_upper_bound":
        return max(1.0 - cdf[-1], 0.0)
    x = _to_number(resolution, qtype)
    if x is None:
        return None
    if x < lo:
        return max(cdf[0], 0.0)
    if x > hi:
        return max(1.0 - cdf[-1], 0.0)
    if zero is None:
        loc = (x - lo) / (hi - lo)
    else:
        zero = float(zero)
        try:
            loc = math.log((x - zero) / (lo - zero)) / math.log((hi - zero) / (lo - zero))
        except (ValueError, ZeroDivisionError):
            return None
    index = min(inbound - 1, max(0, int(math.floor(loc * inbound))))
    return max(cdf[index + 1] - cdf[index], 0.0)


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


def points(p_a: float | None, p_b: float | None) -> float | None:
    """Score difference (a minus b) in tournament points."""
    if p_a is None or p_b is None:
        return None
    return 100.0 * (math.log(max(p_a, EPS)) - math.log(max(p_b, EPS)))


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


# -------------------------------------------------------------------------- report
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
    add("points per question, on the questions where the model ran. A single run is noisier than a")
    add("combination, so negative numbers are normal here; what matters is how the models compare.")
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
            value = run.get("cdf") if qtype in ("numeric", "discrete", "date") else run.get("value")
            p_run = outcome_probability(qtype, value, res, detail)
            if p_run is not None:
                grouped[run.get("model", "?")].append(p_run)
            run_cost[run.get("model", "?")].append(float(run.get("usd") or 0.0))
        row: dict[str, float] = {}
        for model, ps in grouped.items():
            # average in log space = the average score of this model's runs
            mean_log = statistics.fmean(math.log(max(p, EPS)) for p in ps)
            diff = 100.0 * (mean_log - math.log(max(p_final, EPS)))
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

    # ---- 4. tiers
    add("## 4. Configurations (tiers)")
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

    # ---- 5. reliability
    forecasted = [r for r in records if r.get("status") == "forecasted"]
    fallbacks = sum(int(r.get("parse_fallbacks") or 0) for r in forecasted)
    failed_runs = sum(int(r.get("n_runs_failed") or 0) for r in forecasted)
    ok_runs = sum(int(r.get("n_runs_ok") or 0) for r in forecasted)
    add("## 5. Reliability")
    add("")
    add(f"- Runs: {ok_runs} succeeded, {failed_runs} failed, {fallbacks} needed the fallback parser.")
    add(f"- Questions missed: {sum(1 for r in records if r.get('status') == 'missed')}; "
        f"still failing: {sum(1 for r in records if r.get('status') == 'failed')}.")
    add("")

    # ---- 6. worst questions
    add(f"## 6. The {worst} worst scores (read these one by one)")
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
