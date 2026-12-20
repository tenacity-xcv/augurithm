from datetime import datetime, timedelta, timezone

from bot import notice
from bot.config import load_config
from bot.state import State

UTC = timezone.utc
FORM = "<html><head><title>FutureEval Participation and Credits Form</title></head><body>{body}</body></html>"
CLOSED = FORM.format(body="<div>Do you want to apply for free LLM credits?</div><div>UPDATE: Credit requests are now&nbsp;closed for the Fall season.</div>")
OPEN = FORM.format(body="<div>Do you want to apply for free LLM credits?</div><div>Applications for the Spring season are open.</div>")


def dt(*args):
    return datetime(*args, tzinfo=UTC)


def cfg():
    return load_config()


def test_the_configured_page_is_the_participation_form():
    c = cfg()
    assert c.credit_form_url and c.credit_page_marker and c.credit_closed_notice


def test_classify_tells_the_form_with_and_without_the_notice_from_other_pages():
    c = cfg()
    assert notice.classify(CLOSED, c.credit_page_marker, c.credit_closed_notice) == "closed"
    assert notice.classify(OPEN, c.credit_page_marker, c.credit_closed_notice) == "changed"
    # an error or consent page says nothing about the notice
    assert notice.classify("<html><body>Before you continue</body></html>", c.credit_page_marker, c.credit_closed_notice) == "unknown"
    # text inside a script is not the page's text
    hidden = FORM.format(body="<script>var x = 'Credit requests are now closed';</script><p>Apply now.</p>")
    assert notice.classify(hidden, c.credit_page_marker, c.credit_closed_notice) == "changed"


def test_the_page_is_read_every_few_hours_only(tmp_path):
    state, calls = State(tmp_path), []

    def fetch(url):
        calls.append(url)
        return CLOSED

    first = notice.check(state, cfg(), dt(2026, 12, 20, 14), fetch=fetch)
    assert first["state"] == "closed" and first["new"] is False
    again = notice.check(state, cfg(), dt(2026, 12, 20, 15), fetch=fetch)
    assert again["state"] == "closed" and len(calls) == 1
    notice.check(state, cfg(), dt(2026, 12, 20, 15), force=True, fetch=fetch)
    notice.check(state, cfg(), dt(2026, 12, 20, 21, 1), fetch=fetch)
    assert len(calls) == 3
    assert state.load_json("meta.json", {})["credit_notice"]["since"] == "2026-12-20T14:00:00+00:00"


def test_the_change_is_reported_once(tmp_path):
    state = State(tmp_path)
    notice.check(state, cfg(), dt(2026, 12, 20, 14), fetch=lambda url: CLOSED)
    gone = notice.check(state, cfg(), dt(2026, 12, 21, 2), fetch=lambda url: OPEN)
    assert gone["state"] == "changed" and gone["new"] is True
    later = notice.check(state, cfg(), dt(2026, 12, 21, 9), fetch=lambda url: OPEN)
    assert later["state"] == "changed" and later["new"] is False
    assert later["since"] == "2026-12-21T02:00:00+00:00"


def test_a_form_found_open_on_the_first_look_is_reported(tmp_path):
    first = notice.check(State(tmp_path), cfg(), dt(2026, 12, 20, 14), fetch=lambda url: OPEN)
    assert first["new"] is True


def test_a_page_that_cannot_be_read_changes_nothing(tmp_path):
    state = State(tmp_path)
    notice.check(state, cfg(), dt(2026, 12, 20, 14), fetch=lambda url: CLOSED)

    def broken(url):
        raise OSError("no route")

    entry = notice.check(state, cfg(), dt(2026, 12, 21, 2), fetch=broken)
    assert entry["state"] == "unknown" and entry["new"] is False
    assert entry["definite"] == "closed" and entry["definite_at"] == "2026-12-20T14:00:00+00:00"
    # a consent page in between does not make a later "open" look old
    notice.check(state, cfg(), dt(2026, 12, 21, 9), fetch=lambda url: "<html>Before you continue</html>")
    gone = notice.check(state, cfg(), dt(2026, 12, 21, 16), fetch=lambda url: OPEN)
    assert gone["new"] is True


def test_no_page_configured_means_no_check(tmp_path):
    from dataclasses import replace

    assert notice.check(State(tmp_path), replace(cfg(), credit_form_url=None), dt(2026, 12, 20), fetch=lambda url: 1 / 0) is None


def test_status_line():
    assert notice.status_line(None) is None
    assert "closed, read 2026-12-20T14:00:00+00:00" in notice.status_line({"state": "closed", "checked": "2026-12-20T14:00:00+00:00"})
    assert "may be open" in notice.status_line({"state": "changed", "checked": "x", "since": "y"})
    line = notice.status_line({"state": "unknown", "checked": "x", "definite": "closed", "definite_at": "y"})
    assert "could not be read" in line and "closed at y" in line
