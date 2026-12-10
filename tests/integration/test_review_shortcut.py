from streamlit.testing.v1 import AppTest


def test_review_shortcut_targets_the_right_cv_even_off_the_first_page():
    app = AppTest.from_string("""
import streamlit as st
from job_hire_ai.dashboard_ui import _open_review_candidate, _select_review_target

if st.button("View match details", on_click=_open_review_candidate, args=(9, 6)):
    rows = [{"CV ID": i, "Score": 100 - i} for i in range(1, 8)]
    _select_review_target(9, rows, "Candidates (7)")
""").run()
    app.button[0].click().run()
    assert not app.exception
    assert app.session_state["dashboard_job_id"] == 9
    assert app.session_state["result_document_9"] == 6
    assert app.session_state["result_page_9"] == 2
    assert app.session_state["result_query_9"] == ""
    assert app.session_state["result_filter_9"] == "All CVs"
    assert app.session_state["ats_job_tabs_9"] == "Candidates (7)"
    assert app.session_state["ats_cv_tabs_6"] == "Match Details"
