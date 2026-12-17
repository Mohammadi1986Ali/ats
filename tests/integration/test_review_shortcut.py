from streamlit.testing.v1 import AppTest


def test_dashboard_scoring_analytics_no_longer_has_a_review_shortcut():
    app = AppTest.from_string("""
from collections import Counter
from job_hire_ai.dashboard_ui import _analytics

_analytics(3, 3, Counter({"Good": 1, "Medium": 1, "Weak": 1}), [])
""").run()
    assert not app.exception
    chart, = [
        item.value for item in app.get("html") if "Classification of 3 scored CVs" in item.value
    ]
    for label in ("Good", "Medium", "Weak"):
        assert f">{label}</span>" in chart
    assert "Needs review" not in chart
    assert not app.button
