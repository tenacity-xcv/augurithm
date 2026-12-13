# Changelog

Significant changes to how the bot forecasts, newest first. Dates are UTC.

## 2026-12-13: budget brake knows when the season's questions end; operation

- Budget brake: no further questions of the Fall tournament are expected after
  2026-12-20 (`questions_until` in `config.toml`). The season's announcement says that
  questions stop opening "a few weeks before January 1, 2027"; until now the brake
  expected them until the budget renews on 2027-01-09 and held back money for questions
  that will not come. Effect: richer configurations for the questions that do come,
  mainly in the MiniBench round that starts on 2026-12-28. The day is an estimate and
  is checked every week against the arrivals. Nothing else about how a forecast is made
  has changed.
- Budget brake: questions of the testing area no longer count for the cost estimates
  of the configurations. Their records add up the costs of every test run, which made
  the two cheaper regular configurations look more expensive than they are.
- Operation: the score check now finds resolved questions. The list of posts marks a
  tournament question as resolved without giving its resolution, and a MiniBench round
  moves to a tournament of its own when it is over; the check therefore looks up the
  bot's forecasts across all tournaments and reads each resolved question on its own.
- Operation: a link of the temporary trigger checks that its successor and the
  forecasting run really started and leaves only when a successor is waiting (on
  2026-12-07 GitHub accepted both starts and then failed the runs at startup; nothing
  ran for 160 minutes, no question was missed).

## 2026-12-06: operation only, no change to how the bot forecasts

- Cost estimates of the configurations (priors of the budget brake) follow the real
  costs on tournament questions: T3 0.85 USD (2026-12-02), T4 2.00 USD.
- The temporary trigger starts its successor before it waits, and the watchdog restarts
  it whenever its chain broke.

## 2026-11-29: first version (live since 2026-11-29 23:20 UTC)

- Pipeline: web research, several independent forecasts from models of different
  strength, median (binary), mean (multiple choice), mixture of distributions
  (numeric, discrete, date). Details in `BOT_DESCRIPTION.md`.
- Budget brake with five configurations ("tiers") from minimal to maximal.
- Probabilities limited to 1%–99% (same as the Metaculus template bot).
- Research covers current state, upcoming events, base rates and market expectations with
  separate searches; the strongest models forecast at the deepest reasoning level.
- Numeric and date questions: a tail that reaches far beyond an open bound, or a forecast
  that lies entirely beyond it, is kept (the template library discards such runs). Values
  far beyond a closed bound, or a median more than ten range-widths outside the range,
  still discard the run.
- Prompt version `2026-11-29.3`.
