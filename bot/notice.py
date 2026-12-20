"""A notice on a public page, read without any account.

The tournament takes the applications for free LLM credits through its participation
form, and the form says in one sentence whether applications are closed. Applications
are served in order of arrival, so the bot reads the page a few times a day and reports
once when that sentence is gone. It reads only; it never fills in or submits anything.
"""

from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Callable

import requests

from .config import Config
from .state import State, iso, parse_iso

logger = logging.getLogger("bot.notice")

# Applications are served in order of arrival, so every run looks (a run starts about
# every 20 minutes). An unchanged result is written to the state only every few hours:
# a run that found nothing new should not leave a commit behind.
CHECK_EVERY = timedelta(minutes=10)
SAVE_EVERY = timedelta(hours=6)
KEY = "credit_notice"  # in meta.json
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def fetch_page(url: str, timeout: float = 20.0) -> str:
    response = requests.get(
        url, timeout=timeout, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    )
    response.raise_for_status()
    return response.text


def plain_text(page: str) -> str:
    """The page without tags and with single spaces, good enough to look for a sentence."""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page)
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(html.unescape(text).split())


def classify(page: str, page_marker: str, closed_notice: str) -> str:
    """"closed": the page is the form and carries the notice. "changed": it is the form and
    the notice is gone. "unknown": it is something else (an error page, a consent page)."""
    text = plain_text(page)
    if not page_marker or page_marker.lower() not in text.lower():
        return "unknown"
    return "closed" if closed_notice.lower() in text.lower() else "changed"


def excerpt(page: str, around: str, width: int = 500) -> str:
    """The text of the page around a phrase, for the log."""
    text = plain_text(page)
    at = text.lower().find(around.lower())
    if at < 0:
        return text[:width]
    return text[max(0, at - width // 4): at + width]


def check(
    state: State,
    cfg: Config,
    now: datetime,
    *,
    force: bool = False,
    fetch: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """Read the page if it is due. Returns the stored entry, or None if no page is
    configured. The entry carries "new": True in the one check in which the notice is
    found gone after it had been there (or on the first look)."""
    if not cfg.credit_form_url:
        return None
    meta = state.load_json("meta.json", {})
    previous = meta.get(KEY) if isinstance(meta.get(KEY), dict) else {}
    last = parse_iso(previous.get("checked"))
    if not force and last is not None and now - last < CHECK_EVERY:
        return dict(previous, new=False)

    found, words = "unknown", None
    try:
        page = (fetch or fetch_page)(cfg.credit_form_url)
        found = classify(page, cfg.credit_page_marker, cfg.credit_closed_notice)
        if found != "closed":
            words = excerpt(page, "apply for free LLM credits", width=600)
            logger.info("credit notice: page reads %s: %s", found, words)
    except Exception as exc:  # noqa: BLE001 - a courtesy check, never a reason to fail a run
        logger.warning("credit notice: the page could not be read: %s", type(exc).__name__)

    definite_before = previous.get("definite")
    entry = {
        "state": found,
        "checked": iso(now),
        "since": previous.get("since") if previous.get("state") == found and previous.get("since") else iso(now),
        # the last state that was read for certain, and when
        "definite": found if found != "unknown" else definite_before,
        "definite_at": iso(now) if found != "unknown" else previous.get("definite_at"),
        # what the form says where the notice used to be, once the notice is gone
        "excerpt": words if found == "changed" else None,
    }
    if force or found != previous.get("state") or last is None or now - last >= SAVE_EVERY:
        meta = state.load_json("meta.json", {})
        meta[KEY] = entry
        state.save_json("meta.json", meta)
    logger.info("credit notice: %s", found)
    return dict(entry, new=(found == "changed" and definite_before != "changed"))


def status_line(entry: dict[str, Any] | None) -> str | None:
    """One line for STATUS.md."""
    if not entry:
        return None
    state, checked = entry.get("state"), entry.get("checked")
    if state == "closed":
        return f"- Applications for free LLM credits (participation form): closed, read {checked}"
    if state == "changed":
        return (
            "- Applications for free LLM credits (participation form): the notice that they are closed "
            f"is gone since {entry.get('since')}, so they may be open; read {checked}"
        )
    known = entry.get("definite")
    return (
        f"- Applications for free LLM credits (participation form): the page could not be read at {checked}"
        + (f"; last read for certain: {known} at {entry.get('definite_at')}" if known else "")
    )
