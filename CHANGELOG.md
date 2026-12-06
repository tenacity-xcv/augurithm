# Changelog

Significant changes to how the bot forecasts, newest first. Dates are UTC.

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
