# How the bot forecasts

This is the description of the bot for the tournament's winner verification. It is
kept current; significant changes are dated in [CHANGELOG.md](CHANGELOG.md).

## Pipeline, per question

1. **Read the question** through the Metaculus API: text, resolution criteria, fine
   print, bounds and type.
2. **Research.** One model call with web search and page fetching. The model is asked
   for the current state (opening the resolution source named in the question first),
   scheduled events before resolution, history and base rates, forecasts of others
   (prediction markets, odds, official forecasts), and details of the resolution
   criteria that are easy to misread. It reports dated facts with sources and does
   not forecast.
3. **Forecast.** Several independent model calls receive the question and the research
   report. Each writes a short analysis (time left, status quo, base rate, cases for
   each outcome) and a final answer: a probability (binary), a probability per option
   (multiple choice), or 13 percentiles from the 1st to the 99th (numeric, discrete,
   date). Models of different strength are mixed.
4. **Parse.** The final answer is read from the text by fixed patterns. If that fails,
   a small model extracts it into a JSON schema. A run without a clear final answer is
   discarded; it is never replaced by a default value. The same holds for a percentile
   list that contradicts itself, lies far beyond a closed bound, or has its median more
   than ten range-widths outside the question's range (a sign of an answer in the wrong
   unit). Beyond an open bound a forecast may reach as far as the model states.
5. **Aggregate.** Binary: median of the runs, then limited to the range in
   `config.toml`. Multiple choice: mean per option, a small floor per option,
   renormalised. Numeric, discrete and date: each run's percentiles are turned into a
   cumulative distribution with the `forecasting-tools` package, and the distributions
   are averaged point by point (a mixture), so disagreement between runs widens the
   forecast.
6. **Check.** The result is validated against the Metaculus API rules before
   submission. If no run succeeded or the check fails, nothing is submitted, the
   question is retried in the next run (every 20 minutes), and an alarm is raised if
   it keeps failing.
7. **Submit** the forecast and a private comment with the combined forecast, every
   individual forecast, the reasoning of the run closest to the combined forecast and
   the research report.

## Budget brake

The bot has a fixed monthly budget. Before each question it derives an allowance from
the remaining budget, the expected number of further questions until the budget
renews (a tournament whose questions end earlier is counted only until then), and the
relative value of the tournament, and picks the richest configuration that fits. Configurations differ in the research model and depth and in the number
and strength of the forecasting models. See `bot/budget.py` and `config.toml`.

## Models and tools

Anthropic models through the Anthropic API (model IDs in `config.toml`), with the
API's web search and web fetch tools for research. No other data sources.

## Operation

GitHub Actions, every 20 minutes, fully automatic. No human sees or edits a forecast
before it is submitted. Each question is forecast once; the bot does not revisit a
question after submitting.
