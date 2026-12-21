"""A notice on a public page, read without any account.

The tournament takes the applications for free LLM credits through its participation
form, and the form says in one sentence whether applications are closed. Applications
are served in order of arrival, so the bot reads the page in every run and reports when
that sentence is gone. It reads only; it never fills in or submits anything.

The page also lists the questions of the form. The command `form` records them, so that
the report can say whether the questions are still the ones the answers were prepared
for.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit, urlunsplit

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
RECORD = "form.json"  # the questions of the form as the command `form` last recorded them
# How the page numbers the kinds of questions. 6 is a block of text, 8 starts a new page.
KINDS = {0: "short text", 1: "long text", 2: "one of", 3: "one of (list)", 4: "any of", 5: "scale", 7: "grid", 9: "date", 10: "time"}
NEW_PAGE = 8
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def open_page(url: str, timeout: float = 20.0) -> tuple[str, str]:
    """The address the page was finally served from, and its text."""
    response = requests.get(
        url, timeout=timeout, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    )
    response.raise_for_status()
    return response.url, response.text


def fetch_page(url: str, timeout: float = 20.0) -> str:
    return open_page(url, timeout)[1]


def _form_data(page: str) -> list[Any]:
    found = re.search(r"FB_PUBLIC_LOAD_DATA_\s*=\s*(\[.*?\])\s*;\s*</script>", page, re.S)
    if not found:
        raise ValueError("the page carries no form data")
    try:
        data = json.loads(found.group(1))
        if not isinstance(data[1][1], list):
            raise TypeError
    except (ValueError, IndexError, TypeError) as exc:
        raise ValueError("the form data has an unknown layout") from exc
    return data


def form_fields(page: str) -> list[dict[str, Any]]:
    """The questions of a Google form as its public page lists them, in order: the page
    of the form, the title, the kind, the id of the field (a pre-filled link names it
    "entry.<id>"), whether an answer is required, the options and whether a free "other"
    answer is offered. Raises ValueError when the page carries no such list."""
    fields: list[dict[str, Any]] = []
    page_no = 1
    for item in _form_data(page)[1][1]:
        if not isinstance(item, list) or len(item) < 4:
            continue
        if item[3] == NEW_PAGE:
            page_no += 1
            continue
        for entry in item[4] if len(item) > 4 and isinstance(item[4], list) else []:
            if not isinstance(entry, list) or not entry or not isinstance(entry[0], int):
                continue
            options = [o for o in (entry[1] if len(entry) > 1 and isinstance(entry[1], list) else []) if isinstance(o, list) and o]
            row = entry[3][0] if item[3] == 7 and len(entry) > 3 and isinstance(entry[3], list) and entry[3] else None
            fields.append({
                "page": page_no,
                "title": " ".join(str(item[1] or "").split()) + (f" [{row}]" if row else ""),
                "kind": KINDS.get(item[3], f"kind {item[3]}"),
                "entry": entry[0],
                "required": bool(entry[2]) if len(entry) > 2 else False,
                "options": [str(o[0]) for o in options if o[0] not in (None, "")],
                "other": any(len(o) > 4 and bool(o[4]) for o in options),
            })
    return fields


def content_digest(page: str) -> str | None:
    """A short fingerprint of what the form says and asks: its description and, for every
    item, title, explanation, kind and options. Only words a person wrote go into it, so
    that technical values of the page cannot make the same form look new. None if the
    page carries no form data."""
    try:
        data = _form_data(page)
        said: list[Any] = [str(data[1][0] or "")]
        for item in data[1][1]:
            if isinstance(item, list) and len(item) >= 4:
                said.append([str(item[1] or ""), str(item[2] or ""), item[3] if isinstance(item[3], int) else None])
        said.append([[f["entry"], f["options"], f["other"], f["required"]] for f in form_fields(page)])
    except ValueError:
        return None
    return hashlib.sha256(json.dumps(said, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def differences(before: list[dict[str, Any]], now: list[dict[str, Any]]) -> list[str]:
    """What changed between two lists of questions, one phrase per question."""
    old, new = {f["entry"]: f for f in before}, {f["entry"]: f for f in now}
    out = [f"new question \"{f['title']}\"" for e, f in new.items() if e not in old]
    out += [f"question gone \"{f['title']}\"" for e, f in old.items() if e not in new]
    for e, f in new.items():
        was = old.get(e)
        if was is None:
            continue
        what = [name for name in ("title", "kind", "options", "other", "page") if was.get(name) != f.get(name)]
        if what:
            out.append(f"question \"{f['title']}\" changed ({', '.join(what)})")
    return out


def compare_with_record(state: State, page: str) -> tuple[bool | None, str | None]:
    """Are the questions on the page the ones on record? (None, None) without a record."""
    record = state.load_json(RECORD, None)
    if not isinstance(record, dict) or not isinstance(record.get("fields"), list):
        return None, None
    day = str(record.get("recorded") or "")[:10]
    try:
        changed = differences(record["fields"], form_fields(page))
    except ValueError:
        return None, f"The questions of the form could not be read, so it is not known whether they are still those of {day}."
    if not changed:
        return True, f"The questions of the form are the same as on {day}."
    more = f"; and {len(changed) - 12} more" if len(changed) > 12 else ""
    return False, f"The questions of the form differ from those of {day}: " + "; ".join(changed[:12]) + more + "."


def prefill_url(address: str, values: dict[int, Any]) -> str:
    """The address that opens a Google form with answers already filled in. Opening it
    sends nothing. `values` maps the id of a field to its answer, to a list of answers
    for a field that takes several, or to {"other": text} for the free "other" answer."""
    pairs: list[tuple[str, str]] = [("usp", "pp_url")]
    for entry, value in values.items():
        for one in value if isinstance(value, (list, tuple)) else [value]:
            if isinstance(one, dict):
                pairs += [(f"entry.{entry}", "__other_option__"), (f"entry.{entry}.other_option_response", str(one["other"]))]
            else:
                pairs.append((f"entry.{entry}", str(one)))
    parts = urlsplit(address)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), ""))


def carried(page: str, entry: int, width: int = 170, limit: int = 6) -> list[str]:
    """The places where a page names a field outside the list of questions, with the text
    that follows: this is where a pre-filled page carries the answer."""
    text = re.sub(r"(?s)FB_PUBLIC_LOAD_DATA_\s*=.*?</script>", "", page)
    text = re.sub(r'(?s)data-params="[^"]*"', "", text)
    text = html.unescape(text)
    places = []
    for found in re.finditer(rf"(?<!\d){entry}(?!\d)", text):
        places.append(" ".join(text[max(0, found.start() - 60): found.end() + width].split()))
        if len(places) >= limit:
            break
    return places


def echo_values(fields: list[dict[str, Any]], long_text: int = 0) -> dict[int, Any]:
    """Made-up answers for a test of the pre-filled link: a recognisable word for every
    text field (long text padded to `long_text` characters), the last option otherwise
    (the last two where several can be chosen)."""
    values: dict[int, Any] = {}
    for f in fields:
        if f["options"]:
            values[f["entry"]] = f["options"][-2:] if f["kind"] == "any of" else f["options"][-1]
        elif f["kind"] in ("short text", "long text"):
            word = f"echo{f['entry']}"
            pad = max(0, long_text - len(word)) if f["kind"] == "long text" else 0
            values[f["entry"]] = word + " x" * (pad // 2)
    return values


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
    configured. The entry carries "new": True in the check in which the notice is found
    gone after it had been there (or on the first look), and again whenever the form says
    something different while the notice stays away."""
    if not cfg.credit_form_url:
        return None
    meta = state.load_json("meta.json", {})
    previous = meta.get(KEY) if isinstance(meta.get(KEY), dict) else {}
    last = parse_iso(previous.get("checked"))
    if not force and last is not None and now - last < CHECK_EVERY:
        return dict(previous, new=False)

    found, words = "unknown", None
    content, matches, questions = previous.get("content"), previous.get("as_recorded"), None
    try:
        page = (fetch or fetch_page)(cfg.credit_form_url)
        found = classify(page, cfg.credit_page_marker, cfg.credit_closed_notice)
        if found != "closed":
            words = excerpt(page, "apply for free LLM credits", width=600)
            logger.info("credit notice: page reads %s: %s", found, words)
        if found != "unknown":
            content = content_digest(page) or content
            same, questions = compare_with_record(state, page)
            matches = same if same is not None else matches  # a page without its list changes nothing
    except Exception as exc:  # noqa: BLE001 - a courtesy check, never a reason to fail a run
        logger.warning("credit notice: the page could not be read: %s", type(exc).__name__)

    definite_before = previous.get("definite")
    said_before = previous.get("content")
    seen = [c for c in previous.get("seen") or ([said_before] if said_before else []) if c]
    entry = {
        "state": found,
        "checked": iso(now),
        "since": previous.get("since") if previous.get("state") == found and previous.get("since") else iso(now),
        # the last state that was read for certain, and when
        "definite": found if found != "unknown" else definite_before,
        "definite_at": iso(now) if found != "unknown" else previous.get("definite_at"),
        # what the form says where the notice used to be, once the notice is gone
        "excerpt": words if found == "changed" else None,
        # fingerprint of everything the form says and asks, and since when it has been this one
        "content": content,
        "content_since": previous.get("content_since") if content == said_before and previous.get("content_since") else iso(now),
        "seen": (seen + [content] if content and content not in seen else seen)[-30:],
        # are the questions the ones recorded by the command `form`? None: no record, or not readable
        "as_recorded": matches,
        "questions": questions if found == "changed" else None,
    }
    if (
        force
        or found != previous.get("state")
        or content != said_before
        or matches != previous.get("as_recorded")
        or last is None
        or now - last >= SAVE_EVERY
    ):
        meta = state.load_json("meta.json", {})
        meta[KEY] = entry
        state.save_json("meta.json", meta)
    logger.info("credit notice: %s", found)
    # a version of the form that has not been seen before (a page that alternates between
    # two versions is reported once for each)
    says_something_new = bool(said_before) and bool(content) and content not in seen
    return dict(entry, new=(found == "changed" and (definite_before != "changed" or says_something_new)))


def record_fields(state: State, cfg: Config, now: datetime, page: str) -> dict[str, Any]:
    """Write the questions of the form down as the ones the answers are prepared for."""
    record = {"recorded": iso(now), "url": cfg.credit_form_url, "fields": form_fields(page)}
    state.save_json(RECORD, record)
    meta = state.load_json("meta.json", {})
    if isinstance(meta.get(KEY), dict):
        meta[KEY]["as_recorded"] = True
        state.save_json("meta.json", meta)
    return record


def status_line(entry: dict[str, Any] | None) -> str | None:
    """One line for STATUS.md."""
    if not entry:
        return None
    state, checked = entry.get("state"), entry.get("checked")
    if state == "closed":
        line = f"- Applications for free LLM credits (participation form): closed, read {checked}"
        if entry.get("as_recorded") is False:
            line += f"; the questions of the form are no longer the recorded ones (the form reads as it does now since {entry.get('content_since')})"
        return line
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
