"""A small, uniform view of a Metaculus question, independent of the API client."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from typing import Any

SUPPORTED_TYPES = ("binary", "multiple_choice", "numeric", "discrete", "date")


@dataclass
class Q:
    question_id: int
    post_id: int
    url: str
    title: str
    qtype: str
    tournament: str
    background: str = ""
    resolution_criteria: str = ""
    fine_print: str = ""
    open_time: datetime | None = None
    close_time: datetime | None = None
    scheduled_resolve_time: datetime | None = None
    weight: float = 1.0
    already_forecasted: bool = False
    status: str = "open"
    options: list[str] | None = None
    group_label: str | None = None
    unit: str | None = None
    # numeric / discrete / date
    lower_bound: float | None = None
    upper_bound: float | None = None
    open_lower_bound: bool | None = None
    open_upper_bound: bool | None = None
    zero_point: float | None = None
    cdf_size: int | None = None
    nominal_lower_bound: float | None = None
    nominal_upper_bound: float | None = None
    ft: Any = field(default=None, repr=False)  # the forecasting-tools question object

    @property
    def is_supported(self) -> bool:
        return self.qtype in SUPPORTED_TYPES

    @property
    def is_continuous(self) -> bool:
        return self.qtype in ("numeric", "discrete", "date")

    def minutes_to_close(self, now: datetime) -> float | None:
        if self.close_time is None:
            return None
        return (self.close_time - now).total_seconds() / 60.0


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def from_forecasting_tools(ftq: Any, tournament: str) -> Q:
    """Convert a forecasting-tools question object into our view."""
    qtype = ftq.get_question_type()
    q = Q(
        question_id=int(ftq.id_of_question),
        post_id=int(ftq.id_of_post),
        url=ftq.page_url or f"https://www.metaculus.com/questions/{ftq.id_of_post}",
        title=ftq.question_text or "",
        qtype=qtype,
        tournament=tournament,
        background=ftq.background_info or "",
        resolution_criteria=ftq.resolution_criteria or "",
        fine_print=ftq.fine_print or "",
        open_time=_aware(ftq.open_time),
        close_time=_aware(ftq.close_time),
        scheduled_resolve_time=_aware(ftq.scheduled_resolution_time),
        weight=float(ftq.question_weight) if ftq.question_weight is not None else 1.0,
        already_forecasted=bool(ftq.already_forecasted),
        status=ftq.state.value if ftq.state is not None else "open",
        group_label=ftq.group_question_option,
        unit=ftq.unit_of_measure,
        ft=ftq,
    )
    if qtype == "multiple_choice":
        q.options = list(ftq.options)
    if qtype in ("numeric", "discrete"):
        q.lower_bound = float(ftq.lower_bound)
        q.upper_bound = float(ftq.upper_bound)
        q.open_lower_bound = bool(ftq.open_lower_bound)
        q.open_upper_bound = bool(ftq.open_upper_bound)
        q.zero_point = ftq.zero_point
        q.cdf_size = int(ftq.cdf_size)
        q.nominal_lower_bound = ftq.nominal_lower_bound
        q.nominal_upper_bound = ftq.nominal_upper_bound
    if qtype == "date":
        q.lower_bound = ftq.lower_bound.timestamp()
        q.upper_bound = ftq.upper_bound.timestamp()
        q.open_lower_bound = bool(ftq.open_lower_bound)
        q.open_upper_bound = bool(ftq.open_upper_bound)
        q.zero_point = ftq.zero_point
        q.cdf_size = int(ftq.cdf_size)
    return q


_TIMES = ("open_time", "close_time", "scheduled_resolve_time")
_NOT_STORED = ("ft", "already_forecasted", "status")


def as_stored(q: Q) -> dict[str, Any]:
    """What the question says and how it is scaled, as plain data: kept with the details of
    a forecast, so that the question can be shown again exactly as the models saw it."""
    out: dict[str, Any] = {}
    for f in fields(Q):
        if f.name in _NOT_STORED:
            continue
        value = getattr(q, f.name)
        out[f.name] = value.astimezone(timezone.utc).isoformat(timespec="seconds") if isinstance(value, datetime) else value
    return out


def from_stored(data: dict[str, Any]) -> Q:
    known = {f.name for f in fields(Q)} - set(_NOT_STORED)
    values = {k: v for k, v in data.items() if k in known}
    for name in _TIMES:
        if isinstance(values.get(name), str):
            values[name] = _aware(datetime.fromisoformat(values[name].replace("Z", "+00:00")))
    return Q(**values)
