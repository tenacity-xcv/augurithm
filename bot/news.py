"""What Metaculus writes about the next season and about free LLM credits.

`bot/notice.py` watches the form that takes the applications for free LLM credits. A new
form, a new rule or the date of the next season would show elsewhere: on the tournament's
news page, which has announced every season so far, on its resources page, which explains
who gets credits, and on the page of the next tournament, which exists some days before
the season is announced. The bot reads all three in every run through the API, keeps what
they say in `news.txt` on the state branch, and reports what is new about credits. It
reads only, and never a question.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
from datetime import datetime
from typing import Any

from .config import Config
from .metaculus import MetaculusNotFound
from .notice import SAVE_EVERY, sentences
from .state import State, iso, parse_iso

logger = logging.getLogger("bot.news")

RECORD = "news.json"
TEXT = "news.txt"  # written anew only when it changes; its history shows what was added or reworded
SITE = "https://www.metaculus.com"
LISTED = 12  # entries of the news page that are kept in the list
QUOTED = 5  # ... and of those that came after the first look, how many are quoted
SUBJECT = re.compile(r"credit", re.I)


def plain(text: str | None) -> str:
    """The words of a notebook (Markdown) or of a tournament's description (HTML), line by
    line: without pictures, which can be megabytes of data, and with the address of every
    link behind its words."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text or "")
    text = re.sub(r"<(https?://[^>\s]+)>", r"\1", text)
    text = re.sub(r'(?is)<a\b[^>]*\bhref="([^"]*)"[^>]*>(.*?)</a>', r"[\2](\1)", text)
    text = re.sub(r"(?i)</(?:p|li|div|h\d)>|<br\s*/?>", "\n", text)
    text = html.unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", text))
    text = re.sub(r"\[([^\]]*)\]\(([^)\s]*)[^)]*\)", r"\1 (\2)", text)
    return re.sub(r"\\([^A-Za-z0-9\s])", r"\1", text)


def passages(text: str | None) -> list[str]:
    """The lines that speak of credits, and every line under a heading that does."""
    out: list[str] = []
    under = 0  # depth of the heading about credits above the line; 0 = there is none
    for line in plain(text).splitlines():
        line = " ".join(line.split())
        depth = len(line) - len(line.lstrip("#"))
        if depth and (not under or depth <= under):
            under = depth if SUBJECT.search(line) else 0
        if line and (under or SUBJECT.search(line)):
            out.append(line)
    return out


def _day(stamp: Any) -> str:
    return str(stamp or "")[:10] or "?"


def notebook_page(post: dict[str, Any]) -> dict[str, Any]:
    book = post.get("notebook") or {}
    facts = [f"published {_day(post.get('published_at'))}"]
    if book.get("edited_at"):
        facts.append(f"edited {_day(book['edited_at'])}")
    facts.append(f"{int(post.get('comment_count') or 0)} comments")
    return {
        "name": " ".join(str(post.get("title") or "").split()),
        "url": f"{SITE}/notebooks/{int(post['id'])}/",
        "facts": ", ".join(facts),
        "says": passages(book.get("markdown")),
    }


def tournament_page(slug: str, found: dict[str, Any] | None) -> dict[str, Any]:
    page = {"name": slug, "url": f"{SITE}/tournament/{slug}/", "facts": "there is no such page yet", "says": []}
    if found:
        facts = [
            f"{_day(found.get('start_date'))} to {_day(found.get('close_date'))}",
            f"prize pool ${float(found.get('prize_pool') or 0):,.0f}",
            # "unlisted": only who knows the address finds it; the current season is "not_in_main_feed"
            f"visibility {found.get('visibility') or '?'}",
            f"created {_day(found.get('created_at'))}",
        ]
        page.update(name=str(found.get("name") or slug), facts=", ".join(facts), says=passages(found.get("description")))
    return page


def _mark(sentence: str) -> str:
    """A fingerprint of the letters and digits of a sentence (and so of the addresses in it):
    other punctuation, formatting or spacing does not make it new."""
    return hashlib.sha256(re.sub(r"[\W_]+", "", sentence.lower()).encode("utf-8")).hexdigest()[:12]


def check(state: State, cfg: Config, api: Any, now: datetime, *, force: bool = False) -> dict[str, Any] | None:
    """Read the pages and write down what changed. Returns the record, or None if no news
    page is configured. record["unheard"] lists what is new about credits and has not been
    reported yet; `heard` empties it. What the pages say at the first look is not new."""
    if not cfg.news_series:
        return None
    before = state.load_json(RECORD, {})
    record: dict[str, Any] = {"state": "unknown", "since": iso(now), "entries": [], "pages": {}, "seen": [], "unheard": []}
    record.update(json.loads(json.dumps(before)))
    first = not record["entries"]
    known = {e["id"] for e in record["entries"]}
    oldest = min((e["published"] for e in record["entries"]), default="")
    standing = [str(key) for key in (cfg.news_next, cfg.news_resources) if key]
    pages: dict[str, dict[str, Any]] = {}
    try:
        # The list carries every notebook in full, up to megabytes: only a new entry is a reason to load it.
        posts = api.notebooks(cfg.news_series, 1)
        if posts and posts[0]["id"] not in known:
            posts = api.notebooks(cfg.news_series, LISTED)
            record["entries"] = [
                {"id": p["id"], "title": " ".join(str(p.get("title") or "").split()), "published": str(p.get("published_at") or "")}
                for p in posts
            ]
        if not posts:
            raise ValueError("the list of news is empty")
        for post in posts:
            new = not first and post["id"] not in known and str(post.get("published_at") or "") > oldest
            if new or str(post["id"]) in record["pages"]:
                pages[str(post["id"])] = notebook_page(post)
        if cfg.news_next:
            try:
                found = api.project(cfg.news_next)
            except MetaculusNotFound:
                found = None
            pages[cfg.news_next] = tournament_page(cfg.news_next, found)
        if cfg.news_resources:
            pages[str(cfg.news_resources)] = notebook_page(api.get_post(cfg.news_resources))
        reached = "read"
    except Exception as exc:  # noqa: BLE001 - a courtesy check, never a reason to fail a run
        logger.warning("news: the pages could not be read: %s", type(exc).__name__)
        reached = "unknown"
    if reached != record["state"]:
        record.update(state=reached, since=iso(now))

    seen = set(record["seen"])
    for key, page in pages.items():
        fresh = [" ".join(s for s in sentences([passage]) if _mark(s) not in seen) for passage in page["says"]]
        seen.update(_mark(s) for s in sentences(page["says"]))
        first_look = key in standing and key not in record["pages"]
        if any(fresh) and not first_look:
            record["unheard"].append(dict(page, says=[words for words in fresh if words]))
        record["pages"][key] = page
    record["seen"] = sorted(seen)
    quoted = [str(e["id"]) for e in record["entries"] if str(e["id"]) in record["pages"] and str(e["id"]) not in standing]
    record["pages"] = {key: record["pages"][key] for key in standing + quoted[:QUOTED] if key in record["pages"]}

    saved = parse_iso(before.get("checked"))
    unchanged = {k: v for k, v in before.items() if k != "checked"} == {k: v for k, v in record.items() if k != "checked"}
    if force or not unchanged or saved is None or now - saved >= SAVE_EVERY:
        record["checked"] = iso(now)
        state.save_json(RECORD, record)
    text = news_text(record, standing)
    path = state.root / TEXT
    if record["entries"] and (not path.exists() or path.read_text(encoding="utf-8") != text):
        state.save_text(TEXT, text)
    return record


def heard(state: State) -> None:
    """What was new has been reported."""
    record = state.load_json(RECORD, {})
    record["unheard"] = []
    state.save_json(RECORD, record)


def news_text(record: dict[str, Any], standing: list[str]) -> str:
    """Everything on record, for whoever wants to judge it."""
    lines = [
        "What Metaculus writes about the next season and about free LLM credits.",
        "Written anew only when something changes; when it was last read is in news.json.",
        "",
        f"## News page, newest first ({SITE}/futureeval/news/)",
    ]
    lines += [f"{_day(e['published'])}  {e['title']}  {SITE}/notebooks/{e['id']}/" for e in record["entries"]]
    pages = record["pages"]
    for key in [k for k in pages if k not in standing] + [k for k in standing if k in pages]:
        page = pages[key]
        lines += ["", f"## {page['name']}", f"{page['facts']}, {page['url']}"]
        lines += [f"> {words}" for words in page["says"]] or ["Says nothing about credits."]
    return "\n".join(lines) + "\n"


def report(unheard: list[dict[str, Any]]) -> str:
    """What is new about credits, page by page, as the text of an alarm."""
    parts = []
    for page in unheard:
        shown = [words[:700] + (" ..." if len(words) > 700 else "") for words in page["says"][:12]]
        if len(page["says"]) > len(shown):
            shown.append(f"... and {len(page['says']) - len(shown)} more passages")
        parts.append(f"**{page['name']}** ({page['facts']}): {page['url']}\n\n" + "\n".join(f"> {words}\n>" for words in shown))
    # a name in the words of others must not notify anybody on GitHub
    return re.sub(r"(?<![\w.])@(?=\w)", "@\u200b", "\n\n".join(parts))


def status_line(record: dict[str, Any] | None) -> str | None:
    """One line for STATUS.md."""
    if not record or not record.get("entries"):
        return None
    newest = record["entries"][0]
    line = f"- News of the tournament: newest entry \"{newest['title']}\" of {_day(newest['published'])}"
    line += "".join(f"; {p['name']}: {p['facts']}" for p in record["pages"].values() if "/tournament/" in p["url"])
    if record.get("state") != "read":
        return line + f"; the pages could not be read since {record.get('since')}"
    return line + f"; read {record.get('checked')}"
