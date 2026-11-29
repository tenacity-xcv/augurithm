"""Turn a forecaster's written answer into numbers. Pure functions, no network.

Every parser returns None when the answer is not clearly present; the caller then
falls back to an LLM extraction and, failing that, discards the run. A run is never
replaced by a default value.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

_NUM = r"[-+]?\d[\d,_]*(?:\.\d+)?(?:[eE][-+]?\d+)?"
_MAGNITUDE = re.compile(r"^\s*(k|m|mm|mn|bn|b|t|thousand|million|billion|trillion)\b", re.IGNORECASE)

_PROB_RE = re.compile(r"probability\s*[:=]\s*\**\s*(\d{1,3}(?:[.,]\d+)?)\s*%", re.IGNORECASE)
_PCT_LINE_RE = re.compile(
    r"^[\s>*\-•_`]*percentile\s+(\d{1,2}(?:\.\d+)?)\s*\**\s*[:=]\s*\**\s*(.+?)\s*$",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2})?)\s*(?:Z|UTC)?)?")


def parse_binary(text: str) -> float | None:
    """Probability of Yes in (0, 1), from the last 'Probability: ZZ%' in the text."""
    matches = _PROB_RE.findall(text or "")
    if not matches:
        return None
    value = float(matches[-1].replace(",", "."))
    if not 0.0 <= value <= 100.0:
        return None
    return min(0.999, max(0.001, value / 100.0))


_GROUPED = re.compile(r"^[-+]?\d{1,3}(?:,\d{3})+(?:\.\d+)?$")
_AMBIGUOUS_REST = re.compile(r"^\s*(?:\d|[.,]\s*\d|[-–−]\s*\d|to\b|[×x*^]|/\s*\d)", re.IGNORECASE)
MAX_REPAIRABLE_INVERSION = 0.02  # share of the whole spread


def _parse_plain_number(raw: str) -> float | None:
    """A single plain number at the start of `raw`, or None if anything about it is ambiguous.

    Ambiguous means: a magnitude word ("3.2 million"), a comma that is not a thousands
    separator ("12,5"), a second number or a range right behind it ("1 234", "5-10",
    "1.234.567"), or scientific notation written out ("1.2 x 10^6"). In all those cases
    a wrong reading would be off by orders of magnitude, so the caller falls back to the
    LLM parser, which sees the context.
    """
    raw = raw.strip().strip("*`_ ").lstrip("$€£≈~ ")
    if raw[:1] in ("−", "–"):
        raw = "-" + raw[1:].lstrip()
    m = re.match(_NUM, raw)
    if not m:
        return None
    token = m.group(0).replace("_", "")
    rest = raw[m.end():]
    if _MAGNITUDE.match(rest) or _AMBIGUOUS_REST.match(rest):
        return None
    if "," in token:
        if not _GROUPED.match(token):
            return None
        token = token.replace(",", "")
    try:
        return float(token)
    except ValueError:
        return None


def monotone(values: list[float]) -> tuple[list[float], bool] | None:
    """Percentile values must not decrease. A tiny inversion (rounding) is sorted away and
    flagged; a large one means the answer contradicts itself, and the run is discarded."""
    if values == sorted(values):
        return values, False
    spread = max(values) - min(values)
    worst = max((a - b) for a, b in zip(values, values[1:]))
    if spread <= 0 or worst > MAX_REPAIRABLE_INVERSION * spread:
        return None
    return sorted(values), True


def _last_block(pairs: list[tuple[float, str]]) -> list[tuple[float, str]]:
    """Split percentile lines into ascending runs and return the last one."""
    blocks: list[list[tuple[float, str]]] = []
    for pct, raw in pairs:
        if not blocks or pct <= blocks[-1][-1][0]:
            blocks.append([])
        blocks[-1].append((pct, raw))
    return blocks[-1] if blocks else []


def _percentile_lines(text: str) -> list[tuple[float, str]]:
    pairs = []
    for line in (text or "").splitlines():
        m = _PCT_LINE_RE.match(line)
        if m:
            pct = float(m.group(1))
            if 0 < pct < 100:
                pairs.append((pct, m.group(2)))
    return _last_block(pairs)


def parse_percentiles(text: str, min_points: int = 5) -> tuple[dict[float, float], bool] | None:
    """Returns ({percentile: value}, repaired). `repaired` is True if a tiny inversion was sorted away."""
    block = _percentile_lines(text)
    if len(block) < min_points:
        return None
    values = []
    for _, raw in block:
        v = _parse_plain_number(raw)
        if v is None:
            return None
        values.append(v)
    pcts = [p for p, _ in block]
    ordered = monotone(values)
    if ordered is None:
        return None
    values, repaired = ordered
    return dict(zip(pcts, values)), repaired


def _parse_date(raw: str) -> float | None:
    m = _ISO_DATE_RE.search(raw)
    if not m:
        return None
    stamp = m.group(1) + ("T" + m.group(2) if m.group(2) else "T00:00:00")
    if len(stamp) == 16:
        stamp += ":00"
    try:
        return datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def parse_date_percentiles(text: str, min_points: int = 5) -> tuple[dict[float, float], bool] | None:
    """Like parse_percentiles, with values as UTC timestamps."""
    block = _percentile_lines(text)
    if len(block) < min_points:
        return None
    values = []
    for _, raw in block:
        v = _parse_date(raw)
        if v is None:
            return None
        values.append(v)
    pcts = [p for p, _ in block]
    ordered = monotone(values)
    if ordered is None:
        return None
    values, repaired = ordered
    return dict(zip(pcts, values)), repaired


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip().strip("\"'“”‘’`*").strip()).casefold()


def parse_multiple_choice(text: str, options: list[str]) -> dict[str, float] | None:
    """Probabilities per option (fractions summing to ~1) from the final answer lines.

    Looks for the last line that mentions each option followed by a number. Returns
    None unless every option was found and the numbers add up to roughly 100.
    """
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    found: dict[str, float] = {}
    # longest option first, so "Other" does not swallow "Other party"
    for option in sorted(options, key=len, reverse=True):
        key = _norm(option)
        pattern = re.compile(
            r"^[\s>*\-•_`]*(?:option\s+)?[\"'“”‘’`*]*" + re.escape(option.strip()) + r"[\"'“”‘’`*]*\s*[:=]\s*\**\s*(\d{1,3}(?:[.,]\d+)?)\s*%?",
            re.IGNORECASE,
        )
        for line in reversed(lines):
            m = pattern.match(line)
            if m:
                found[key] = float(m.group(1).replace(",", "."))
                break
    if len(found) != len({_norm(o) for o in options}):
        return None
    total = sum(found.values())
    if total <= 0:
        return None
    scale = 100.0
    if 0.98 <= total <= 1.02:
        scale = 1.0  # answered as fractions
    elif not 95.0 <= total <= 105.0:
        return None
    return {o: found[_norm(o)] / scale / (total / scale) for o in options}
