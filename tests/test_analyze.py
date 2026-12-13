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
    assert analyze.points(None, 0.4) is None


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
