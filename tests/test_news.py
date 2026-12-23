from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from bot import news
from bot.config import load_config
from bot.metaculus import MetaculusNotFound
from bot.state import State

UTC = timezone.utc
START = datetime(2026, 12, 23, 20, tzinfo=UTC)
FORM = "https://forms.gle/abc"


def cfg():
    return load_config()


def notebook(number, title, day, text="Nothing special.", comments=0, edited=None):
    return {
        "id": number, "title": title, "published_at": f"{day}T03:00:00Z", "comment_count": comments,
        "notebook": {"markdown": text, "edited_at": edited},
    }


class Api:
    """Stand-in for Metaculus with a news page, a resources page and a tournament that may not exist yet."""

    def __init__(self):
        self.posts = [notebook(20, "Advice from bot makers", "2026-12-01", "The free credits helped me."),
                      notebook(10, "Announcing the Fall season", "2026-09-08", f"Apply for credits with this [form]({FORM}).")]
        self.resources = notebook(38928, "Resources", "2025-07-30", "Apply for credits any time.\n\nHave fun.", 27, "2026-12-15T18:00:00Z")
        self.season = None
        self.asked = []

    def notebooks(self, series, limit):
        assert series == "futureeval-posts"
        self.asked.append(limit)
        return self.posts[:limit]

    def get_post(self, post_id):
        assert post_id == 38928
        return self.resources

    def project(self, slug):
        assert slug == cfg().news_next
        if self.season is None:
            raise MetaculusNotFound("not found")
        return self.season


SEASON = {
    "name": "Spring 2027 Bot Tournament", "start_date": "2027-01-25T00:00:00Z", "close_date": "2027-07-15T00:00:00Z",
    "prize_pool": "50000.00", "visibility": "unlisted", "created_at": "2026-12-22T21:26:24Z", "description": "<p>Welcome!</p>",
}


def test_the_configured_pages():
    c = cfg()
    assert c.news_series == "futureeval-posts" and c.news_resources == 38928 and c.news_next


def test_plain_words_of_a_notebook_and_of_a_description():
    text = "![chart](data:image/png;base64,Y3JlZGl0) See the [<u>form</u>](https://forms.gle/x) or <https://a.example/b>.\\~\\$100 &amp; a\\_b"
    assert news.plain(text) == " See the form (https://forms.gle/x) or https://a.example/b.~$100 & a_b"
    assert news.plain('<p>Read <a href="https://m.example/r">this</a>.</p><p>Bye</p>') == "Read this (https://m.example/r).\nBye\n"
    assert news.plain(None) == ""


def test_passages_are_lines_about_credits_and_everything_under_a_heading_about_them():
    text = ("# Overview\nWelcome.\nCompetitors can apply for free LLM credits [here](https://forms.gle/new).\nBring friends.\n"
            "## More about Free LLM Credits\n\n* **When**: The window opens on January 5.\n### Details\nAsk Ben.\n## Prizes\nMoney.")
    assert news.passages(text) == [
        "Competitors can apply for free LLM credits here (https://forms.gle/new).",
        "## More about Free LLM Credits",
        "* **When**: The window opens on January 5.",
        "### Details",
        "Ask Ben.",
    ]


def test_the_first_look_is_no_news_and_an_idle_run_reads_little_and_writes_nothing(tmp_path):
    state, api = State(tmp_path), Api()
    first = news.check(state, cfg(), api, START)
    assert first["state"] == "read" and first["unheard"] == [] and api.asked == [1, news.LISTED]
    text = (tmp_path / "news.txt").read_text()
    assert "2026-12-01  Advice from bot makers  https://www.metaculus.com/notebooks/20/" in text
    assert "## Resources\npublished 2025-07-30, edited 2026-12-15, 27 comments, https://www.metaculus.com/notebooks/38928/\n> Apply for credits any time.\n" in text
    assert "there is no such page yet" in text and "helped me" not in text  # old entries are listed, not quoted
    before = {p.name: p.stat().st_mtime_ns for p in tmp_path.glob("news.*")}
    assert news.check(state, cfg(), api, START + timedelta(minutes=20))["unheard"] == []
    assert api.asked == [1, news.LISTED, 1]  # the whole list only when there is a new entry
    assert {p.name: p.stat().st_mtime_ns for p in tmp_path.glob("news.*")} == before
    news.check(state, cfg(), api, START + timedelta(hours=7))  # now and then it is written down that the pages were read
    assert state.load_json("news.json", {})["checked"] == "2026-12-24T03:00:00+00:00"


def test_a_new_entry_that_speaks_of_credits_is_reported_until_it_is_heard(tmp_path):
    state, api = State(tmp_path), Api()
    news.check(state, cfg(), api, START)
    api.posts = [notebook(31, "Survey results", "2027-01-05", "Bots are good."),
                 notebook(30, "Announcing the Spring season", "2027-01-05", f"Starts soon.\n* Credits: apply with this [form]({FORM}). Hurry.")] + api.posts
    for _ in range(2):  # nobody has heard of it yet
        found = news.check(state, cfg(), api, START + timedelta(days=13))
        assert [(p["name"], p["says"]) for p in found["unheard"]] == [
            ("Announcing the Spring season", [f"* Credits: apply with this form ({FORM}). Hurry."])]
    text = (tmp_path / "news.txt").read_text()
    assert text.index("Survey results") < text.index("Announcing the Spring season") < text.index("Advice from bot makers")
    assert "## Survey results\npublished 2027-01-05, 0 comments, https://www.metaculus.com/notebooks/31/\nSays nothing about credits." in text
    assert f"> * Credits: apply with this form ({FORM}). Hurry." in text
    news.heard(state)
    assert news.check(state, cfg(), api, START + timedelta(days=13, minutes=20))["unheard"] == []


def test_only_what_is_new_on_a_known_page_is_reported(tmp_path):
    state, api = State(tmp_path), Api()
    news.check(state, cfg(), api, START)
    api.resources = notebook(38928, "Resources", "2025-07-30", "Apply for credits any time. The top 5% get credits first.\n\nHave more fun.", 28, "2027-01-04T18:00:00Z")
    found = news.check(state, cfg(), api, START + timedelta(days=12))
    assert [p["says"] for p in found["unheard"]] == [["The top 5% get credits first."]]
    news.heard(state)
    # the same words on another page, and other words that have nothing to do with credits
    api.season = dict(SEASON, description="<p>The top 5% get credits first.</p><p>Have fun.</p>")
    assert news.check(state, cfg(), api, START + timedelta(days=13))["unheard"] == []
    api.season = dict(SEASON, description="<p>Credits are given out from January 8.</p>")
    found = news.check(state, cfg(), api, START + timedelta(days=14))
    assert [(p["url"], p["says"]) for p in found["unheard"]] == [
        (f"https://www.metaculus.com/tournament/{cfg().news_next}/", ["Credits are given out from January 8."])]


def test_other_formatting_is_not_new_but_another_address_is(tmp_path):
    state, api = State(tmp_path), Api()
    api.resources = notebook(38928, "Resources", "2025-07-30", f"Apply for credits with this [form]({FORM}), see limit_left.")
    news.check(state, cfg(), api, START)
    api.resources = notebook(38928, "Resources", "2025-07-30", f"* **Apply** for credits  with this [<u>form</u>]({FORM}), see \"limit\\_left\"!")
    assert news.check(state, cfg(), api, START + timedelta(hours=1))["unheard"] == []
    api.resources = notebook(38928, "Resources", "2025-07-30", "Apply for credits with this [form](https://forms.gle/new), see limit_left.")
    assert [p["says"] for p in news.check(state, cfg(), api, START + timedelta(hours=2))["unheard"]] == [
        ["Apply for credits with this form (https://forms.gle/new), see limit_left."]]


def test_an_old_entry_that_moves_back_into_the_list_is_not_new(tmp_path):
    state, api = State(tmp_path), Api()
    old = notebook(5, "Announcing the Summer season", "2026-05-01", "Apply for summer credits.")
    news.check(state, cfg(), api, START)
    api.posts = [notebook(30, "Something", "2027-01-05"), *api.posts, old]
    assert news.check(state, cfg(), api, START + timedelta(days=13))["unheard"] == []


def test_the_page_of_the_next_tournament(tmp_path):
    state, api = State(tmp_path), Api()
    news.check(state, cfg(), api, START)
    api.season = SEASON
    record = news.check(state, cfg(), api, START + timedelta(minutes=20))
    facts = "2027-01-25 to 2027-07-15, prize pool $50,000, visibility unlisted, created 2026-12-22"
    assert record["unheard"] == [] and f"## Spring 2027 Bot Tournament\n{facts}, " in (tmp_path / "news.txt").read_text()
    assert facts in news.status_line(record) and 'newest entry "Advice from bot makers" of 2026-12-01' in news.status_line(record)


def test_pages_that_cannot_be_read_change_nothing(tmp_path):
    state, api = State(tmp_path), Api()
    before = news.check(state, cfg(), api, START)

    class Down(Api):
        def notebooks(self, series, limit):
            raise OSError("no route")

    entry = news.check(state, cfg(), Down(), START + timedelta(minutes=20))
    assert entry["state"] == "unknown" and entry["entries"] == before["entries"] and entry["pages"] == before["pages"]
    assert "could not be read since 2026-12-23T20:20:00+00:00" in news.status_line(entry)
    assert news.check(state, cfg(), api, START + timedelta(minutes=40))["state"] == "read"
    # an empty list is no news page either
    api.posts = []
    assert news.check(state, cfg(), api, START + timedelta(hours=1))["state"] == "unknown"
    assert news.status_line({}) is None and news.status_line(None) is None


def test_nothing_configured_means_no_check(tmp_path):
    assert news.check(State(tmp_path), replace(cfg(), news_series=None), None, START) is None


def test_the_report_quotes_and_notifies_nobody():
    page = {"name": "News", "facts": "published 2027-01-05, 0 comments", "url": "u", "says": ["Ask @ben or ben@m.example about credits.", "x" * 800]}
    text = news.report([page])
    assert text.startswith("**News** (published 2027-01-05, 0 comments): u\n\n> Ask @\u200bben or ben@m.example about credits.")
    assert "x" * 700 + " ..." in text and "x" * 701 not in text
    assert "... and 3 more passages" in news.report([dict(page, says=["credits"] * 15)])


# ------------------------------------------------------------------------- the alarm
def make_ctx(tmp_path, api):
    from bot.alarm import Alarms

    class Ctx:
        pass

    ctx = Ctx()
    ctx.cfg, ctx.state, ctx.metaculus = cfg(), State(tmp_path), api
    ctx.alarms = Alarms(ctx.state)
    return ctx


@pytest.fixture
def clock(monkeypatch):
    from bot import run

    now = {"now": START}
    monkeypatch.setattr(run, "utcnow", lambda: now["now"])
    monkeypatch.setattr("bot.alarm.utcnow", lambda: now["now"])
    return now


ANNOUNCEMENT = notebook(30, "Announcing the Spring season", "2027-01-05", f"Apply for credits with this [form]({FORM}).")


def test_the_alarm_comes_once_and_closes_after_a_day(tmp_path, clock, monkeypatch):
    from bot.run import watch_news

    api = Api()
    ctx = make_ctx(tmp_path, api)
    bodies, write = [], ctx.alarms.raise_alarm
    monkeypatch.setattr(ctx.alarms, "raise_alarm", lambda key, title, body: (bodies.append(body), write(key, title, body)))
    watch_news(ctx)
    assert ctx.alarms.active() == {}
    api.posts = [ANNOUNCEMENT] + api.posts
    clock["now"] += timedelta(minutes=20)
    watch_news(ctx)
    watch_news(ctx)
    assert len(bodies) == 1 and "credit-news" in ctx.alarms.active()
    assert "Announcing the Spring season" in bodies[0] and f"> Apply for credits with this form ({FORM})." in bodies[0]
    assert ctx.cfg.credit_form_url in bodies[0]
    clock["now"] += timedelta(days=1)
    watch_news(ctx)
    assert ctx.alarms.active() == {}
    # a run never fails because of the news
    ctx.metaculus = None
    watch_news(ctx)


def test_an_alarm_that_reached_nobody_is_raised_again(tmp_path, clock, monkeypatch):
    from bot.run import watch_news

    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    api = Api()
    ctx = make_ctx(tmp_path, api)
    down, posted = {"now": True}, []

    def post(path, payload):
        if down["now"]:
            raise OSError("GitHub is down")
        posted.append((path, payload.get("title")))
        return {"number": 7}

    monkeypatch.setattr(ctx.alarms, "_post", post)
    monkeypatch.setattr(ctx.alarms, "_ensure_label", lambda: None)
    watch_news(ctx)
    api.posts = [ANNOUNCEMENT] + api.posts
    watch_news(ctx)
    assert posted == []
    down["now"] = False
    watch_news(ctx)
    watch_news(ctx)
    assert posted == [("/repos/owner/repo/issues", "Bot alarm: Metaculus has news about free LLM credits")]


def test_command_news(tmp_path, monkeypatch, capsys):
    from bot import run

    api = Api()
    monkeypatch.setattr(run, "build_context", lambda args, c, publish: make_ctx(tmp_path, api))
    assert run.main(["news"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("news: read, checked ") and "\n| ## Resources\n" in out
    assert run.main(["news", "--read", "38928"]) == 0
    assert "| Resources\n| published 2025-07-30, edited 2026-12-15, 27 comments" in capsys.readouterr().out
    api.resources = {"id": 38928, "title": "Will it rain?", "question": {"id": 1}}
    assert run.main(["news", "--read", "38928"]) == 1
    assert "rain" not in capsys.readouterr().out
