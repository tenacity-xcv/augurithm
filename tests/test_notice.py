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


def test_every_run_reads_the_page_and_an_unchanged_result_is_written_down_rarely(tmp_path):
    state, calls = State(tmp_path), []

    def fetch(url):
        calls.append(url)
        return CLOSED

    def stored():
        return state.load_json("meta.json", {})["credit_notice"]

    first = notice.check(state, cfg(), dt(2026, 12, 20, 14), fetch=fetch)
    assert first["state"] == "closed" and first["new"] is False and stored()["checked"] == "2026-12-20T14:00:00+00:00"
    notice.check(state, cfg(), dt(2026, 12, 20, 14, 5), fetch=fetch)  # the same run again: not read twice
    assert len(calls) == 1
    notice.check(state, cfg(), dt(2026, 12, 20, 14, 20), fetch=fetch)  # the next runs read the page ...
    notice.check(state, cfg(), dt(2026, 12, 20, 14, 40), fetch=fetch)
    assert len(calls) == 3
    assert stored()["checked"] == "2026-12-20T14:00:00+00:00"  # ... and leave nothing to commit
    notice.check(state, cfg(), dt(2026, 12, 20, 20, 1), fetch=fetch)  # after six hours it is written down again
    assert stored()["checked"] == "2026-12-20T20:01:00+00:00"
    assert stored()["since"] == "2026-12-20T14:00:00+00:00"


def test_the_words_of_the_form_are_kept_when_the_notice_is_gone(tmp_path):
    state = State(tmp_path)
    notice.check(state, cfg(), dt(2026, 12, 20, 14), fetch=lambda url: CLOSED)
    gone = notice.check(state, cfg(), dt(2026, 12, 20, 14, 20), fetch=lambda url: OPEN)
    assert gone["new"] is True and "Applications for the Spring season are open." in gone["excerpt"]
    assert state.load_json("meta.json", {})["credit_notice"]["state"] == "changed"  # a change is written down at once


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


# ----------------------------------------------------------------- the questions of the form
import json  # noqa: E402

import pytest  # noqa: E402

QUESTIONS = [
    [101, "Bot  name", None, 0, [[1001, None, 1]]],
    [102, "Do you want to apply for free LLM credits?", "UPDATE: Credit requests are now closed.", 2,
     [[1002, [["Yes", None, None, None, 0], ["No", None, None, None, 0]], 1]]],
    [103, "Credits", None, 8],
    [104, "Describe your bot idea", None, 1, [[1003, None, 1]]],
    [105, "Development process", None, 4,
     [[1004, [["Iterating", None, None, None, 0], ["Manual review", None, None, None, 0], ["", None, None, None, 1]], 0]]],
    [106, "How critical are these credits?", None, 5, [[1005, [["1"], ["2"], ["3"]], 1, ["not", "very"]]]],
    [107, "Just text", "no field", 6],
]


def form_page(questions=QUESTIONS, closed=True, answers=None):
    data = [answers, ["About the tournament", questions], "/forms", "FutureEval Participation and Credits Form"]
    words = "UPDATE: Credit requests are now closed for the Fall season." if closed else "Applications are open."
    return FORM.format(body=f"<div>Do you want to apply for free LLM credits?</div><div>{words}</div>"
                            f"<script>var FB_PUBLIC_LOAD_DATA_ = {json.dumps(data)};</script>")


def test_the_questions_of_the_form_are_read_from_its_page():
    fields = notice.form_fields(form_page())
    assert [f["entry"] for f in fields] == [1001, 1002, 1003, 1004, 1005]
    assert [f["page"] for f in fields] == [1, 1, 2, 2, 2]  # item 103 starts the second page
    assert fields[0] == {"page": 1, "title": "Bot name", "kind": "short text", "entry": 1001, "required": True, "options": [], "other": False}
    assert fields[1]["kind"] == "one of" and fields[1]["options"] == ["Yes", "No"]
    assert fields[3]["kind"] == "any of" and fields[3]["options"] == ["Iterating", "Manual review"] and fields[3]["other"] is True
    assert fields[3]["required"] is False
    assert fields[4]["kind"] == "scale" and fields[4]["options"] == ["1", "2", "3"]
    with pytest.raises(ValueError):
        notice.form_fields(CLOSED)  # a page without the list of questions
    with pytest.raises(ValueError):
        notice.form_fields("<script>var FB_PUBLIC_LOAD_DATA_ = [1, 2];</script>")


def test_fingerprint_of_the_form_follows_its_words_not_the_rest_of_the_page():
    same = form_page().replace("<body>", "<body><p>Sign in to Google to save your progress.</p>")
    assert notice.content_digest(form_page()) == notice.content_digest(same)
    reworded = json.loads(json.dumps(QUESTIONS))
    reworded[1][2] = "Applications for the Spring season are open."
    assert notice.content_digest(form_page(reworded)) != notice.content_digest(form_page())
    assert notice.content_digest(CLOSED) is None


def more_questions():
    changed = json.loads(json.dumps(QUESTIONS))
    changed.append([108, "Which season?", None, 3, [[1006, [["Spring"], ["Fall"]], 1]]])
    changed[4][4][0][1].insert(0, ["Backtesting", None, None, None, 0])
    del changed[0]
    return changed


def test_differences_between_two_lists_of_questions():
    before, now = notice.form_fields(form_page()), notice.form_fields(form_page(more_questions()))
    assert notice.differences(before, before) == []
    assert notice.differences(before, now) == [
        'new question "Which season?"',
        'question gone "Bot name"',
        'question "Development process" changed (options)',
    ]


def test_the_report_says_whether_the_questions_are_the_recorded_ones(tmp_path):
    state = State(tmp_path)
    first = notice.check(state, cfg(), dt(2026, 12, 20, 14), fetch=lambda url: form_page())
    assert first["as_recorded"] is None and first["questions"] is None  # nothing on record yet
    record = notice.record_fields(state, cfg(), dt(2026, 12, 21), form_page())
    assert len(record["fields"]) == 5 and state.load_json("form.json", {})["recorded"] == "2026-12-21T00:00:00+00:00"
    assert state.load_json("meta.json", {})["credit_notice"]["as_recorded"] is True
    still = notice.check(state, cfg(), dt(2026, 12, 21, 1), fetch=lambda url: form_page())
    assert still["as_recorded"] is True and still["new"] is False
    # the form is edited while applications stay closed: no report, but it is written down and shown
    edited = notice.check(state, cfg(), dt(2026, 12, 22), fetch=lambda url: form_page(more_questions()))
    assert edited["state"] == "closed" and edited["new"] is False and edited["as_recorded"] is False
    stored = state.load_json("meta.json", {})["credit_notice"]
    assert stored["as_recorded"] is False and stored["content_since"] == "2026-12-22T00:00:00+00:00"
    assert "no longer the recorded ones" in notice.status_line(stored)
    # the notice goes: the report names what changed
    gone = notice.check(state, cfg(), dt(2026, 12, 23), fetch=lambda url: form_page(more_questions(), closed=False))
    assert gone["new"] is True
    assert gone["questions"].startswith("The questions of the form differ from those of 2026-12-21: new question")
    same = notice.check(State(tmp_path / "other"), cfg(), dt(2026, 12, 23), fetch=lambda url: form_page(closed=False))
    assert same["questions"] is None
    notice.record_fields(State(tmp_path / "other"), cfg(), dt(2026, 12, 23), form_page())
    same = notice.check(State(tmp_path / "other"), cfg(), dt(2026, 12, 23, 1), fetch=lambda url: form_page(closed=False))
    assert same["questions"] == "The questions of the form are the same as on 2026-12-23."


def test_a_form_that_says_something_new_while_the_notice_is_away_is_reported_again(tmp_path):
    state = State(tmp_path)
    reworded = json.loads(json.dumps(QUESTIONS))
    reworded[1][2] = "Credit requests are closed until January."  # other words, no opening
    opened = json.loads(json.dumps(QUESTIONS))
    opened[1][2] = "Applications for the Spring season are open."
    notice.check(state, cfg(), dt(2026, 12, 20, 14), fetch=lambda url: form_page())
    assert notice.check(state, cfg(), dt(2026, 12, 21), fetch=lambda url: form_page(reworded, closed=False))["new"] is True
    assert notice.check(state, cfg(), dt(2026, 12, 21, 1), fetch=lambda url: form_page(reworded, closed=False))["new"] is False
    assert notice.check(state, cfg(), dt(2026, 12, 22), fetch=lambda url: form_page(opened, closed=False))["new"] is True
    # a page that alternates between versions it has shown before is not reported over and over
    assert notice.check(state, cfg(), dt(2026, 12, 22, 1), fetch=lambda url: form_page(reworded, closed=False))["new"] is False
    assert notice.check(state, cfg(), dt(2026, 12, 22, 2), fetch=lambda url: form_page(opened, closed=False))["new"] is False
    # a page without the list of questions in between changes nothing
    assert notice.check(state, cfg(), dt(2026, 12, 22, 3), fetch=lambda url: OPEN)["new"] is False


def test_prefilled_link_and_made_up_answers():
    fields = notice.form_fields(form_page())
    values = notice.echo_values(fields, long_text=40)
    assert values[1001] == "echo1001" and values[1002] == "No" and values[1004] == ["Iterating", "Manual review"]
    assert values[1003].startswith("echo1003 x") and 38 <= len(values[1003]) <= 40 and values[1005] == "3"
    link = notice.prefill_url("https://docs.google.com/forms/d/e/abc/viewform?usp=send_form", {1001: "a b&c", 1004: ["Iterating", {"other": "my own"}]})
    assert link == (
        "https://docs.google.com/forms/d/e/abc/viewform?usp=pp_url&entry.1001=a+b%26c&entry.1004=Iterating"
        "&entry.1004=__other_option__&entry.1004.other_option_response=my+own"
    )


def test_command_form_records_the_questions(tmp_path, monkeypatch, capsys):
    from bot import run as run_module

    monkeypatch.setattr(run_module, "_state_dir", lambda: str(tmp_path))
    opened = []

    def open_page(url, timeout=20.0):
        opened.append(url)
        return "https://docs.google.com/forms/d/e/abc/viewform?usp=send_form", form_page()

    monkeypatch.setattr(notice, "open_page", open_page)
    # the page carries the answers as [null, field, [answers], false], escaped inside an attribute
    filled = form_page() + ('<div data-x="[[&quot;1001&quot;,[null,1001,[&quot;echo1001&quot;],false]],'
                            '[&quot;1002&quot;,[null,1002,[&quot;No&quot;],false]],'
                            '[&quot;1004&quot;,[null,1004,[&quot;Iterating&quot;,&quot;Manual review&quot;],false]],'
                            '[&quot;1005&quot;,[null,1005,[&quot;3&quot;],false]]]"></div>')
    monkeypatch.setattr(notice, "fetch_page", lambda url, timeout=20.0: filled)
    assert run_module.main(["form", "--raw", "--echo"]) == 1  # one answer is not carried
    out = capsys.readouterr().out
    assert "address: https://docs.google.com/forms/d/e/abc/viewform\n" in out and "notice: closed" in out
    assert out.count("item: ") == len(QUESTIONS)
    assert "shown            short text     Bot name" in out and "NOT SHOWN        long text      Describe your bot idea" in out
    assert "shown            one of         Do you want to apply" in out and "shown            any of         Development process" in out
    assert "shown            scale          How critical" in out and "answers the page does not show: 1" in out
    assert notice.carried_answers(filled)[1004] == ["Iterating", "Manual review"]
    assert len(State(tmp_path).load_json("form.json", {})["fields"]) == 5
    assert run_module.main(["form"]) == 0
    assert "the same questions" in capsys.readouterr().out


# ----------------------------------------------------------------- more than one sentence
def with_words(first=None, second=None, about="About the tournament", name="FutureEval Participation and Credits Form"):
    """The form with the notice in two places, as the real one has it."""
    questions = json.loads(json.dumps(QUESTIONS))
    questions[1][2] = first if first is not None else "UPDATE: Credit requests are now closed for the Fall season. We plan to reopen."
    questions[2][2] = second if second is not None else "Please read this.\n\nUPDATE: Credit requests are now closed for the Fall season. We plan to reopen."
    data = [None, [about, questions], "/forms", name]
    shown = f"<title>{name}</title><p>{about}</p><p>{questions[1][2]}</p>"  # the first page only
    return f"<html><body>{shown}<script>var FB_PUBLIC_LOAD_DATA_ = {json.dumps(data)};</script></body></html>"


def test_a_form_with_a_new_name_is_still_the_form():
    c = cfg()
    renamed = with_words(first="Apply now.", second="Apply now.", name="Spring 2027 sign-up")
    assert c.credit_page_marker.lower() not in renamed.lower()
    assert notice.classify(renamed, c.credit_page_marker, c.credit_closed_notice) == "changed"
    assert notice.classify(with_words(name="Spring 2027 sign-up"), c.credit_page_marker, c.credit_closed_notice) == "closed"


def test_passages_with_the_notice_that_read_differently_are_reported_once(tmp_path):
    state = State(tmp_path)
    first = notice.check(state, cfg(), dt(2026, 12, 22, 14), fetch=lambda url: with_words())
    assert first["state"] == "closed" and first["reworded"] is None and len(first["passages"]) == 2
    # another part of the form is edited: kept as text, no report
    other = notice.check(state, cfg(), dt(2026, 12, 22, 15), fetch=lambda url: with_words(about="A required form every season."))
    assert other["reworded"] is None and other["content_since"] == "2026-12-22T15:00:00+00:00"
    assert "A required form every season." in (tmp_path / "form.txt").read_text()
    # the sentence stands, but another season is open
    spring = "UPDATE: Credit requests are now closed for the Fall season. Applications for the Spring season are open."
    page = with_words(first=spring, about="A required form every season.")
    told = notice.check(state, cfg(), dt(2026, 12, 22, 16), fetch=lambda url: page)
    assert told["state"] == "closed" and told["new"] is False and told["reworded"] == other["passages"]
    assert notice.sentence_changes(told["reworded"], told["passages"]) == 'New: "Applications for the Spring season are open."'
    again = notice.check(state, cfg(), dt(2026, 12, 22, 17), fetch=lambda url: page)
    assert again["reworded"] is None
    # the notice goes from one of the two places
    one = notice.check(state, cfg(), dt(2026, 12, 22, 18), fetch=lambda url: with_words(first=spring, second="Please apply here."))
    assert one["state"] == "closed" and len(one["reworded"]) == 2
    assert "The notice stands in 1 place(s) of the form instead of 2." in notice.sentence_changes(one["reworded"], one["passages"])


def test_closing_again_is_not_a_rewording(tmp_path):
    state = State(tmp_path)
    notice.check(state, cfg(), dt(2026, 12, 22, 14), fetch=lambda url: with_words())
    assert notice.check(state, cfg(), dt(2026, 12, 23), fetch=lambda url: with_words(first="Open.", second="Open."))["new"] is True
    spring = "Credit requests are now closed for the Spring season."
    back = notice.check(state, cfg(), dt(2027, 2, 1), fetch=lambda url: with_words(first=spring, second=spring))
    assert back["state"] == "closed" and back["new"] is False and back["reworded"] is None


def test_a_page_that_is_not_the_form_for_an_hour_is_reported(tmp_path):
    state, gone = State(tmp_path), "<html>Sorry, the file you have requested does not exist.</html>"
    notice.check(state, cfg(), dt(2026, 12, 22, 14), fetch=lambda url: with_words())
    assert notice.check(state, cfg(), dt(2026, 12, 22, 14, 20), fetch=lambda url: gone)["unreadable"] is False
    assert notice.check(state, cfg(), dt(2026, 12, 22, 15), fetch=lambda url: gone)["unreadable"] is False
    late = notice.check(state, cfg(), dt(2026, 12, 22, 15, 20), fetch=lambda url: 1 / 0)
    assert late["unreadable"] is True and late["since"] == "2026-12-22T14:20:00+00:00"
    assert notice.check(state, cfg(), dt(2026, 12, 22, 15, 40), fetch=lambda url: with_words())["unreadable"] is False


def test_text_of_the_form(tmp_path):
    text = notice.form_text(with_words())
    assert text.startswith(f"FutureEval Participation and Credits Form [{notice.content_digest(with_words())}]\n\nAbout the tournament\n\n## Bot name\n")
    assert "## Do you want to apply for free LLM credits?\nUPDATE: Credit requests are now closed for the Fall season. We plan to reopen.\nOptions: Yes | No\n" in text
    assert "== next page: Credits\nPlease read this.\n\nUPDATE:" in text  # not visible on the first page of the form
    assert "Options: Iterating | Manual review | (other)" in text and "## Just text\nno field\n" in text
    with pytest.raises(ValueError):
        notice.form_text(CLOSED)
    # written when it changes, not in every run
    state = State(tmp_path)
    notice.check(state, cfg(), dt(2026, 12, 22, 14), fetch=lambda url: with_words())
    (tmp_path / "form.txt").touch()
    before = (tmp_path / "form.txt").stat().st_mtime_ns
    notice.check(state, cfg(), dt(2026, 12, 22, 15), fetch=lambda url: with_words())
    assert (tmp_path / "form.txt").stat().st_mtime_ns == before


def test_a_question_that_becomes_required_is_a_difference():
    now = notice.form_fields(form_page())
    was = [dict(f, required=False) if f["entry"] == 1003 else f for f in now]
    assert notice.differences(was, now) == ['question "Describe your bot idea" changed (required)']
