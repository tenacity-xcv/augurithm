"""Realistic practice questions for a dry run with the real models.

They are not Metaculus questions and nothing is submitted. The point is to see what a
configuration costs and whether real model answers are read correctly, without touching
any tournament.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .questions import Q, from_forecasting_tools


def probe_questions(now: datetime | None = None) -> list[Q]:
    from forecasting_tools import BinaryQuestion, DateQuestion, MultipleChoiceQuestion, NumericQuestion
    from forecasting_tools.data_models.questions import DiscreteQuestion, QuestionState

    now = now or datetime.now(UTC)
    horizon = now + timedelta(days=16)
    day = horizon.strftime("%B %d, %Y")
    month_end = (now + timedelta(days=30)).strftime("%B %d, %Y")
    common = dict(
        state=QuestionState.OPEN,
        open_time=now - timedelta(minutes=30),
        close_time=now + timedelta(hours=2, minutes=30),
        scheduled_resolution_time=horizon + timedelta(days=2),
        fine_print="",
        already_forecasted=False,
        question_weight=1.0,
    )
    ft = [
        BinaryQuestion(
            question_text=f"Will the European Central Bank change its deposit facility rate at a monetary policy meeting held before {month_end}?",
            background_info="The Governing Council of the ECB sets three key interest rates. The deposit facility rate is the one it steers monetary policy with.",
            resolution_criteria=(
                f"Resolves Yes if the ECB announces an increase or a decrease of the deposit facility rate at a monetary policy "
                f"meeting held after {now.strftime('%B %d, %Y')} and before {month_end}, according to the ECB's press releases. "
                "Resolves No otherwise, including if no monetary policy meeting takes place in that period."
            ),
            id_of_post=900001, id_of_question=900001, **common,
        ),
        MultipleChoiceQuestion(
            question_text="What will the next annual inflation rate for the euro area be, according to Eurostat's flash estimate?",
            background_info="Eurostat publishes a flash estimate of euro area annual HICP inflation around the turn of each month.",
            resolution_criteria=(
                "Resolves to the option that contains the headline annual HICP inflation rate of the euro area in the first flash "
                f"estimate that Eurostat publishes after {now.strftime('%B %d, %Y')}, rounded to one decimal as published."
            ),
            options=["Below 1.5%", "1.5% to 1.9%", "2.0% to 2.4%", "2.5% to 2.9%", "3.0% or higher"],
            id_of_post=900002, id_of_question=900002, **common,
        ),
        NumericQuestion(
            question_text=f"What will be the closing value of the S&P 500 index on {day}?",
            background_info="The S&P 500 is a stock market index of 500 large companies listed in the United States.",
            resolution_criteria=(
                f"Resolves to the official closing value of the S&P 500 on {day}. If the market is closed on that day, "
                "the last closing value before it counts."
            ),
            lower_bound=3000.0, upper_bound=12000.0, open_lower_bound=True, open_upper_bound=True,
            zero_point=None, cdf_size=201, unit_of_measure="index points",
            id_of_post=900003, id_of_question=900003, **common,
        ),
        DiscreteQuestion(
            question_text="How many voting members will dissent from the policy decision at the next scheduled meeting of the U.S. Federal Open Market Committee?",
            background_info="The FOMC statement lists the members who voted for and against the monetary policy action.",
            resolution_criteria=(
                "Resolves to the number of voting members recorded as voting against the monetary policy action in the "
                f"statement of the first scheduled FOMC meeting that ends after {now.strftime('%B %d, %Y')}."
            ),
            lower_bound=-0.5, upper_bound=6.5, open_lower_bound=False, open_upper_bound=True,
            zero_point=None, cdf_size=8, nominal_lower_bound=0.0, nominal_upper_bound=6.0,
            unit_of_measure="members",
            id_of_post=900004, id_of_question=900004, **common,
        ),
        DateQuestion(
            question_text="When will SpaceX next launch a Starship vehicle on an integrated flight test?",
            background_info="Starship is SpaceX's fully reusable two-stage launch system. Integrated flight tests launch the Super Heavy booster and the Starship upper stage together.",
            resolution_criteria=(
                f"Resolves to the date (UTC) of the first liftoff of a full Starship stack after {now.strftime('%B %d, %Y')}, "
                "according to SpaceX or credible media reports."
            ),
            lower_bound=now, upper_bound=now + timedelta(days=365),
            open_lower_bound=False, open_upper_bound=True, zero_point=None, cdf_size=201,
            id_of_post=900005, id_of_question=900005, **common,
        ),
    ]
    return [from_forecasting_tools(q, "probe") for q in ft]
