import json
import math

from bot import analyze


def test_binary_and_multiple_choice_probability():
    assert analyze.outcome_probability("binary", 0.8, "yes", {}) == 0.8
    assert math.isclose(analyze.outcome_probability("binary", 0.8, "no", {}), 0.2)
    assert analyze.outcome_probability("binary", 0.8, "annulled", {}) is None
    probs = {"Red": 0.5, "Blue": 0.3, "Green": 0.2}
    assert analyze.outcome_probability("multiple_choice", probs, "blue", {}) == 0.3
    assert analyze.outcome_probability("multiple_choice", probs, "Purple", {}) is None


def test_continuous_mass_linear_scale():
    cdf = [0.1 + 0.8 * i / 10 for i in range(11)]  # 10 buckets, 10% below, 10% above
    scale = {"lower_bound": 0.0, "upper_bound": 100.0, "zero_point": None}
    assert math.isclose(analyze.continuous_mass(cdf, scale, "55", "numeric"), 0.08)
    assert math.isclose(analyze.continuous_mass(cdf, scale, "100", "numeric"), 0.08)  # upper edge: last bucket
    assert math.isclose(analyze.continuous_mass(cdf, scale, "below_lower_bound", "numeric"), 0.1)
    assert math.isclose(analyze.continuous_mass(cdf, scale, "above_upper_bound", "numeric"), 0.1)
    assert math.isclose(analyze.continuous_mass(cdf, scale, "-5", "numeric"), 0.1)
    assert analyze.continuous_mass(cdf, scale, "soon", "numeric") is None


def test_continuous_mass_log_scale_and_dates():
    cdf = [i / 4 for i in range(5)]  # 4 buckets
    # log scale with zero point 0: bucket edges at 1, 10**0.5, 10, 10**1.5, 100
    scale = {"lower_bound": 1.0, "upper_bound": 100.0, "zero_point": 0.0}
    assert math.isclose(analyze.continuous_mass(cdf, scale, "2", "numeric"), 0.25)
    cdf2 = [0.0, 0.7, 0.8, 0.9, 1.0]
    assert math.isclose(analyze.continuous_mass(cdf2, scale, "2", "numeric"), 0.7)
    assert math.isclose(analyze.continuous_mass(cdf2, scale, "50", "numeric"), 0.1)
    date_scale = {"lower_bound": 1_800_000_000.0, "upper_bound": 1_800_000_000.0 + 4 * 86400, "zero_point": None}
    assert math.isclose(analyze.continuous_mass(cdf2, date_scale, "2027-01-15T12:00:00Z", "date"), 0.7)


def test_points_is_log_ratio():
    assert math.isclose(analyze.points(0.8, 0.4), 100 * math.log(2))
    assert math.isclose(analyze.points(0.8, 0.4, "multiple_choice"), 100 * math.log(2))
    assert analyze.points(None, 0.4) is None


def test_points_count_half_on_continuous_questions():
    # Metaculus divides the log score of numeric, discrete and date questions by two
    for qtype in ("numeric", "discrete", "date"):
        assert math.isclose(analyze.points(0.02, 0.01, qtype), 50 * math.log(2))


def test_outcome_interval_is_the_part_of_the_cdf_in_the_outcomes_bucket():
    cdf = [0.1 + 0.8 * i / 10 for i in range(11)]  # 10 buckets, 10% below the range, 10% above
    scale = {"lower_bound": 0.0, "upper_bound": 100.0, "zero_point": None}
    lo, hi = analyze.outcome_interval(cdf, scale, "55", "numeric")
    assert math.isclose(lo, 0.5) and math.isclose(hi, 0.58)
    assert analyze.outcome_interval(cdf, scale, "below_lower_bound", "numeric") == (0.0, 0.1)
    lo, hi = analyze.outcome_interval(cdf, scale, "250", "numeric")
    assert math.isclose(lo, 0.9) and hi == 1.0
    assert analyze.outcome_interval(cdf, scale, "soon", "numeric") is None
    # log scale: 10 is the edge between the second and the third of four buckets
    log_scale = {"lower_bound": 1.0, "upper_bound": 100.0, "zero_point": 0.0}
    assert analyze.outcome_interval([0.0, 0.2, 0.6, 0.9, 1.0], log_scale, "9", "numeric") == (0.2, 0.6)


def test_share_inside_counts_the_part_of_a_bucket_in_a_band():
    assert math.isclose(analyze.share_inside((0.2, 0.6), 0.25, 0.75), 0.35 / 0.4)
    assert analyze.share_inside((0.8, 0.9), 0.25, 0.75) == 0.0
    assert analyze.share_inside((0.3, 0.3), 0.25, 0.75) == 1.0  # an empty bucket counts where it lies
    # a discrete question with 90% on one value: its outcome is no certain hit in the 50% interval
    assert math.isclose(analyze.share_inside((0.05, 0.95), 0.25, 0.75), 0.5 / 0.9)


def test_combine_follows_the_rules_of_the_bot():
    runs = [{"value": 0.9}, {"value": 0.6}, {"value": 0.2}]
    assert analyze.combine({"type": "binary", "method": "median"}, runs) == 0.6
    assert math.isclose(analyze.combine({"type": "binary", "method": "mean"}, runs), (0.9 + 0.6 + 0.2) / 3)
    assert analyze.combine({"type": "binary"}, [{"value": 0.999}]) == 0.99  # bounds of the bot
    assert analyze.combine({"type": "binary"}, []) is None

    detail = {"type": "multiple_choice", "method": "mean", "options": ["Red", "Blue", "Green"]}
    probs = analyze.combine(detail, [{"value": {"Red": 0.7, "Blue": 0.3, "Green": 0.0}},
                                     {"value": {"Red": 0.5, "Blue": 0.5, "Green": 0.0}}])
    assert math.isclose(sum(probs.values()), 1.0)
    assert math.isclose(probs["Green"], 0.005)  # floor per option
    assert math.isclose(probs["Red"] / probs["Blue"], 0.6 / 0.4)

    closed = {"type": "numeric", "scale": {"open_lower_bound": False, "open_upper_bound": True}}
    cdf = analyze.combine(closed, [{"cdf": [0.001, 0.2, 0.9]}, {"cdf": [0.003, 0.4, 0.7]}])
    assert cdf[0] == 0.0 and math.isclose(cdf[1], 0.3) and math.isclose(cdf[2], 0.8)
    assert analyze.combine(closed, [{"cdf": [0.0, 1.0]}, {"cdf": [0.0, 0.5, 1.0]}]) is None  # different sizes


def _write(root, qid, record, detail):
    (root / "questions").mkdir(exist_ok=True)
    (root / "details").mkdir(exist_ok=True)
    record = {"question_id": qid, "status": "forecasted", "resolved": True, "tournament": "minibench",
              "tier": "T1-lean", "cost_usd": 0.2, "url": f"https://example.org/{qid}", **record}
    (root / "questions" / f"{qid}.json").write_text(json.dumps(record))
    if detail is not None:
        (root / "details" / f"{qid}.json").write_text(json.dumps(detail))


def test_report_runs_on_a_small_state(tmp_path):
    _write(tmp_path, 1, {"resolution": "yes", "scores": {"spot_peer_score": 12.0}, "type": "binary"},
           {"type": "binary", "final": 0.7, "final_raw": 0.7,
            "runs": [{"model": "a", "ok": True, "value": 0.9, "usd": 0.05},
                     {"model": "b", "ok": True, "value": 0.5, "usd": 0.02},
                     {"model": "b", "ok": False, "value": None, "usd": 0.02}]})
    _write(tmp_path, 2, {"resolution": "no", "scores": {"spot_peer_score": -30.0}, "type": "binary"},
           {"type": "binary", "final": 0.99, "final_raw": 0.997,
            "runs": [{"model": "a", "ok": True, "value": 0.997, "usd": 0.05},
                     {"model": "b", "ok": True, "value": 0.9, "usd": 0.02}]})
    _write(tmp_path, 3, {"resolution": "Blue", "scores": {"spot_peer_score": 5.0}, "type": "multiple_choice"},
           {"type": "multiple_choice", "final": {"Red": 0.6, "Blue": 0.4}, "final_raw": {"Red": 0.6, "Blue": 0.4},
            "runs": [{"model": "a", "ok": True, "value": {"Red": 0.5, "Blue": 0.5}, "usd": 0.05}]})
    cdf = [0.0, 0.2, 0.5, 0.9, 1.0]
    _write(tmp_path, 4, {"resolution": "30", "scores": {"spot_peer_score": 8.0}, "type": "numeric"},
           {"type": "numeric", "final": cdf, "final_raw": None,
            "scale": {"lower_bound": 0.0, "upper_bound": 100.0, "zero_point": None},
            "runs": [{"model": "a", "ok": True, "value": {"50": 50}, "cdf": [0.0, 0.1, 0.6, 0.9, 1.0], "usd": 0.05}]})
    _write(tmp_path, 5, {"resolution": "annulled", "type": "binary"}, {"type": "binary", "final": 0.5, "runs": []})
    _write(tmp_path, 6, {"status": "missed", "resolved": False, "type": "binary"}, None)

    report = analyze.build_report(analyze.load_state(tmp_path))
    assert "Questions usable for the comparisons below (resolved, details published): 4" in report
    assert "Fewer than 30 questions" in report
    assert "| minibench | 5 | 1 | 4 | -5.0 |" in report
    # model a on question 1: 100 * (ln 0.9 - ln 0.7); model b only counts its successful run
    assert "a minus b" in report
    assert "bounds 5.0% to 95.0%" in report
    # question 2 resolved No at 99%: narrower bounds would have helped
    line = next(l for l in report.splitlines() if l.startswith("| bounds 5.0% to 95.0%"))
    assert "+" in line
    assert "| -30.0 | binary |" in report


def test_tier_table_leaves_out_the_testing_area(tmp_path):
    _write(tmp_path, 1, {"type": "binary", "resolved": False}, None)
    _write(tmp_path, 2, {"type": "binary", "resolved": False, "tournament": "test", "cost_usd": 0.6}, None)
    report = analyze.build_report(analyze.load_state(tmp_path))
    assert "| T1-lean | 1 | $0.200 | 0 | - |" in report
    only_test = analyze.build_report(analyze.load_state(tmp_path), tournament="test")
    assert "| T1-lean | 1 | $0.600 | 0 | - |" in only_test


def test_main_reports_missing_directory(tmp_path, capsys):
    assert analyze.main([str(tmp_path)]) == 2


def _line(report, start):
    return next(l for l in report.splitlines() if l.startswith(start))


def test_lineups_show_what_a_part_of_the_runs_would_have_scored(tmp_path):
    # binary, resolved Yes: submitted the median of 0.9, 0.8 (model a) and 0.5 (model b) = 0.8
    _write(tmp_path, 1, {"resolution": "yes", "scores": {"spot_peer_score": 10.0}, "type": "binary"},
           {"type": "binary", "method": "median", "final": 0.8, "final_raw": 0.8,
            "runs": [{"model": "claude-a", "ok": True, "value": 0.9, "usd": 0.05},
                     {"model": "claude-a", "ok": True, "value": 0.8, "usd": 0.05},
                     {"model": "claude-b", "ok": True, "value": 0.5, "usd": 0.02}]})
    # numeric, resolved in the second of two buckets: model a puts 0.5 there, model b 0.3, the mixture 0.4
    scale = {"lower_bound": 0.0, "upper_bound": 10.0, "zero_point": None,
             "open_lower_bound": False, "open_upper_bound": False}
    _write(tmp_path, 2, {"resolution": "7", "scores": {"spot_peer_score": 4.0}, "type": "numeric"},
           {"type": "numeric", "method": "mixture", "final": [0.0, 0.6, 1.0], "final_raw": None, "scale": scale,
            "runs": [{"model": "claude-a", "ok": True, "value": {"50": 5}, "cdf": [0.0, 0.5, 1.0], "usd": 0.05},
                     {"model": "claude-b", "ok": True, "value": {"50": 4}, "cdf": [0.0, 0.7, 1.0], "usd": 0.02}]})
    # a submitted forecast that the rules do not reproduce from the runs is left out
    _write(tmp_path, 3, {"resolution": "no", "scores": {"spot_peer_score": 1.0}, "type": "binary"},
           {"type": "binary", "method": "median", "final": 0.3, "final_raw": 0.3,
            "runs": [{"model": "claude-a", "ok": True, "value": 0.6, "usd": 0.05},
                     {"model": "claude-b", "ok": True, "value": 0.5, "usd": 0.02}]})

    report = analyze.build_report(analyze.load_state(tmp_path))
    assert "Left out: 1 question(s) whose submitted forecast these rules do not reproduce." in report
    assert "Questions forecast by a, b (n=2), using all runs of the models named:" in report

    only_a_binary = 100 * math.log(0.85 / 0.8)  # median of 0.9 and 0.8
    only_a_numeric = 50 * math.log(0.5 / 0.4)  # continuous questions count half
    cells = [c.strip() for c in _line(report, "| a |").split("|")]
    assert cells[2].startswith(f"{(only_a_binary + only_a_numeric) / 2:+.2f}") and "(n=2)" in cells[2]
    assert cells[3].startswith(f"{only_a_binary:+.2f}")
    assert cells[5].startswith(f"{only_a_numeric:+.2f}")
    cells = [c.strip() for c in _line(report, "| b |").split("|")]
    assert cells[3].startswith(f"{100 * math.log(0.5 / 0.8):+.2f}")
    assert cells[5].startswith(f"{50 * math.log(0.3 / 0.4):+.2f}")

    # fewer runs of the same model: one run of a is the average of its two runs taken alone
    one_run = (100 * math.log(0.9 / 0.8) + 100 * math.log(0.8 / 0.8)) / 2
    assert [c.strip() for c in _line(report, "| a: 1 run |").split("|")][2].startswith(f"{one_run:+.2f}")
    assert [c.strip() for c in _line(report, "| a: 2 runs |").split("|")][2].startswith(f"{only_a_binary:+.2f}")

    # the model table uses the same scale: model b on the numeric question
    row = [c.strip() for c in _line(report, "| claude-b |").split("|")]
    assert row[5].startswith(f"{50 * math.log(0.3 / 0.4):+.2f}")


def test_calibration_of_continuous_questions(tmp_path):
    scale = {"lower_bound": 0.0, "upper_bound": 10.0, "zero_point": None,
             "open_lower_bound": False, "open_upper_bound": False}
    cdf = [i / 100 for i in range(101)]  # flat over 100 narrow buckets: outcome x sits at height x / 10
    for qid, outcome in enumerate(["0.25", "3.05", "4.05", "6.05", "9.85"], start=1):
        _write(tmp_path, qid, {"resolution": outcome, "scores": {"spot_peer_score": 1.0}, "type": "numeric"},
               {"type": "numeric", "method": "mixture", "final": cdf, "final_raw": None, "scale": scale,
                "runs": [{"model": "claude-a", "ok": True, "value": {"50": 5}, "cdf": cdf, "usd": 0.05}]})
    report = analyze.build_report(analyze.load_state(tmp_path))
    assert "| submitted forecast | 5 | 60% | 60% | 20% | 20% | 60% |" in report
    assert "| submitted forecast, numeric and date only | 5 | 60% | 60% | 20% | 20% | 60% |" in report
    assert "| single runs of a | 5 | 60% | 60% | 20% | 20% | 60% |" in report


def test_calibration_counts_a_discrete_outcome_by_the_share_of_its_bucket(tmp_path):
    # three possible values with 5%, 90% and 5%: the middle one happened
    scale = {"lower_bound": -0.5, "upper_bound": 2.5, "zero_point": None,
             "open_lower_bound": False, "open_upper_bound": False}
    cdf = [0.0, 0.05, 0.95, 1.0]
    _write(tmp_path, 1, {"resolution": "1", "scores": {"spot_peer_score": 1.0}, "type": "discrete"},
           {"type": "discrete", "method": "mixture", "final": cdf, "final_raw": None, "scale": scale,
            "runs": [{"model": "claude-a", "ok": True, "value": {"50": 1}, "cdf": cdf, "usd": 0.05}]})
    report = analyze.build_report(analyze.load_state(tmp_path))
    # 0.5 of the bucket's 0.9 lies in the central 50% interval, all of it in the central 90%
    assert "| submitted forecast, discrete only | 1 | 56% | 100% | 0% | 0% | 50% |" in report


def test_calibration_section_without_continuous_questions(tmp_path):
    _write(tmp_path, 1, {"resolution": "yes", "scores": {"spot_peer_score": 12.0}, "type": "binary"},
           {"type": "binary", "final": 0.7, "final_raw": 0.7, "runs": [{"model": "a", "ok": True, "value": 0.7}]})
    report = analyze.build_report(analyze.load_state(tmp_path))
    assert "No resolved numeric, discrete or date questions yet." in report
    assert "No question was forecast by more than one model." in report


def test_research_pages_section_counts_reports_and_recorded_fetches():
    def rec(qid, report, fetched, fetches=None, fresh=None, criteria="See https://data.example.org/latest."):
        research = {"report": report, "fetched": fetched}
        if fetches is not None:
            research["fetches"] = fetches
        if fresh is not None:
            research["fresh_pages"] = fresh
        return {"question_id": qid, "tournament": "minibench", "status": "forecasted", "tier": "T2-single",
                "last_attempt": "2026-12-28T12:00:00+00:00",
                "_detail": {"question": {"resolution_criteria": criteria, "fine_print": ""}, "research": research}}

    records = [
        rec(1, "The fetch returned a stale October copy.", ["https://data.example.org/latest"]),
        rec(2, "All good.", ["https://other.example.org/"]),
        rec(3, "I could not open the archive.", ["https://data.example.org/latest", "https://data.example.org/made-up"],
            fetches=[{"url": "https://data.example.org/latest", "ok": True, "chars": 24000, "media_type": "text/plain",
                      "retrieved_at": "2026-12-28T12:00:30Z"},
                     {"url": "https://data.example.org/made-up", "ok": False, "error": "url_not_in_prior_context"}],
            fresh=True),
        rec(4, "Fine.", ["https://news.example.org/a"],
            fetches=[{"url": "https://news.example.org/a", "ok": True, "chars": 23900, "media_type": "text/plain",
                      "retrieved_at": "2026-12-25T12:00:00Z"}], fresh=True),
        {"question_id": 5, "tournament": "test", "_detail": {"research": {"report": "stale", "fetched": []}}},
    ]
    text = "\n".join(analyze._research_pages(records))
    assert "| a page was an old copy | 1 (50%) | 0 (0%) |" in text
    assert "| a page could not be opened or read | 0 (0%) | 1 (50%) |" in text
    assert "| pages from the provider's cache | 2 | 2 | 1 (50%) | not recorded |" in text
    assert "| pages read fresh | 2 | 2 | 1 (50%) | 1 of 2 with recorded fetches |" in text
    assert "| page returned | 2 | 67% |" in text and "| error: url_not_in_prior_context | 1 | 33% |" in text
    # 6,000 tokens are about 24,000 characters of prose and about 8,400 of figures
    assert "median 23,950, largest 24,000 (n=2)" in text
    assert "at least 2 pages (100%, as long as prose at the limit), at most 2 (100%, as long as figures at the limit)" in text
    assert "50% older than an hour, 50% older than a day (n=2)" in text
    assert analyze.named_sources({"question": {"resolution_criteria": "per [NASA](https://nasa.gov/blog/). See https://www.metaculus.com/faq/"}}) == ["https://nasa.gov/blog/"]
    assert "No published research reports yet." in "\n".join(analyze._research_pages([]))


def test_report_sentences_count_only_when_they_speak_of_a_page():
    says = analyze.report_says
    cut, refused, old = "a page was cut off", "an address was refused", "a page was an old copy"
    # what the research says about its own reading
    assert says("The fetch was truncated, so I could not count the rows.", cut)
    assert says("The remainder of the official roster page was cut off.", cut)
    assert says("The fetch tool refused the URL.", refused)
    assert says("I could not load it (fetch not permitted).", refused)
    assert says("The fetch tool only opens URLs that have already appeared in results.", refused)
    assert says("The page returned was a cached copy of October.", old)
    # the same words about the world, not about a page
    assert not says("The size was cut from 1,000 to 800 by reducing the offer.", cut)
    assert not says("Boston is built to cut off the paint.", cut)
    assert not says("A meeting in October was cut short.", cut)
    assert not says("Both members refused to sign the letter.", refused)
    assert not says("Refusals do not count.", refused)
    assert not says("The poll is stale by now.", old)
    # words inside an address are not the report's words
    assert not says("One source: https://example.org/the-market-refused-to-pay-page.", refused)
    assert not says("Argentina refusing to join (https://example.org/news/page).", refused)
    # the fourth label needs no second word
    assert says("I could not open the archive.", "a page could not be opened or read")
