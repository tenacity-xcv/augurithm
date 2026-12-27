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
   not forecast. Pages are fetched as they are at that moment, not from the API's
   cache (since 2026-12-27; before that a fetched page could be weeks old).
3. **Forecast.** The strongest model (`claude-fable-5-2`) receives the question and the
   research report. It writes a short analysis (time left, status quo, base rate, cases
   for each outcome) and a final answer: a probability (binary), a probability per
   option (multiple choice), or 13 percentiles from the 1st to the 99th (numeric,
   discrete, date). Normally it forecasts once. With a large budget surplus it forecasts three times
   independently, after deeper research by a stronger research model. Two cheaper
   configurations use smaller models instead, after lighter research: one forecast of
   `claude-sonnet-5-5`, or two forecasts of it combined with one of `claude-opus-5-5`.
   They are used when the budget does not cover the standard configuration for every
   question still expected, and for a question that closes in less than 25 minutes
   when the bot gets to it (see "Budget brake"). (Until 2026-12-20 the standard and the
   richer configurations combined runs of models of different strength.)
4. **Parse.** The final answer is read from the text by fixed patterns. If that fails,
   a small model extracts it into a JSON schema. A run without a clear final answer is
   discarded; it is never replaced by a default value. The same holds for a percentile
   list that contradicts itself, lies far beyond a closed bound, or has its median more
   than ten range-widths outside the question's range (a sign of an answer in the wrong
   unit). Beyond an open bound a forecast may reach as far as the model states. If
   every run of a question is discarded, one run of another model is tried.
5. **Aggregate.** Binary: median of the runs, then limited to the range in
   `config.toml`. Multiple choice: mean per option, a small floor per option,
   renormalised. Numeric, discrete and date: each run's percentiles are turned into a
   cumulative distribution with the `forecasting-tools` package, and the distributions
   are averaged point by point (a mixture), so disagreement between runs widens the
   forecast. A single run passes through the same steps and is the forecast.
6. **Check.** The result is validated against the Metaculus API rules before
   submission. If no run succeeded or the check fails, nothing is submitted, the
   question is retried in the next run (every 20 minutes), and an alarm is raised if
   it keeps failing.
7. **Submit** the forecast and a private comment with the forecast, every individual
   run, the reasoning (of the run closest to the combined forecast if there are
   several) and the research report.

## Budget brake

The bot has a fixed monthly budget. Before each question it derives an allowance from
the remaining budget, the expected number of further questions until the budget
renews (a tournament whose questions end earlier is counted only until then), and the
relative value of the tournament, and picks the richest configuration that fits. It
does this for the billing cycle of its credit and for the provider's spend limit per
calendar month, and takes the cheaper of the two configurations. No question gets less
than the standard configuration (research, then one forecast of the strongest model)
while the budget can pay that configuration for every question still expected. The
exception is a question that closes in less than 25 minutes when the bot gets to it:
it gets the second-cheapest configuration at most, because the richer ones can take
several minutes. Configurations differ in the research model and depth and in the
number of forecasts; the two cheapest also use smaller forecasting models.

The configured limit of the calendar month paces the spending; the provider enforces
its limit itself. When the bot's ledger reaches the configured value, the bot goes on
with the cheapest configuration. Once the provider has refused a request, the billing
cycle alone sets the configuration for the rest of that month, or until the configured
value is raised; a refused request costs nothing and does not count as an attempt, so
the bot carries on by itself as soon as requests are accepted again. See
`bot/budget.py` and `config.toml`.

## Models and tools

Anthropic models through the Anthropic API (model IDs in `config.toml`), with the
API's web search and web fetch tools for research. No other data sources.

## Operation

GitHub Actions, every 20 minutes, fully automatic. No human sees or edits a forecast
before it is submitted. Each question is forecast once; the bot does not revisit a
question after submitting.
