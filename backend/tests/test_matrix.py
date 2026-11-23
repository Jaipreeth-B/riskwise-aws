from datetime import date, timedelta

from app.risk.matrix import assess_schedule, delay_probability, level_for

TODAY = date(2026, 11, 23)


def test_levels_cover_all_scores():
    assert [level_for(s) for s in (1, 4, 5, 9, 10, 14, 15, 25)] == [
        "Low", "Low", "Medium", "Medium", "High", "High", "Critical", "Critical"
    ]


def test_delay_probability_is_centered_on_schedule_float():
    assert delay_probability(7) == 50.0           # slip equals the 7-day float
    assert 15 < delay_probability(0) < 25          # on time still carries some risk
    assert delay_probability(-14) < 2 < 75 < delay_probability(14)
    assert delay_probability(3) < 40               # a minor slip is not alarming on its own


def test_minor_slip_on_critical_item_is_not_critical():
    r = assess_schedule(
        required_on_site=TODAY + timedelta(days=55),
        expected_delivery=TODAY + timedelta(days=58),
        actual_delivery=None,
        criticality=4,
        today=TODAY,
    )
    assert r.category == "Minor Delay" and r.level == "Medium"


def test_late_critical_item_is_critical():
    r = assess_schedule(
        required_on_site=TODAY + timedelta(days=60),
        expected_delivery=TODAY + timedelta(days=108),
        actual_delivery=None,
        criticality=5,
        today=TODAY,
    )
    assert r.variance_days == 48 and r.category == "Critical Delay"
    assert r.likelihood == 5 and r.score == 25 and r.level == "Critical"


def test_stale_eta_is_pushed_to_today():
    r = assess_schedule(
        required_on_site=TODAY - timedelta(days=5),
        expected_delivery=TODAY - timedelta(days=10),  # ETA passed, nothing delivered
        actual_delivery=None,
        criticality=3,
        today=TODAY,
    )
    assert r.variance_days == 5 and r.category == "Minor Delay"


def test_delivered_items_carry_no_schedule_likelihood():
    r = assess_schedule(
        required_on_site=TODAY - timedelta(days=10),
        expected_delivery=TODAY - timedelta(days=13),
        actual_delivery=TODAY - timedelta(days=13),
        criticality=4,
        today=TODAY,
    )
    assert r.category == "Delivered" and r.likelihood == 1 and r.delay_probability == 0.0
