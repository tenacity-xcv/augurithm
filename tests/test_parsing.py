from datetime import datetime, timezone

import pytest

from bot import parsing


# ------------------------------------------------------------------------------ binary
@pytest.mark.parametrize(
    "text,expected",
    [
        ("analysis...\nProbability: 37%", 0.37),
        ("**Probability: 12.5%**", 0.125),
        ("Probability: 3 %", 0.03),
        ("probability = 80%", 0.80),
        ("Earlier I thought Probability: 60%.\nAfter review:\nProbability: 41%", 0.41),
        ("Probability: 0%", 0.001),
        ("Probability: 100%", 0.999),
        ("Probability: 0.4%", 0.004),
        ("Probability: 99,5%", 0.995),
    ],
)
def test_binary_ok(text, expected):
    assert parsing.parse_binary(text) == pytest.approx(expected)


@pytest.mark.parametrize(
    "text",
    ["", "I think it is likely.", "Probability: high", "Probability: 250%", "The base rate is 30% but who knows"],
)
def test_binary_missing(text):
    assert parsing.parse_binary(text) is None


# ----------------------------------------------------------------------------- numeric
FULL = """Some analysis mentioning Percentile 50: 999 as a draft.

Percentile 1: 10
Percentile 5: 12.5
Percentile 10: 14
Percentile 20: 16
Percentile 30: 18
Percentile 40: 19
Percentile 50: 20
Percentile 60: 21
Percentile 70: 23
Percentile 80: 25
Percentile 90: 28
Percentile 95: 31
Percentile 99: 40
"""


def test_percentiles_last_block_wins():
    values, repaired = parsing.parse_percentiles(FULL)
    assert not repaired
    assert len(values) == 13
    assert values[50] == 20
    assert values[1] == 10 and values[99] == 40


def test_percentiles_formats():
    text = "\n".join(
        [
            "- Percentile 5: 1,250",
            "- **Percentile 25**: 1,500.5",
            "* Percentile 50: $2,000",
            "Percentile 75: 2500 USD",
            "Percentile 95: 3_000",
            "Percentile 99: 4e3",
        ]
    )
    values, repaired = parsing.parse_percentiles(text)
    assert values == {5: 1250, 25: 1500.5, 50: 2000, 75: 2500, 95: 3000, 99: 4000}
    assert not repaired


def test_percentiles_tiny_inversion_is_sorted_and_flagged():
    text = "Percentile 5: 10\nPercentile 25: 20\nPercentile 50: 30.2\nPercentile 75: 30\nPercentile 95: 40"
    values, repaired = parsing.parse_percentiles(text)
    assert repaired
    assert list(values.values()) == [10, 20, 30, 30.2, 40]


def test_percentiles_large_inversion_is_rejected():
    # a sign or digit slip must not be "repaired" into a wild distribution
    text = "Percentile 5: 10\nPercentile 25: 20\nPercentile 50: 30\nPercentile 75: 40\nPercentile 95: -4e3"
    assert parsing.parse_percentiles(text) is None
    assert parsing.monotone([1.0, 2.0, 3.0]) == ([1.0, 2.0, 3.0], False)
    assert parsing.monotone([5.0, 5.0, 5.0, 4.0]) is None


@pytest.mark.parametrize(
    "raw",
    ["12,5", "1 234", "1.234.567", "5-10", "5 to 10", "1.2 x 10^6", "1.2 × 10^6", "3/4", "12,34,567", "about 5", ""],
)
def test_ambiguous_numbers_are_not_guessed(raw):
    assert parsing._parse_plain_number(raw) is None


@pytest.mark.parametrize(
    "raw, expected",
    [("1,234", 1234.0), ("1,234,567.5", 1234567.5), ("-0.25", -0.25), ("−3.5", -3.5), ("$42", 42.0),
     ("42 USD", 42.0), ("7.5%", 7.5), ("**12**", 12.0), ("3_000", 3000.0), ("4e3", 4000.0), ("15 (roughly)", 15.0)],
)
def test_plain_numbers(raw, expected):
    assert parsing._parse_plain_number(raw) == expected


def test_percentiles_negative_and_percent_sign():
    text = "Percentile 5: -2.5%\nPercentile 25: -1%\nPercentile 50: 0.2%\nPercentile 75: 1.1%\nPercentile 95: 3%"
    values, repaired = parsing.parse_percentiles(text)
    assert values == {5: -2.5, 25: -1.0, 50: 0.2, 75: 1.1, 95: 3.0}
    assert not repaired


def test_percentiles_reject_magnitude_words():
    text = "Percentile 5: 1.2 million\nPercentile 25: 1.5 million\nPercentile 50: 2 million\nPercentile 75: 3 million\nPercentile 95: 5 million"
    assert parsing.parse_percentiles(text) is None  # the fallback parser has to resolve the unit


def test_percentiles_too_few():
    assert parsing.parse_percentiles("Percentile 10: 1\nPercentile 90: 2") is None
    assert parsing.parse_percentiles("no numbers here") is None


def test_percentiles_descending_are_rejected():
    text = "Percentile 5: 50\nPercentile 25: 40\nPercentile 50: 30\nPercentile 75: 20\nPercentile 95: 10"
    assert parsing.parse_percentiles(text) is None


def test_date_percentiles():
    text = "\n".join(f"Percentile {p}: 2027-0{m}-15" for p, m in zip([5, 25, 50, 75, 95], [1, 2, 3, 4, 5]))
    values, repaired = parsing.parse_date_percentiles(text)
    assert not repaired
    assert values[5] == datetime(2027, 1, 15, tzinfo=timezone.utc).timestamp()
    assert values[95] == datetime(2027, 5, 15, tzinfo=timezone.utc).timestamp()


def test_date_with_time_and_garbage():
    text = "Percentile 5: 2027-01-15T12:00:00Z\nPercentile 25: 2027-02-01\nPercentile 50: 2027-03-01 (likely)\nPercentile 75: 2027-04-01\nPercentile 95: 2027-06-01"
    values, _ = parsing.parse_date_percentiles(text)
    assert values[5] == datetime(2027, 1, 15, 12, tzinfo=timezone.utc).timestamp()
    assert parsing.parse_date_percentiles("Percentile 5: soon\nPercentile 25: later\nPercentile 50: x\nPercentile 75: y\nPercentile 95: z") is None


# --------------------------------------------------------------------- multiple choice
OPTIONS = ["Up", "Down", "No change (within 3%)"]


def test_mc_plain():
    text = "analysis\nUp: 50%\nDown: 30%\nNo change (within 3%): 20%"
    probs = parsing.parse_multiple_choice(text, OPTIONS)
    assert probs == pytest.approx({"Up": 0.5, "Down": 0.3, "No change (within 3%)": 0.2})


def test_mc_variants():
    text = 'Draft: Up: 90%\n\nFinal:\n- Option "Up": 45\n- **Down**: 35.5%\n- No change (within 3%): 19.5%'
    probs = parsing.parse_multiple_choice(text, OPTIONS)
    assert probs["Up"] == pytest.approx(0.45)
    assert sum(probs.values()) == pytest.approx(1.0)


def test_mc_fractions_and_normalisation():
    probs = parsing.parse_multiple_choice("Up: 0.5\nDown: 0.3\nNo change (within 3%): 0.2", OPTIONS)
    assert probs == pytest.approx({"Up": 0.5, "Down": 0.3, "No change (within 3%)": 0.2})
    probs = parsing.parse_multiple_choice("Up: 52%\nDown: 30%\nNo change (within 3%): 20%", OPTIONS)
    assert sum(probs.values()) == pytest.approx(1.0)


def test_mc_missing_option_or_bad_sum():
    assert parsing.parse_multiple_choice("Up: 50%\nDown: 50%", OPTIONS) is None
    assert parsing.parse_multiple_choice("Up: 50%\nDown: 10%\nNo change (within 3%): 10%", OPTIONS) is None


def test_mc_prefix_options_do_not_collide():
    options = ["Other", "Other party wins", "0", "0-5", "10"]
    text = "Other: 10%\nOther party wins: 20%\n0: 30%\n0-5: 25%\n10: 15%"
    probs = parsing.parse_multiple_choice(text, options)
    assert probs == pytest.approx({"Other": 0.10, "Other party wins": 0.20, "0": 0.30, "0-5": 0.25, "10": 0.15})
