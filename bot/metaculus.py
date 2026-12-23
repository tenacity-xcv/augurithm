"""Access to the Metaculus API: list open questions, read details, submit forecasts
and private comments. Reading uses plain HTTP; question parsing and submission reuse
forecasting-tools (the client Metaculus maintains for its own bots)."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

from .questions import Q, from_forecasting_tools

logger = logging.getLogger(__name__)

BASE_URL = "https://www.metaculus.com/api"
FORECAST_TYPES = ["binary", "multiple_choice", "numeric", "discrete", "date", "conditional", "group_of_questions"]
PAGE_SIZE = 100
MIN_SECONDS_BETWEEN_REQUESTS = 1.5


class MetaculusError(Exception):
    pass


class MetaculusAuthError(MetaculusError):
    pass


class MetaculusNotFound(MetaculusError):
    pass


class Metaculus:
    def __init__(self, token: str, base_url: str = BASE_URL):
        from forecasting_tools import MetaculusClient

        self.token = token
        self.base_url = base_url.rstrip("/")
        self._client = MetaculusClient(token=token, sleep_seconds_between_requests=1.5, sleep_jitter_seconds=0.5)
        self._lock = threading.Lock()
        self._last_request = 0.0
        self._session = requests.Session()
        self._session.headers.update({"Authorization": f"Token {token}", "Accept-Language": "en"})

    # ----------------------------------------------------------------------- reading
    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        last = "unknown"
        for attempt in range(4):
            with self._lock:
                wait = MIN_SECONDS_BETWEEN_REQUESTS - (time.monotonic() - self._last_request)
                if wait > 0:
                    time.sleep(wait)
                try:
                    response = self._session.get(url, params=params, timeout=45)
                except requests.RequestException as exc:
                    last = type(exc).__name__
                    response = None
                finally:
                    self._last_request = time.monotonic()
            if response is not None:
                if response.status_code in (401, 403):
                    raise MetaculusAuthError(f"Metaculus rejected the token ({response.status_code}) on {path}")
                if response.status_code == 404:
                    raise MetaculusNotFound(f"not found: {path}")
                if response.ok:
                    return response.json()
                last = f"HTTP {response.status_code}"
            time.sleep(min(30.0, 3.0 * (2**attempt)))
        raise MetaculusError(f"GET {path} failed: {last}")

    def me(self) -> dict[str, Any]:
        return self._get("users/me/")

    def list_posts(
        self, tournament: str | int | None, statuses: list[str], extra: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Posts of one tournament, or of all tournaments if `tournament` is None (only
        sensible together with a filter such as `forecaster_id` in `extra`)."""
        posts: list[dict[str, Any]] = []
        offset = 0
        while True:
            params: dict[str, Any] = {
                "statuses": statuses,
                "forecast_type": FORECAST_TYPES,
                "limit": PAGE_SIZE,
                "offset": offset,
                "order_by": "-published_at",
                "include_descriptions": "true",
            }
            if tournament is not None:
                params["tournaments"] = [tournament]
            if extra:
                params.update(extra)
            data = self._get("posts/", params)
            results = data.get("results", []) if isinstance(data, dict) else []
            posts.extend(results)
            if len(results) < PAGE_SIZE or not data.get("next"):
                break
            offset += PAGE_SIZE
            if offset > 2000:
                break
        return posts

    def get_post(self, post_id: int) -> dict[str, Any]:
        return self._get(f"posts/{int(post_id)}/")

    def notebooks(self, series: str, limit: int) -> list[dict[str, Any]]:
        """The newest notebooks of a series, newest first, each with its text; no questions."""
        params = {"tournaments": [series], "forecast_type": ["notebook"], "order_by": "-published_at", "limit": limit}
        return [post for post in self._get("posts/", params).get("results", []) if post.get("notebook")]

    def project(self, slug: str) -> dict[str, Any]:
        """The page of a tournament: its name, dates and description, none of its questions."""
        return self._get(f"projects/tournaments/{slug}/")

    def questions_from_post(self, post: dict[str, Any], tournament: str) -> tuple[list[Q], str | None]:
        """Parse a post into questions. Returns (questions, error). An error means the
        post could not be understood; the caller raises an alarm instead of ignoring it."""
        if "notebook" in post:
            return [], None
        try:
            parsed = self._client._post_json_to_questions_while_handling_groups(post, "unpack_subquestions")
        except Exception as exc:  # noqa: BLE001 - an unknown question format must not stop the run
            return [], f"{type(exc).__name__}: {str(exc)[:200]}"
        questions = []
        for ftq in parsed:
            try:
                questions.append(from_forecasting_tools(ftq, tournament))
            except Exception as exc:  # noqa: BLE001
                return [], f"{type(exc).__name__}: {str(exc)[:200]}"
        return questions, None

    # -------------------------------------------------------------------- submitting
    def submit(self, q: Q, value: Any) -> None:
        with self._lock:
            if q.qtype == "binary":
                self._client.post_binary_question_prediction(q.question_id, float(value))
            elif q.qtype == "multiple_choice":
                self._client.post_multiple_choice_question_prediction(q.question_id, dict(value))
            elif q.is_continuous:
                self._client.post_numeric_question_prediction(q.question_id, list(value))
            else:
                raise MetaculusError(f"cannot submit question type {q.qtype}")
            self._last_request = time.monotonic()

    def comment(self, post_id: int, text: str) -> None:
        with self._lock:
            self._client.post_question_comment(int(post_id), text, is_private=True, included_forecast=True)
            self._last_request = time.monotonic()
