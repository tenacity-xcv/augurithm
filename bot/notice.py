"""A notice on a public page, read without any account.

The tournament takes the applications for free LLM credits through its participation
form, and the form says in one sentence whether applications are closed. Applications
are served in order of arrival, so the bot reads the page in every run and reports when
that sentence is gone. It reads only; it never fills in or submits anything.

One sentence is a narrow sign: a form can take applications for one season and still say
that those for another are closed. So the bot also reports when the passages around the
sentence read differently, or when the form cannot be found for an hour, and it keeps
everything the form says as plain text (`form.txt`), for whoever wants to judge it.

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
# A page that cannot be read for this long is reported: a form that was moved, or closed to
# everybody, would otherwise look like an outage for ever.
UNREADABLE_AFTER = timedelta(hours=1)
KEY = "credit_notice"  # in meta.json
RECORD = "form.json"  # the questions of the form as the command `form` last recorded them
TEXT = "form.txt"  # everything the form says, as last read; its history shows what was reworded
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


def form_text(page: str) -> str:
    """Everything a person reads in the form: its name and description, then every item
    with its explanation and options, a line for each paragraph. The first line carries the
    fingerprint of the content. Raises ValueError when the page carries no form data."""
    data = _form_data(page)
    name = data[3] if len(data) > 3 and isinstance(data[3], str) else ""
    lines = [f"{name} [{content_digest(page)}]".strip(), "", *str(data[1][0] or "").splitlines()]
    options = {f["entry"]: f["options"] + (["(other)"] if f["other"] else []) for f in form_fields(page)}
    for item in data[1][1]:
        if not isinstance(item, list) or len(item) < 4:
            continue
        lines += ["", ("== next page: " if item[3] == NEW_PAGE else "## ") + " ".join(str(item[1] or "").split())]
        lines += str(item[2] or "").splitlines()
        for entry in item[4] if len(item) > 4 and isinstance(item[4], list) else []:
            if isinstance(entry, list) and entry and options.get(entry[0]):
                lines.append("Options: " + " | ".join(options[entry[0]]))
    return "\n".join(line.rstrip() for line in lines) + "\n"


def notice_passages(page: str, closed_notice: str) -> list[str]:
    """The passages of the form that carry the notice, in full. The form says it in more
    than one place, and the visible text ends with the first page of the form."""
    try:
        data = _form_data(page)
    except ValueError:
        return []
    said = [data[1][0]] + [item[2] for item in data[1][1] if isinstance(item, list) and len(item) > 2]
    passages = [" ".join(text.split()) for text in said if isinstance(text, str)]
    return [text for text in passages if closed_notice.lower() in text.lower()]


def sentence_changes(before: list[str], now: list[str]) -> str:
    """What was reworded between two lists of passages, sentence by sentence."""
    def sentences(passages: list[str]) -> list[str]:
        return [s for text in passages for s in re.split(r"(?<=[.!?:])\s+", text) if s]

    old, new = sentences(before), sentences(now)
    parts = [f"New: \"{s}\"" for s in dict.fromkeys(new) if s not in old]
    parts += [f"Gone: \"{s}\"" for s in dict.fromkeys(old) if s not in new]
    if len(before) != len(now):
        parts.append(f"The notice stands in {len(now)} place(s) of the form instead of {len(before)}.")
    return "\n".join(parts) or "The same sentences in another order."


def differences(before: list[dict[str, Any]], now: list[dict[str, Any]]) -> list[str]:
    """What changed between two lists of questions, one phrase per question."""
    old, new = {f["entry"]: f for f in before}, {f["entry"]: f for f in now}
    out = [f"new question \"{f['title']}\"" for e, f in new.items() if e not in old]
    out += [f"question gone \"{f['title']}\"" for e, f in old.items() if e not in new]
    for e, f in new.items():
        was = old.get(e)
        if was is None:
            continue
        what = [name for name in ("title", "kind", "required", "options", "other", "page") if was.get(name) != f.get(name)]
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


def carried_answers(page: str) -> dict[int, list[str]]:
    """The answers a pre-filled page carries, by field. The page lists them as
    [null, <field>, ["answer", ...], false] (seen on 2026-12-21)."""
    answers: dict[int, list[str]] = {}
    for found in re.finditer(r'\[null,(\d+),(\[(?:"(?:[^"\\]|\\.)*",?)*\]),(?:false|true|0|1)\]', html.unescape(page)):
        try:
            answers[int(found.group(1))] = [str(a) for a in json.loads(found.group(2))]
        except ValueError:
            continue
    return answers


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
    the notice is gone. "unknown": it is something else (an error page, a consent page).
    A page that lists the questions of a form is the form whatever its title says, so that
    a form renamed for a new season does not pass for a page that could not be read."""
    text = plain_text(page)
    try:
        listed = bool(form_fields(page))
    except ValueError:
        listed = False
    if not listed and (not page_marker or page_marker.lower() not in text.lower()):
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
    something different while the notice stays away. It carries "reworded": the passages
    with the notice as they read before, in the check in which they are found to read
    differently although the notice still stands. "unreadable" is True while the page has
    not been the form for UNREADABLE_AFTER."""
    if not cfg.credit_form_url:
        return None
    meta = state.load_json("meta.json", {})
    previous = meta.get(KEY) if isinstance(meta.get(KEY), dict) else {}
    last = parse_iso(previous.get("checked"))
    if not force and last is not None and now - last < CHECK_EVERY:
        return dict(previous, new=False, reworded=None, unreadable=False)

    found, words = "unknown", None
    content, matches, questions = previous.get("content"), previous.get("as_recorded"), None
    passages = previous.get("passages") or []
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
            passages = notice_passages(page, cfg.credit_closed_notice) or passages
            keep_text(state, page)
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
        # the passages that carry the notice, as last read
        "passages": passages,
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
    before = previous.get("passages") or []
    return dict(
        entry,
        new=(found == "changed" and (definite_before != "changed" or says_something_new)),
        reworded=before if found == definite_before == "closed" and before and passages != before and says_something_new else None,
        unreadable=found == "unknown" and now - (parse_iso(entry["since"]) or now) >= UNREADABLE_AFTER,
    )


def keep_text(state: State, page: str) -> None:
    """Write down what the form says, if it says something else than the text on file."""
    try:
        text = form_text(page)
    except ValueError:
        return
    path = state.root / TEXT
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        state.save_text(TEXT, text)


def record_fields(state: State, cfg: Config, now: datetime, page: str) -> dict[str, Any]:
    """Write the questions of the form down as the ones the answers are prepared for."""
    record = {"recorded": iso(now), "url": cfg.credit_form_url, "fields": form_fields(page)}
    state.save_json(RECORD, record)
    keep_text(state, page)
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
