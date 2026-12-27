# Forecasting bot for the Metaculus bot tournaments

An autonomous bot that forecasts every new question in the Metaculus FutureEval bot
tournament and in MiniBench. It runs on GitHub Actions on a schedule, without a human
in the loop, and keeps its spending inside a fixed monthly budget.

How the bot forecasts is described in [BOT_DESCRIPTION.md](BOT_DESCRIPTION.md).
Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## What runs when

| Workflow | When | What it does |
|---|---|---|
| `forecast.yaml` | by schedule every 10 minutes, and about every 20 minutes through `bridge.yaml` | Finds open tournament questions without a forecast, forecasts them, posts a private comment with the reasoning, updates the ledger |
| `watchdog.yaml` | every 30 minutes | Starts a forecasting run if the last one is more than 30 minutes old, restarts the bridge if its chain broke, re-enables the schedules if GitHub switched them off, raises an alarm if nothing ran for 90 minutes while the bot is live |
| `bridge.yaml` | by hand or by the watchdog, then by itself | Temporary: starts `forecast.yaml` about every 20 minutes while GitHub drops most scheduled runs of this repository. Each link first starts its successor, which waits until the link has finished, so a lost runner does not break the chain. While it waits, a link checks every two minutes that its successor and the forecasting run really started (GitHub can accept a start and still fail the run), starts them again if not, and leaves only when a successor is waiting; until then it keeps starting forecasting runs itself, for up to two and a half hours. Ends by itself once the schedule works, or at the deadline in `.github/bridge-until` (with an alarm); a past time in that file stops it |
| `manual.yaml` | by hand | Tests in the bot testing area, dry runs on single questions or on built-in practice questions, housekeeping. The command `check` tests the secrets, the models and the web tools and reports whether the score check finds the resolved questions (`check --pages URL ...` only opens the given pages, with and without the provider's cache, and reports how old each copy was); `standing` reads the leaderboards; `form` records the questions of the participation form (see the alarm about credit applications below); `news` reads what Metaculus writes about the next season and about credits, and `news --read ID` prints one of its notebooks in full; `texts` adds the question's own text to the published details of closed questions that lack it |

Questions are open for about three hours, so a run every 20 minutes leaves room for
delays. An idle run takes about a minute and costs nothing.

## Where to look

- **Status**: [`STATUS.md` on the `state` branch](../../blob/state/STATUS.md): budget,
  number of forecasts, scores, open alarms.
- **Problems**: [issues with the label `bot-alarm`](../../issues?q=is%3Aissue+label%3Abot-alarm).
  Every problem that needs a human opens an issue and mentions the repository owner.
- **Runs**: the [Actions tab](../../actions).

## How to stop and start

- **Master switch**: `live` in [`config.toml`](config.toml). While it is `false` the
  scheduled workflow runs but does nothing. Tests in the bot testing area work either way.
- **Pause without a commit**: set the repository variable `BOT_PAUSED` to `true`
  (Settings → Secrets and variables → Actions → Variables). Remove it to resume.
- **Stop completely**: Actions → *Forecast on new tournament questions* → `…` →
  *Disable workflow*. Also disable *Watchdog*, otherwise it switches forecasting back
  on within half an hour.
- **Start again**: undo the above. Questions that closed in the meantime are lost,
  open ones are picked up.

## Settings

Everything tunable is in [`config.toml`](config.toml). The monthly budget is the
single value `monthly_budget_usd`; the repository variable `MONTHLY_BUDGET_USD`
overrides it without a commit. The provider may also cap the spend per calendar month
in its console: that limit goes into `calendar_month_limit_usd` (repository variable
`CALENDAR_MONTH_LIMIT_USD`), so that the budget brake plans for it as well. If the provider's billing page shows a different
amount spent than the bot's ledger, book the difference with the manual workflow
(command `adjust`, arguments `--usd 3.20 --note reason`).

Secrets (Settings → Secrets and variables → Actions → Secrets):

| Name | Purpose |
|---|---|
| `METACULUS_TOKEN` | API token of the bot account on Metaculus |
| `ANTHROPIC_API_KEY` | API key for the models |

The keys exist only as repository secrets. They are never written to logs, commits
or the state branch.

## The budget brake

Before each question the bot computes what is left of the monthly budget, how many
more questions it expects until the budget renews, and how much a question of this
tournament is worth relative to the others. From that it derives an allowance and
picks the richest configuration ("tier": which models, how many independent
forecasts, how much research) whose real average cost fits the allowance. No question
gets less than the standard configuration (`floor_tier`) while the budget can pay it
for every question still expected. Two periods limit the spending, the billing cycle
of the credit and the provider's limit per calendar month; each is planned on its own,
and a question gets the cheaper of the two configurations. A question that is about to
close (`rush_minutes_before_close`) gets the second configuration at most. Real costs
come from the ledger, so the plan corrects itself. If the budget of the billing cycle
is used up, the bot stops forecasting and raises an alarm; it never continues on
credit.

The configured limit of the calendar month (`calendar_month_limit_usd`) paces the
spending; the provider enforces the limit itself. When the ledger reaches the
configured value, the bot goes on with the cheapest configuration (the ledger counts a
few per cent more than the provider). Once the provider has refused a request, the
billing cycle alone sets the configuration for the rest of that month, or until the
configured value is raised: refused requests cost nothing, and the bot carries on by
itself as soon as the provider accepts requests again. If the provider accepts spend
well beyond the configured value, that value is out of date and is ignored.

## If something goes wrong

| Alarm | Meaning | What to do |
|---|---|---|
| *scheduled runs keep failing* | Three runs in a row crashed (about an hour) | Open the linked run, read the failing step. A failed self-test means the last code change is broken: revert it |
| *Metaculus rejects the bot's token* | Invalid or revoked Metaculus token | Store a valid token in the secret `METACULUS_TOKEN` |
| *forecasting workflow is not running* | Nothing started a run for 90 minutes | The watchdog already re-enabled the schedule and started a run. If the alarm stays, check the Actions tab for a GitHub outage or disabled Actions |
| *questions closed without a forecast* | A question was missed | See `questions/<id>.json` on the `state` branch, field `last_error` |
| *questions that keep failing* | The same question failed five times | Same file; usually an unusual question format |
| *question type the bot cannot forecast* | A new question type appeared | Needs a code change |
| *the model API refuses requests (credit or spend limit)* | The provider's credit ran out before the ledger expected it, or a spend limit of the account was reached; the issue quotes the provider's message | Credit: raise `cost_safety_factor` in `config.toml`; forecasting resumes when the credit renews. Limit: raise it at the provider and set `calendar_month_limit_usd` in `config.toml` to the provider's value, or wait until it resets (the provider's message names the day). The bot keeps trying and resumes by itself |
| *monthly budget used up* | The ledger reached the budget | Wait for the next cycle or raise the budget |
| *the model API rejects the key* | Invalid or revoked API key | Store a valid key in the secret `ANTHROPIC_API_KEY` |
| *applications for free LLM credits may be open* | The tournament's participation form no longer says that credit requests are closed (the bot reads the page in every run, about every 20 minutes, see `[credits]` in `config.toml`). The issue quotes what the form says instead and whether its questions are still the ones last recorded with the command `form`. Raised when the notice goes, and again when the form changes while the notice stays away | Open the form and apply; a person has to send it. Applications are served in order of arrival |
| *the form says something new about free LLM credits* | The form still says that credit requests are closed, but the passages around that sentence read differently: applications may be open for another season. The issue names the new and the missing sentences; the whole text of the form is in `form.txt` on the `state` branch, and the history of that file shows every rewording. Closes after a day | Read what is new; if applications are open, open the form and apply |
| *Metaculus has news about free LLM credits* | A new entry on the tournament's news page, its resources page or the page of the next tournament says something about credits that was not there before. The issue quotes it. The bot reads these pages in every run (`news_series`, `resources_notebook` and `next_tournament` under `[credits]` in `config.toml`); everything it read is in `news.txt` on the `state` branch. Closes after a day | Read what is new; if applications are open, open the form and apply. Once the next season has started, enter the one after it as `next_tournament` |
| *the form for free LLM credits cannot be read* | The address in `config.toml` has not shown the form for an hour | Look on the tournament's pages for a new form and set `form_url` under `[credits]` |

An alarm closes itself when the problem no longer occurs.

## Development

```bash
uv sync
uv run python -m pytest -q            # unit tests, no network
uv run python -m bot.run selftest     # the whole pipeline on synthetic questions, no network
uv run python -m bot.analyze state    # report on resolved questions (needs a checkout of the state branch in ./state)
BOT_STATE_DIR=state uv run python -m bot.bench export --out bench   # closed questions without an outcome, as the models are shown them
BOT_STATE_DIR=state uv run python -m bot.bench replay --out replay  # resolved questions with the stored research, to forecast again
BOT_STATE_DIR=state uv run python -m bot.bench score --dir replay   # what such answers would have scored next to the stored runs
```

Rules that matter when changing the bot (tournament rules):

- No human in the loop: forecasts and comments are made by the bot through the API.
- Do not look at open or upcoming tournament questions and then change the bot, and
  do not re-run the bot on a question because its forecast looks wrong.
- Test only in the bot testing area, on closed questions, or on main-site questions.
  The command `probe` uses built-in practice questions that are not on Metaculus; it
  submits nothing and exists to check costs and the reading of real model answers.
- Record every significant change in `CHANGELOG.md`.

While a question is open, nothing about the bot's forecast for it appears in this
repository or in the logs. Details are stored encrypted and published on the `state`
branch after the question has closed.
