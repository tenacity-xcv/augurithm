# Changelog

Significant changes to how the bot forecasts, newest first. Dates are UTC.

## 2026-12-27: research reads pages as they are now, not the provider's stored copy

- Research (repair): the API's page fetch answers from a cache unless told otherwise, and
  that copy can be weeks old. In 43 of the 228 research reports written up to this day
  (19%), the research model itself said that a page it had opened was an old copy: weather
  outlooks of late October fetched in mid-December, price histories that ended two or
  three weeks earlier, a blog index without its newest posts. Where it noticed, it fell
  back on search snippets; where it did not, it reported old figures as current. The
  fetch now bypasses the cache (`use_cache: false`, tool version `web_fetch_20260309`),
  called by the model directly as before. Searches, the limit of text per page, the
  number of fetches, models, prompts and costs per token are unchanged. Should the API
  turn the request down before running it, the research is repeated at once with the
  first version of the tool instead of failing (a call that breaks after its first step
  has been paid for and is not repeated). Tried on the day of the change with ten pages of the kind
  the questions resolve on, each opened first with the cached fetch and then with the
  fresh one: the cached fetch returned stored copies for eight of them, between three
  hours and thirteen months old (two price histories whose newest rows were one and
  four trading days behind the fresh page, a Telegram feed of early October, a
  standings page stored in October); the fresh fetch returned the page of that minute
  for nine and one old copy. One further address was refused either way. The command
  `check --pages URL ...` (manual run) repeats this comparison for any pages.
- Records (no effect on forecasts): the details of a forecast now say what each page
  fetch returned: the address, success or the error code, the size of the text and when
  the copy was retrieved, and whether the pages were read fresh. `python -m bot.analyze`
  has a new section on this (8): what the reports say about pages they could not use,
  how often the research asked for the page that the resolution criteria name and got
  it, the error codes, the sizes of the pages with a lower and an upper bound for the
  number cut at the limit of text per page (the limit counts tokens: a page of figures
  reaches it at about 8,500 characters, a page of prose at about 24,000), and how old
  the copies were. Up to this day the research asked for exactly the named page on 115
  of the 193 questions that name one; 17 reports (7%) say that a page was cut off and
  14 (6%) that an address was refused, counting only sentences that speak of a page or
  of the fetch (the same words are also said of the news). These are left as they are
  until measured.
- Leaderboards (no effect on forecasts): the record of a tournament now carries what the
  tournament says about its own course (start, last close of a question, number of
  questions), and the status page shows the close of the last question listed next to
  the end of forecasting that the tournament names. The fall season lists 306 questions,
  and its last question closes on 2026-12-30.
- Budget brake (planning): of a MiniBench round the brake now expects, before a budget
  period ends, only what can arrive by then at the pace of a round: a round opens at
  00:00 UTC of its first day and its 60 questions come within about two days
  (`arrival_spread_days = 2`; in the two rounds on record 20 and 31 questions had opened
  after 24 hours, 57 and 56 after 48). One rule covers a round that has not opened yet,
  one that is due and one that is running. Until now a round that had not begun was
  spread evenly over six days from the hour at which the round before had begun (ten
  questions or fewer expected on its first day), and from its first question on the
  whole rest of the round was expected before the period ended. With the credit
  renewing one day into a round, that put the questions of the first day on the
  cheapest configuration while the money kept for the rest of the round expired.
  Replayed with the arrival times of both rounds, three season questions a day and
  20 USD left a week before the renewal: before, 20 and 18 questions on the standard
  configuration, 21 and 31 on the cheapest, about 8 USD unused; now 23 and 19 on the
  standard one, the others on the lean one, none on the cheapest, 4 and 2 USD unused.
  The estimate changes when a period ends within six days of a round's opening: within
  two days the round is counted in part (first on 2027-02-08, then 2027-03-08 and
  2027-05-31); otherwise it is now counted in full where it was counted in part (the
  round of 2026-12-28: 60 questions expected before the calendar month ends instead of
  39; the configurations chosen for that round are the same either way). The settings
  of the round calendar are checked when the configuration is read.

## 2026-12-24: forecasts can be replayed on resolved questions (no effect on forecasts)

- Analysis: `python -m bot.bench replay` writes, for resolved questions, the bot's
  forecasting prompt with the question and the research report stored at the time,
  dated as on the day of the forecast. `python -m bot.bench score` reads one answer per
  question in the bot's answer format and prints what it would have scored next to the
  stored run of the same model, or next to a second answer file (two methods that
  forecast the same closed questions at the same time, judged after resolution). A change that concerns only the forecast (prompt,
  forecasting model, combination of runs) can so be judged at once on questions whose
  outcome is known, without web access and without tournament budget. First use: 22
  resolved questions forecast again by the strongest model from the stored reports
  scored +0.2 ± 3.1 points per question against its stored runs, so a replay stands in
  for a tournament run on average, and a difference of a few points needs on the order
  of a hundred questions or several runs per question.

## 2026-12-23: the bot reads what Metaculus writes about the next season

- Operation (no effect on forecasts): the participation form says whether applications
  for free LLM credits are open, but a new form, a new rule or the date of the next season
  would be published elsewhere. In every run the bot now also reads, through the API, the
  newest entry of the tournament's news page, the tournament's resources page and the page
  of the next tournament, which exists some days before a season is announced. It keeps
  what they say about credits, with dates and links, in `news.txt` on the state branch
  (written anew only when it changes) and raises an alarm when something new is said
  about credits. Tried on the entries published since December 2025, the alarm would have
  come for all three announcements of a season and on one other day. The command `news`
  (manual run) reads the pages at once; with `--read` it prints one notebook in full.
  Only notebooks and the description of the tournament are read, never a question.

## 2026-12-23: the watch on the participation form no longer hangs on one sentence

- Operation (no effect on forecasts): until now the bot reported only that the sentence
  "Credit requests are now closed" had gone. A form that takes applications for the next
  season and still says that those for the last one are closed would have gone unnoticed,
  and a form with a new title would have passed for a page that cannot be read. Now the
  bot also raises an alarm when the passages with that sentence read differently and when
  the address has not shown the form for an hour, it recognises the form by its list of
  questions whatever its title, and it raises an alarm again whose issue could not be
  written. Everything the form says is kept as plain text in `form.txt` on the state
  branch and written anew only when it changes, so that the history of the file shows
  what was reworded. The bot reads the public page only; it never fills in or sends it.

## 2026-12-21: the watch on the participation form knows the form's questions

- Operation (no effect on forecasts): the command `form` (manual run) reads the
  questions of the tournament's participation form from its public page and records
  them in `form.json` on the state branch. When the notice that credit requests are
  closed goes, the alarm says whether the questions are still the recorded ones and
  names those that are new, gone or changed. The alarm is raised again when the form
  changes once more while the notice stays away (until now it was raised once, so a
  reworded notice would have hidden a later opening). `STATUS.md` says when the
  questions differ from the record while applications are closed. With `--echo` the
  command opens the form through a pre-filled link with made-up answers and reports
  which of them the page shows. The bot reads the public page only; it never fills in
  or sends the form.
- Records (no effect on forecasts): the details of a forecast now carry the question's
  own text (background, resolution criteria, fine print, range), sealed like the rest
  until the question has closed. The command `texts` (manual run) adds the text to the
  details of questions that closed earlier. `python -m bot.bench export` writes closed
  questions without a known outcome as the models are shown them (question and answer
  format, nothing of the submitted forecast), so that a change of method can be
  compared on them outside the tournament before it is used in it. It reads the state
  only and never a question that is still open.

## 2026-12-20: forecasts come from the strongest model alone; spend limit per calendar month

- Forecasting: the standard configuration is now research as before, followed by one
  forecast of the strongest model, `claude-fable-5-2` (`T2-single`). With a large
  budget surplus the bot uses deeper research by a stronger research model and three
  forecasts of the strongest model (`T3-deep`). Until now the configurations from the
  third on combined one run of the small model (`claude-sonnet-5-5`) and two of the
  middle model (`claude-opus-5-5`), and the two richer ones added two or three runs of
  the strongest (`T2-standard`, `T3-thorough`, `T4-max`). Reason: the paired comparison on the 62 resolved questions that all three
  models had forecast (57 of the MiniBench round of 2026-11-30, 5 of the Fall
  tournament). The runs of the strongest model alone would have scored 3.0 ± 1.8 points
  per question more than the submitted combination (better on 42 questions, worse on
  17), and one of its runs 7.0 ± 3.8 points more than the line-up without it. Each
  weaker model that is left out raises the score (without the small model +1.1,
  without both +3.0). Nearly all of these questions come from a single MiniBench round,
  so the size of the effect is uncertain; the next rounds are compared with it.
  Research, prompts, parsing, bounds and the rules of aggregation are unchanged; a
  single run is the forecast. The two cheapest configurations are unchanged: one
  forecast of `claude-sonnet-5-5` (`T0-minimal`), and two forecasts of it combined with
  one of `claude-opus-5-5` (`T1-lean`). They are used when the budget does not cover
  the standard configuration for every question still expected, and for a question that
  closes in less than 25 minutes when the bot gets to it (it then gets `T1-lean` at
  most; this rule is unchanged and has not applied to any of the 199 questions closed
  so far, which were all forecast more than two and a half hours before they closed).
- Research: the instructions name the two web tools as the API does (`web_search` and
  `web_fetch`), and the answer to a call of a tool that does not exist says how a page
  is opened. Until now the instructions spoke of "the fetch tool". The research model
  sometimes called a tool named `fetch`, was told "This tool is not available here",
  and then wrote in its report that pages could not be opened: 46 of the 199 research
  reports so far were written without a single page opened. The effect is measured by
  the share of research runs that open at least one page (77% so far).
- Forecasting: no configuration with two runs of the strongest model any more. On the
  same questions a second run of the same model added 0.4 points; at its price it would
  use up the reserve that late questions of a season need.
- Budget brake: no question gets less than `T2-single` while the remaining budget can
  pay that configuration for every question still expected, with a margin (`floor_tier`
  in `config.toml`). Otherwise a question of low weight in its tournament, or one of
  the last questions before the budget renews, would have fallen back to the smaller
  models although the money for the standard configuration was there.
- Budget brake: the changed configurations carry new names, so their costs are learned
  afresh (priors 0.50 and 1.65 USD per question).
- Budget brake: new questions of the Fall tournament are expected until 2026-12-27
  (before: 2026-12-20); questions still opened on 2026-12-19 and 2026-12-20.
- Budget brake: a MiniBench round that is due and has not shown its first question yet
  is still expected, with less weight the longer it stays away (six days). Until now
  the brake dropped the round from its plan at the moment it was due; a question of
  the other tournament that arrived before the round's first question would have been
  given the most expensive configuration. This had not happened yet.
- Private comment: reads "one forecast" when the forecast comes from a single run.
- Analysis (`bot/analyze.py`, no effect on forecasts): paired comparisons count
  numeric, discrete and date questions with half the weight, as the tournament does
  (the recorded baseline scores of all 33 resolved questions of these types equal
  Metaculus' halved log score); until now they were counted in full. New tables: what
  a part of the runs would have scored, and where the outcomes fell in the numeric
  forecast distributions (an outcome of a discrete question is counted by the share of
  its value's probability that lies in each band).
- Operation: deadline of the temporary trigger 2027-02-02 (a fixed date instead of a
  weekly extension).
- Outage on 2026-12-20 from 10:19 to 14:10 UTC: the model provider refused every
  request ("You have reached your specified API usage limits. You will regain access on
  2027-01-01 at 00:00 UTC"). The account has a spend limit per calendar month, apart
  from the credit that renews on the 9th. The budget brake planned the billing cycle
  only: the 55 USD spent from 1 to 8 December had come out of the previous cycle's
  credit, so the cycle looked half unspent when December's limit was reached. The limit
  was raised to 200 USD at the provider; the bot resumed by itself with the next run,
  and no question was missed.
- Budget brake: plans the calendar month as well (`calendar_month_limit_usd` in
  `config.toml`: first 100 USD, inferred from the ledger at the moment of the refusal;
  200 USD since the limit was raised). A
  question gets the cheaper of the two configurations that the billing cycle and the
  calendar month allow. The configured value paces the spending and the provider
  enforces its limit, so the brake does not stop at that value:
  - when the ledger reaches it, the bot goes on with the cheapest configuration (the
    ledger counts about 3% more than the provider);
  - once the provider has refused a request, the billing cycle alone sets the
    configuration for the rest of that month, or until the configured value is raised.
    Refused requests cost nothing, and the bot carries on by itself as soon as the
    provider accepts requests again (the refusal is recorded in `meta.json` on the
    `state` branch and shown in `STATUS.md`);
  - if the provider accepts spend more than 5% beyond the configured value, that value
    is out of date and is ignored.
- Operation: when the model provider refuses requests for a billing reason, the alarm
  and the log quote the provider's message, so that used-up credit and a reached spend
  limit can be told apart. Such a refusal no longer counts as a failed attempt of the
  question: the question stays eligible for the moment requests work again.
- Operation (no effect on forecasts): the command `standing` reads the leaderboards of
  the bot's tournaments through the API (totals per participant only) and stores where
  the bot stands in `standing.json` on the `state` branch.
- Operation (no effect on forecasts): the bot reads the tournament's participation form
  in every run (about every 20 minutes) and raises an alarm once when the notice that
  credit requests are closed is gone; the alarm quotes what the form says instead
  (`[credits]` in `config.toml`, `bot/notice.py`). It reads the public page only; it
  fills in and submits nothing. `STATUS.md` shows what it found.
- Operation: `STATUS.md` names the newest forecast on record as the last forecast; a
  housekeeping run after a forecasting run used to put its own time there.
- Operation: a repository variable for the budget or the limit (`MONTHLY_BUDGET_USD`,
  `CALENDAR_MONTH_LIMIT_USD`) that is not a number of at least zero is ignored with a
  warning in the log instead of stopping every run.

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
