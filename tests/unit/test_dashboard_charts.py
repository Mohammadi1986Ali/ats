from collections import Counter
from datetime import datetime

from job_hire_ai.dashboard_charts import (
    cv_status_strip,
    donut_ring,
    scoring_days,
    scoring_period_details,
    scoring_trend,
)


def test_donut_names_each_slice_and_keeps_percent_in_both_tooltips():
    counts = Counter({"Good": 6, "Needs review": 4})
    ring = donut_ring(counts, [("Good", "#65ad9b"), ("Needs review", "#ef9f27")])
    assert ring.count('class="ats-ring-slice"') == 2
    assert 'aria-label="Good: 60% (6 of 10 CVs)"' in ring
    assert 'aria-label="Needs review: 40% (4 of 10 CVs)"' in ring
    assert 'data-tip="Needs review: 40% · 4 CVs"' in ring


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

def test_processing_donut_has_adjacent_slices_and_keeps_clear_center():
    counts = Counter({"Extracted, not matched": 1, "Scored": 3})
    ring = donut_ring(
        counts, [("Extracted, not matched", "#f7d99d"), ("Scored", "#378add")],
        aria_label="CV processing: 3 of 4 scored",
    )
    assert 'aria-label="CV processing: 3 of 4 scored"' in ring
    assert "M 60.000 16.000 A 44 44 0 0 1 104.000 60.000" in ring
    assert "M 104.000 60.000 A 44 44 0 1 1 60.000 16.000" in ring
    assert "<text" not in ring
    assert 'data-tip="Extracted, not matched: 25% · 1 CV"' in ring

def test_cv_status_bar_only_appears_when_statuses_are_mixed():
    completed = cv_status_strip(10, 0, 0)
    assert "<dt>Scored</dt><dd>10</dd>" in completed
    assert "<dt>Failed</dt><dd>0</dd>" in completed
    assert 'class="ats-cv-status-bar"' not in completed
    assert 'class="ats-cv-status-bar"' not in cv_status_strip(0, 0, 0)

    mixed = cv_status_strip(7, 2, 1)
    for count in (7, 2, 1):
        assert f'flex-grow:{count}' in mixed
    assert 'class="ats-cv-status-bar" aria-hidden="true"' in mixed
