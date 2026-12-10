from collections import Counter
from datetime import datetime

from job_hire_ai.dashboard_charts import (
    classification_ring,
    scoring_days,
    scoring_period_details,
    scoring_trend,
)


def test_donut_names_each_slice_and_keeps_percent_in_both_tooltips():
    counts = Counter({"Good": 6, "Needs review": 4})
    ring = classification_ring(counts, [("Good", "#65ad9b"), ("Needs review", "#ef9f27")])
    assert ring.count('class="ats-ring-slice"') == 2
    assert "<title>Good: 60% (6 of 10 CVs)</title>" in ring
    assert "<title>Needs review: 40% (4 of 10 CVs)</title>" in ring
    assert ">40% · 4 CVs</text>" in ring


def test_trend_keeps_exact_daily_counts_and_summarizes_the_same_range():
    today = datetime(2026, 12, 10, 12).astimezone()
    old = datetime(2026, 12, 1, 12).astimezone()
    days = scoring_days([old, today, today], today=today.date())
    assert len(days) == 7
    assert days[-1] == ("Dec 10", 2)
    assert sum(count for _, count in days) == 2
    trend = scoring_trend(days)
    assert trend.count('class="ats-trend-dot"') == 7
    assert "<title>Dec 10: 2 scored CVs</title>" in trend
    assert " C " in trend
    details = scoring_period_details(days)
    assert "<dd>2</dd>" in details
    assert "<dd>1 of 7</dd>" in details
    assert "<dd>Dec 10 · 2</dd>" in details
