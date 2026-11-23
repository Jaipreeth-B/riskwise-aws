"""Enterprise risk matrix: deterministic, explainable scoring.

Every risk is Likelihood (1-5) x Impact (1-5) = score (1-25), mapped to a level:

    score  1-4   Low
           5-9   Medium
          10-14  High
          15-25  Critical

Impact is the equipment's criticality (1 = nice-to-have, 5 = project stops
without it). Likelihood comes from:
  * schedule risk  - the delay probability computed below
  * political risk - the POLITICAL_RISK_AGENT's 1-5 assessment of the
                     manufacturing country

The LLM never produces the numbers in this file. It only explains them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date

LEVELS: tuple[tuple[int, str], ...] = ((4, "Low"), (9, "Medium"), (14, "High"), (25, "Critical"))
LEVEL_ORDER = {name: i for i, (_, name) in enumerate(LEVELS)}


def level_for(score: int) -> str:
    for upper, name in LEVELS:
        if score <= upper:
            return name
    return "Critical"


def clamp_1_5(value: int) -> int:
    return max(1, min(5, int(value)))


SCHEDULE_FLOAT_DAYS = 7    # slack a project typically absorbs before the critical path moves
DELAY_SCALE_DAYS = 5.0     # how quickly confidence grows as the slip passes the float


def delay_probability(variance_days: int, float_days: int = SCHEDULE_FLOAT_DAYS, scale_days: float = DELAY_SCALE_DAYS) -> float:
    """Probability (%) that the slip exceeds the project's schedule float, as a logistic curve.

    With the default 7-day float: on time is about 20%, 3 days late about 31%,
    a full week late is a coin flip (50%), and two weeks late is about 80%.
    Any small slip shows up as a "Minor Delay" category, but only slips that eat
    through the float drive likelihood up.
    """
    return 100.0 / (1.0 + math.exp(-(variance_days - float_days) / scale_days))


def format_probability(pct: float) -> str:
    """A logistic model never reaches certainty, so never display it as 100% or 0%."""
    if pct > 99:
        return ">99%"
    if 0 < pct < 1:
        return "<1%"
    return f"{pct:.0f}%"


def likelihood_from_probability(pct: float) -> int:
    return clamp_1_5(int(pct // 20) + 1)


def delay_category(variance_days: int, delivered: bool) -> str:
    if delivered:
        return "Delivered"
    if variance_days <= 0:
        return "On Track"
    if variance_days <= 7:
        return "Minor Delay"
    if variance_days <= 30:
        return "Moderate Delay"
    return "Critical Delay"


@dataclass(frozen=True)
class ScheduleRisk:
    variance_days: int
    days_to_required: int
    delay_probability: float
    category: str
    likelihood: int
    impact: int
    score: int
    level: str


def assess_schedule(
    *,
    required_on_site: date,
    expected_delivery: date,
    actual_delivery: date | None,
    criticality: int,
    today: date,
) -> ScheduleRisk:
    impact = clamp_1_5(criticality)
    days_to_required = (required_on_site - today).days

    if actual_delivery is not None:
        variance = (actual_delivery - required_on_site).days
        return ScheduleRisk(variance, days_to_required, 0.0, "Delivered", 1, impact, impact, level_for(impact))

    # An ETA that has already passed without delivery is stale: the item
    # cannot arrive before today.
    effective_eta = max(expected_delivery, today)
    variance = (effective_eta - required_on_site).days
    pct = round(delay_probability(variance), 1)
    likelihood = likelihood_from_probability(pct)
    score = likelihood * impact
    return ScheduleRisk(
        variance_days=variance,
        days_to_required=days_to_required,
        delay_probability=pct,
        category=delay_category(variance, delivered=False),
        likelihood=likelihood,
        impact=impact,
        score=score,
        level=level_for(score),
    )


def score(likelihood: int, impact: int) -> tuple[int, str]:
    s = clamp_1_5(likelihood) * clamp_1_5(impact)
    return s, level_for(s)
