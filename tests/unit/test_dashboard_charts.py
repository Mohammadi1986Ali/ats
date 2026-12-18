from collections import Counter
from datetime import datetime
from urllib.parse import unquote

from job_hire_ai.dashboard_charts import (
    cv_status_chart,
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

def test_cv_status_donut_keeps_zero_counts_in_the_legend_only():
    chart = unquote(cv_status_chart(10, 5, 0))
    assert '<strong>15</strong><span>CVs</span>' in chart
    assert '</i>Failed</dt><dd>0</dd>' in chart
    assert chart.count('class="ats-ring-slice"') == 2
    assert 'aria-label="Scored: 67% (10 of 15 CVs)"' in chart
    assert 'aria-label="Processing: 33% (5 of 15 CVs)"' in chart
    assert 'aria-label="Failed:' not in chart


def test_cv_status_donut_handles_empty_and_fully_failed():
    empty = unquote(cv_status_chart(0, 0, 0))
    assert 'class="ats-ring-track"' in empty
    assert 'class="ats-ring-slice"' not in empty
    assert '<strong>0</strong><span>CVs</span>' in empty

    failed = unquote(cv_status_chart(0, 0, 1))
    assert '<strong>1</strong><span>CV</span>' in failed
    assert '<circle class="ats-ring-slice" stroke="#c24444"' in failed
    assert 'aria-label="Failed: 100% (1 of 1 CV)"' in failed
