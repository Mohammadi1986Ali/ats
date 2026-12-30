import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

from job_hire_ai.ai.provider import ModelStatus
from job_hire_ai.ai.schemas import CriterionInput
from job_hire_ai.errors import ATSError
from job_hire_ai.schemas import VacancyInput
from job_hire_ai.settings import ROOT
from job_hire_ai.ui import uploaded_description


@pytest.fixture(autouse=True)
def preload_ui_modules(monkeypatch):
    # Load native dataframe/chart libraries outside AppTest's instrumented script
    # thread. Cold imports are disproportionately slow there on Windows.
    importlib.import_module("job_hire_ai.ui")
    importlib.import_module("altair")
    monkeypatch.setattr(
        "job_hire_ai.ai.ollama_provider.OllamaProvider.check",
        lambda self: ModelStatus(False, False, self.settings.model, "Ollama disconnected (test)."),
    )


def page(ats, name):
    # Exercise exactly the page functions mounted by the real entry point, with
    # migrated temporary storage rather than the production data directory.
    script = f"""
import streamlit as st
from job_hire_ai.runtime import Runtime
from job_hire_ai.settings import Settings
from job_hire_ai.ui import {name}
from pathlib import Path
ats = Runtime(Settings(data_dir=Path({str(ats.storage.directory.parent)!r})))
{name}(ats)
"""
    return AppTest.from_string(script, default_timeout=30).run()


def open_scoring(app, vacancy):
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    app.session_state[f"ats_job_tabs_{vacancy.id}"] = "JD Requirements"
    return app.run()


def test_empty_dashboard_ui(ats):
    app = page(ats, "dashboard")
    assert not app.exception
    assert [(metric.label, metric.value) for metric in app.metric] == [("Total Jobs", "0")]
    assert any(
        '<strong>0</strong><span>CVs</span>' in element.value
        for element in app.get("html")
    )
    assert any("Create a job" in info.value for info in app.info)
    assert any(button.label == "New Job" for button in app.button)


def _suggest_job_criterion(monkeypatch, name, quote, weight=100, priority="REQUIRED"):
    criterion = CriterionInput(
        name=name, category="Technical skills", description=name,
        requirement_type=priority, weight=weight, source_excerpt=quote, display_order=1,
    )
    monkeypatch.setattr(
        "job_hire_ai.ai.job_analysis.JobAnalysisService.suggest_for_form",
        lambda *_: [criterion],
    )


def test_create_and_edit_vacancy_ui(ats, monkeypatch):
    _suggest_job_criterion(monkeypatch, "Java", "Java applications")
    app = page(ats, "jobs")
    app.button(key="jobs_create").click().run()
    assert [heading.value for heading in app.title] == ["New Job"]
    assert app.button(key="new_publish").disabled
    app.text_input(key="new_t").input("Senior Java Developer")
    app.text_input(key="new_d").input("Engineering")
    app.text_area(key="new_desc").input("Develop Java applications.").run()
    assert app.button(key="new_publish").disabled and not ats.vacancies.list()
    app.button(key="new_suggest").click().run()
    assert app.button(key="new_publish").disabled
    next(box for box in app.checkbox if box.label.startswith("I confirm")).check().run()
    app.button(key="new_publish").click().run()
    assert not app.exception
    assert not app.error, [item.value for item in app.error]
    vacancy, = ats.vacancies.list()
    assert [heading.value for heading in app.title] == ["Jobs"]
    assert vacancy.title == "Senior Java Developer"
    active, = ats.criteria.history(vacancy.id)
    assert active.status == "APPROVED" and ats.job_matching.ready(vacancy.id)
    assert ats.vacancies.load_form() is None

    app.button(key="jobs_create").click().run()
    assert not app.text_input(key="new_t").value
    assert not app.text_area(key="new_desc").value
    app.button(key="jobs_back").click().run()
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    app.button(key=f"configure_{vacancy.id}").click().run()
    assert [heading.value for heading in app.title] == ["Edit job"]
    assert not app.data_editor
    app.text_input(key=f"edit_{vacancy.id}_t").input("Lead Java Developer").run()
    app.button(key=f"edit_{vacancy.id}_publish").click().run()
    assert not app.exception
    assert ats.vacancies.list()[0].title == "Lead Java Developer"
    assert app.success[0].value == "Job updated."
    assert [item.id for item in ats.criteria.history(vacancy.id)] == [active.id]

    app.session_state[f"ats_job_tabs_{vacancy.id}"] = "Job Settings"
    app.run()
    assert app.button(key=f"delete_job_{vacancy.id}").disabled
    next(button for button in app.button if button.label == "Archive vacancy").click().run()
    assert ats.vacancies.list()[0].status == "Archived"
    next(button for button in app.button if button.label == "Reactivate vacancy").click().run()
    assert ats.vacancies.list()[0].status == "Active"



def test_job_settings_tab_on_dashboard_updates_bands_and_retains_confirmation(ats, vacancy):
    app = page(ats, "dashboard")
    app.button(key=f"open_job_{vacancy.id}").click().run()
    app.session_state[f"ats_job_tabs_{vacancy.id}"] = "Job Settings"
    app.run()
    assert not app.exception
    assert app.button(key=f"delete_job_{vacancy.id}").disabled
    assert not any(e.label == "Delete this job" for e in app.expander)
    next(w for w in app.number_input if w.label == "Medium starts at").set_value(45)
    next(w for w in app.number_input if w.label == "Good starts at").set_value(80)
    next(w for w in app.button if w.label == "Save score bands").click().run()
    assert not app.exception
    job, = ats.vacancies.list()
    assert (job.medium_threshold, job.good_threshold) == (45, 80)
    assert app.session_state[f"ats_job_tabs_{vacancy.id}"] == "Job Settings"
    assert app.button(key=f"delete_job_{vacancy.id}").disabled

    app.checkbox(key=f"confirm_job_delete_{vacancy.id}").check().run()
    assert not app.button(key=f"delete_job_{vacancy.id}").disabled
    app.checkbox(key=f"confirm_job_delete_{vacancy.id}").uncheck().run()
    assert app.button(key=f"delete_job_{vacancy.id}").disabled

def test_form_defaults_unspecified_priority_and_preserves_preferred(ats, monkeypatch):
    description = "Collaboration Talkative. Preferred: Java."
    suggestions = [
        CriterionInput(
            name="Talkative", category="Other job-specific requirements", description="Talkative",
            requirement_type="UNCLEAR", weight=50, source_excerpt="Collaboration Talkative",
            display_order=1,
        ),
        CriterionInput(
            name="Java", category="Technical skills", description="Java",
            requirement_type="PREFERRED", weight=50, source_excerpt="Preferred: Java",
            display_order=2,
        ),
    ]
    monkeypatch.setattr(
        "job_hire_ai.ai.job_analysis.JobAnalysisService.suggest_for_form",
        lambda *_: suggestions,
    )
    app = page(ats, "jobs")
    app.button(key="jobs_create").click().run()
    app.text_input(key="new_t").input("Team member")
    app.text_area(key="new_desc").input(description).run()
    app.button(key="new_suggest").click().run()
    assert app.data_editor[0].value["Priority"].tolist() == ["Required", "Preferred"]
    assert app.button(key="new_publish").disabled
    next(box for box in app.checkbox if box.label.startswith("I confirm")).check().run()
    app.button(key="new_publish").click().run()
    vacancy, = ats.vacancies.list()
    approved, = ats.criteria.history(vacancy.id)
    assert {row.name: row.requirement_type for row in approved.criteria} == {
        "Talkative": "REQUIRED", "Java": "PREFERRED",
    }


def test_manually_added_criterion_defaults_to_required(ats):
    app = page(ats, "jobs")
    app.button(key="jobs_create").click().run()
    app.text_input(key="new_t").input("Java Developer")
    app.text_area(key="new_desc").input("Develop Java applications.").run()
    app.session_state["new_criteria_0"] = {
        "edited_rows": {}, "deleted_rows": [], "added_rows": [{
            "Requirement": "Java", "Weight (%)": 100,
            "Quote from job description": "Java applications",
        }],
    }
    app.run()
    assert not app.exception
    next(box for box in app.checkbox if box.label.startswith("I confirm")).check().run()
    app.button(key="new_publish").click().run()
    vacancy, = ats.vacancies.list()
    approved, = ats.criteria.history(vacancy.id)
    assert approved.criteria[0].requirement_type == "REQUIRED"


def test_saved_legacy_form_priority_placeholder_defaults_to_required(ats):
    ats.vacancies.save_form({
        "title": "Team member", "department": "", "description": "Collaboration Talkative",
        "rows": [{"Requirement": "Talkative", "Priority": "Choose priority", "Weight (%)": 100,
                  "Quote from job description": "Collaboration Talkative"}],
        "metadata": {}, "rows_initialized": True,
    })
    app = page(ats, "jobs")
    app.button(key="jobs_create").click().run()
    assert app.data_editor[0].value["Priority"].tolist() == ["Required"]
    assert app.button(key="new_publish").disabled
    next(box for box in app.checkbox if box.label.startswith("I confirm")).check().run()
    assert not app.button(key="new_publish").disabled

def test_extraction_failure_keeps_unpublished_form(ats, monkeypatch):
    def fail_setup(*_args):
        raise ATSError("Model offline.")

    monkeypatch.setattr(
        "job_hire_ai.ai.job_analysis.JobAnalysisService.suggest_for_form", fail_setup,
    )
    app = page(ats, "jobs")
    app.button(key="jobs_create").click().run()
    app.text_input(key="new_t").input("Java Developer")
    app.text_area(key="new_desc").input("Develop Java applications.").run()
    app.button(key="new_suggest").click().run()
    assert any("Model offline" in warning.value for warning in app.warning)
    assert app.button(key="new_publish").disabled and not ats.vacancies.list()
    app.button(key="new_save_form").click().run()
    assert ats.vacancies.load_form()["title"] == "Java Developer"
    reopened = page(ats, "jobs")
    reopened.button(key="jobs_create").click().run()
    assert reopened.text_input(key="new_t").value == "Java Developer"
    assert reopened.text_area(key="new_desc").value == "Develop Java applications."
    assert reopened.button(key="new_publish").disabled and not ats.vacancies.list()


def test_incomplete_weights_and_unconfirmed_edits_cannot_create_job(ats, monkeypatch):
    _suggest_job_criterion(monkeypatch, "Java", "Java applications", weight=80)
    app = page(ats, "jobs")
    app.button(key="jobs_create").click().run()
    app.text_input(key="new_t").input("Screening demo")
    app.text_area(key="new_desc").input("Write Java applications.").run()
    app.button(key="new_suggest").click().run()
    assert app.button(key="new_publish").disabled
    assert any("100%" in caption.value for caption in app.caption)
    assert not ats.vacancies.list()

    # Simulate the event the editable table sends when HR changes the weight.
    app.session_state["new_criteria_1"] = {
        "edited_rows": {"0": {"Weight (%)": 100}}, "added_rows": [], "deleted_rows": [],
    }
    app.run()
    next(box for box in app.checkbox if box.label.startswith("I confirm")).check().run()
    assert not app.button(key="new_publish").disabled
    app.text_area(key="new_desc").input("Write Java applications. Work with the team.").run()
    assert app.button(key="new_publish").disabled
    assert not ats.vacancies.list()


def test_jobs_list_search_archive_and_view(ats, vacancy, pdf):
    other = ats.vacancies.create(VacancyInput(title="Data Analyst", description="Analyze data."))
    assert ats.documents.upload_batch(vacancy.id, [("sample.pdf", pdf)])[0].success
    app = page(ats, "jobs")
    assert not app.exception
    assert not app.text_area
    assert any('aria-label="1 applicant"' in item.value for item in app.get("html"))
    app.session_state["job_title_search"] = {"value": "DATA"}
    app.run()
    assert [button.key for button in app.button if button.label == "View"] == [
        f"jobs_view_{other.id}",
    ]
    app.button(key=f"jobs_status_{other.id}").click().run()
    assert ats.vacancies.list("Archived")[0].id == other.id
    app.session_state["job_title_search"] = {"value": ""}
    app.run()
    app.segmented_control(key="job_directory_status").set_value("Archived").run()
    assert [button.key for button in app.button if button.label == "View"] == [
        f"jobs_view_{other.id}",
    ]
    app.button(key=f"jobs_view_{other.id}").click().run()
    assert app.title[0].value == other.title
    assert app.button(key=f"configure_{other.id}").label == "Edit Job"
    app.button(key="jobs_back").click().run()
    assert app.segmented_control(key="job_directory_status").value == "Archived"
    assert not app.text_area
    assert not app.exception


def test_jobs_directory_pagination_and_filter_reset(ats):
    for number in range(12):
        ats.vacancies.create(VacancyInput(title=f"Job {number:02}", description="Java."))
    app = page(ats, "jobs")
    def views():
        return [button for button in app.button if button.label == "View"]

    assert len(views()) == 10
    assert app.button(key="jobs_prev").disabled
    assert any("Showing 1–10 of 12 jobs" == item.value for item in app.caption)
    app.button(key="jobs_next").click().run()
    assert len(views()) == 2
    assert app.button(key="jobs_next").disabled
    assert any("Showing 11–12 of 12 jobs" == item.value for item in app.caption)
    views()[0].click().run()
    app.button(key="jobs_back").click().run()
    assert len(views()) == 2
    app.session_state["job_title_search"] = {"value": "JOB 01"}
    app.run()
    assert len(views()) == 1
    assert not any(button.key == "jobs_next" for button in app.button)
    assert any("Showing 1–1 of 1 jobs" == item.value for item in app.caption)
    app.session_state["job_title_search"] = {"value": ""}
    app.run()
    assert len(views()) == 10
    assert app.button(key="jobs_prev").disabled
    assert not app.exception


def test_jd_file_upload_uses_source_text_and_validates_encoding(ats, pdf, docx):
    assert uploaded_description(ats, "Manual JD", None) == "Manual JD"
    for name, data, expected in (
        ("role.pdf", pdf, "Java and SQL"),
        ("role.docx", docx, "Synthetic applicant"),
        ("role.txt", b"\xef\xbb\xbfDocker required", "Docker required"),
    ):
        upload = SimpleNamespace(name=name, getvalue=lambda data=data: data)
        assert expected in uploaded_description(ats, "Other wording", upload)
    invalid = SimpleNamespace(name="role.txt", getvalue=lambda: b"\xff")
    with pytest.raises(ATSError, match="UTF-8"):
        uploaded_description(ats, "", invalid)


def test_empty_candidate_page(ats):
    app = page(ats, "candidates")
    assert not app.exception
    assert "Create a job" in app.info[0].value


def test_candidate_row_actions_and_removal_ui(ats, vacancy, pdf):
    ats.documents.upload_batch(vacancy.id, [("cv.pdf", pdf)])
    application = ats.applications.list()[0]
    app = page(ats, "candidates")
    assert not app.exception
    download, = app.get("download_button")
    assert download.proto.label == "Download CV"
    assert download.proto.help == "Download CV"
    assert download.proto.type == "tertiary"
    view = app.button(key=f"view_application_{application.id}")
    assert view.label == "View CV"
    assert view.proto.help == "View CV"
    assert view.proto.type == "tertiary"
    assert not app.checkbox
    assert not any(b.label in {"Review CV", "Preview CV"} for b in app.button)
    view.click().run()
    assert not app.exception
    assert any(element.value == "**1 of 1**" for element in app.markdown)
    assert next(button for button in app.button if button.label == "Previous").disabled
    assert next(button for button in app.button if button.label == "Next").disabled

    remove = app.button(key=f"remove_application_{application.id}")
    assert remove.label == remove.proto.help == "Remove application"
    assert remove.proto.type == "tertiary"
    remove.click().run()
    confirm_button = f"confirm_remove_application_{application.id}"
    assert any("permanently deletes" in warning.value for warning in app.warning)
    assert ats.applications.list()[0].status == "Uploaded"
    app.button(key=f"cancel_remove_application_{application.id}").click().run()
    assert ats.applications.list()[0].status == "Uploaded"
    app.button(key=f"remove_application_{application.id}").click().run()
    app.button(key=confirm_button).click().run()
    assert not app.exception
    assert ats.applications.list()[0].status == "Removed"
    assert not list(ats.storage.directory.iterdir())


def test_docx_preview_ui(ats, vacancy, docx):
    ats.documents.upload_batch(vacancy.id, [("cv.docx", docx)])
    app = page(ats, "candidates")
    application = ats.applications.list()[0]
    app.button(key=f"view_application_{application.id}").click().run()
    assert not app.exception
    assert any("Synthetic applicant" in element.value for element in app.text)


def test_entrypoint_navigation(tmp_path, monkeypatch):
    # Missing schema gives setup guidance without auto-creating tables.
    monkeypatch.setenv("ATS_DATA_DIR", str(tmp_path))
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    assert not app.exception
    assert any("alembic upgrade head" in error.value for error in app.error)
    assert Path(tmp_path / "ats.sqlite3").exists()


def test_initialized_entrypoint_navigation(ats, vacancy, pdf, monkeypatch):
    import streamlit as st

    st.cache_resource.clear()
    monkeypatch.setenv("ATS_DATA_DIR", str(ats.storage.directory.parent))
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    assert not app.exception
    assert app.title[0].value == "Dashboard"
    menu = ["Dashboard", "Jobs", "Applicants", "CV Pipeline", "Settings", "Troubleshooting"]
    assert [button.label for button in app.sidebar.button] == menu
    edit = app.button(key=f"configure_{vacancy.id}")
    view = app.button(key=f"open_job_{vacancy.id}")
    assert edit.label == "Edit" and edit.proto.type == "tertiary"
    assert view.label == "View" and view.proto.type == "tertiary"
    assert edit.proto.help == f"Edit {vacancy.title}"
    assert view.proto.help == f"View {vacancy.title}"
    view.click().run()
    assert not app.exception
    assert app.title[0].value == vacancy.title
    assert [button.label for button in app.sidebar.button] == menu
    assert [tab.label for tab in app.tabs] == [
        "Candidates (0)", "JD Requirements", "Analytics", "Job Settings",
    ]
    app.sidebar.button(key="nav_dashboard").click().run()
    assert app.title[0].value == "Dashboard"
    assert ats.documents.upload_batch(vacancy.id, [("sample.pdf", pdf)])[0].success
    app.sidebar.button(key="nav_jobs").click().run()
    assert not app.exception
    assert app.title[0].value == "Jobs"
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    app.button(key=f"upload_{vacancy.id}").click().run()
    assert not app.exception
    assert app.title[0].value == vacancy.title
    assert app.get("file_uploader")
    app.button(key=f"job_cv_done_{vacancy.id}").click().run()
    assert not app.get("file_uploader")
    app.sidebar.button(key="nav_applicants").click().run()
    assert app.title[0].value == "Applicants"
    assert [tab.label for tab in app.tabs] == [
        "Applications", "Review CVs",
    ]
    app.sidebar.button(key="nav_dashboard").click().run()
    assert "Scoring analytics" in [expander.label for expander in app.expander]
    assert "Dashboard tools" not in [expander.label for expander in app.expander]
    app.sidebar.button(key="nav_settings").click().run()
    assert not app.exception
    assert app.title[0].value == "Settings"
    assert [tab.label for tab in app.tabs] == ["Local installation", "Models"]
    assert any("Database engine:" in element.value for element in app.text)
    app.session_state.settings_workspace_tab = "Models"
    app.run()
    assert any(b.label == "Apply model profile" for b in app.button)
    assert any("Detailed analysis" in option for widget in app.selectbox
               if widget.label == "Model profile" for option in widget.options)
    assert not any(b.label == "Check Ollama connection" for b in app.button)
    app.sidebar.button(key="nav_troubleshooting").click().run()
    assert not app.exception
    assert app.title[0].value == "Troubleshooting"
    assert [tab.label for tab in app.tabs] == [
        "Model connection", "Pipeline Monitor", "Logs",
    ]
    assert not any(b.label in {"Analyze Selected", "Analyze All Pending", "Retry Failed"}
                   for b in app.button)
    app.button(key="check_ollama_connection").click().run()
    assert any("Ollama disconnected" in warning.value for warning in app.warning)
    app.session_state.troubleshooting_tab = "Pipeline Monitor"
    app.run()
    assert app.checkbox(key="pipeline_monitor_only_messages").value
    app.checkbox(key="pipeline_monitor_only_messages").uncheck().run()
    assert any("Reading CV" == row.value for row in app.markdown)
    st.cache_resource.clear()


def test_applicants_keep_job_and_filters_and_open_exact_cv_for_review(
    ats, vacancy, pdf, monkeypatch,
):
    import streamlit as st

    from job_hire_ai.database.models import Candidate
    from tests.cv_fixtures import pdf_bytes

    extra = ats.vacancies.create(VacancyInput(title="Second job", description="Python required"))
    files = [(f"sample-{i:02}.pdf", pdf_bytes(f"Synthetic applicant {i}")) for i in range(16)]
    assert all(r.success for r in ats.documents.upload_batch(extra.id, files))
    assert ats.documents.upload_batch(vacancy.id, [("other-job.pdf", pdf)])[0].success
    candidate_id = ats.applications.list(vacancy.id)[0].candidate_id
    with ats.db.transaction() as session:
        session.get(Candidate, candidate_id).display_name = "Named Applicant"
    st.cache_resource.clear()
    monkeypatch.setenv("ATS_DATA_DIR", str(ats.storage.directory.parent))
    monkeypatch.setenv("ATS_WORKER_STARTED", "1")
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    app.sidebar.button(key="nav_applicants").click().run()
    job_filter = app.selectbox(key="applicant_job_choice")
    assert job_filter.value is None and job_filter.options[0] == "All jobs"
    assert any("Showing 1–10 of 17" in w.value for w in app.caption)
    assert not app.get("file_uploader")
    from job_hire_ai.cv_upload_ui import _existing_applicant_labels

    labels = _existing_applicant_labels(ats.applications.list()).values()
    assert "sample-11.pdf" in labels and "Named Applicant" in labels
    assert all(not label.startswith("C-") for label in labels)
    app.text_input(key="applicant_search_all").input("other-job").run()
    _, items = ats.pipeline.overview(vacancy.id)
    other_cv = items[0]["CV"]
    app.session_state.candidate_workspace_tab = "Review CVs"
    app.run()
    app.text_input(key="result_query_review_all").input("other-job").run()
    app.radio(key="ats_cv_radio_review_all").set_value(other_cv).run()
    assert not app.exception
    assert app.selectbox(key="applicant_job_choice").value is None
    assert app.radio(key="ats_cv_radio_review_all").value == other_cv
    assert not app.metric
    assert any("Scoring is paused" in w.value for w in app.caption)
    assert any("Job: Senior Java Developer" in w.value for w in app.get("html"))
    app.session_state[f"ats_cv_tabs_{other_cv}"] = "Original CV"
    app.run()
    assert [w.proto.label for w in app.get("download_button")] == ["Download CV"]
    app.session_state.candidate_workspace_tab = "Applications"
    app.run()
    app.selectbox(key="applicant_job_choice").set_value(extra.id).run()
    assert any("Showing 1–10 of 16" in w.value for w in app.caption)
    assert sum((b.key or "").startswith("view_application_") for b in app.button) == 10
    app.button(key=f"applicants_next_{extra.id}").click().run()
    assert any("Showing 11–16 of 16" in w.value for w in app.caption)
    assert sum((b.key or "").startswith("view_application_") for b in app.button) == 6
    assert app.button(key=f"applicants_next_{extra.id}").disabled
    app.button(key=f"applicants_prev_{extra.id}").click().run()
    assert any("Showing 1–10 of 16" in w.value for w in app.caption)
    app.button(key=f"applicants_next_{extra.id}").click().run()
    app.text_input(key=f"applicant_search_{extra.id}").input("sample-11").run()
    assert any("Showing 1–1 of 1" in w.value for w in app.caption)
    _, items = ats.pipeline.overview(extra.id)
    document_id = next(item["CV"] for item in items if item["Filename"] == "sample-11.pdf")
    app.session_state.candidate_workspace_tab = "Review CVs"
    app.run()
    app.text_input(key=f"result_query_review_{extra.id}").input("sample-11").run()
    app.radio(key=f"ats_cv_radio_review_{extra.id}").set_value(document_id).run()
    assert not app.exception
    assert app.session_state.candidate_workspace_tab == "Review CVs"
    assert app.selectbox(key="applicant_job_choice").value == extra.id
    assert app.radio(key=f"ats_cv_radio_review_{extra.id}").value == document_id
    assert not app.json
    app.session_state.candidate_workspace_tab = "Applications"
    app.run()
    assert app.text_input(key=f"applicant_search_{extra.id}").value == "sample-11"


def test_applications_shows_classification_for_scored_cv(ats, vacancy, pdf, monkeypatch):
    from sqlalchemy import update

    from job_hire_ai.database.models import DocumentPipelineStage

    assert ats.documents.upload_batch(vacancy.id, [("scored.pdf", pdf)])[0].success
    document, = ats.applications.list(vacancy.id)[0].documents
    with ats.db.transaction() as session:
        session.execute(update(DocumentPipelineStage).where(
            DocumentPipelineStage.document_id == document.id,
        ).values(status="COMPLETED"))
    snapshot = SimpleNamespace(
        vacancy_id=vacancy.id, document_id=document.id, documented_weight=60,
        review_weight=40, criterion_breakdown=(),
    )
    monkeypatch.setattr(type(ats.candidate_scoring), "list_for_vacancies", lambda *_: [snapshot])
    monkeypatch.setattr(type(ats.hr_scores), "current_for_evidence_scores", lambda *_: {})
    app = page(ats, "candidates")
    assert not app.exception
    row, = [w.value for w in app.get("html") if "ats-application-fields ats-job-data" in w.value]
    assert ">scored.pdf</div>" in row
    assert 'data-label="CV status"><span class="ats-job-status ats-green">Complete</span>' in row
    assert 'data-label="Classification"><span class="ats-job-status ats-amber">Medium</span>' in row


def test_applications_shows_filenames_and_job_positions_without_grouping(ats, vacancy):
    from tests.cv_fixtures import pdf_bytes

    second_job = ats.vacancies.create(
        VacancyInput(title="Second job", description="Python required")
    )
    for job in (vacancy, second_job):
        assert ats.documents.upload_batch(job.id, [
            ("same-name.pdf", pdf_bytes(f"Synthetic CV for {job.title}")),
        ])[0].success
    application = ats.applications.list(vacancy.id)[0]
    assert ats.documents.upload_batch(vacancy.id, [
        ("updated.pdf", pdf_bytes("Second file for the same application")),
    ], candidate_id=application.candidate_id)[0].success

    app = page(ats, "candidates")
    assert not app.exception
    header, = [
        w.value for w in app.get("html") if "ats-application-fields ats-table-heading" in w.value
    ]
    assert all(f"<span>{label}</span>" in header for label in (
        "CV filename", "Job position", "CV status", "Classification", "Actions",
    ))
    rows = [w.value for w in app.get("html") if 'class="job-directory-title"' in w.value]
    assert sum(">same-name.pdf</div>" in row for row in rows) == 2
    assert any(">same-name.pdf</div>" in row and ">updated.pdf</div>" in row for row in rows)
    assert any(f">{vacancy.title}</div>" in row for row in rows)
    assert any(">Second job</div>" in row for row in rows)
    assert all(">Processing</span>" in row and ">—</span>" in row for row in rows)
    assert len([b for b in app.button if (b.key or "").startswith("view_application_")]) == 2
    app.selectbox(key="applicant_job_choice").set_value(vacancy.id).run()
    assert any(f">{vacancy.title}</div>" in w.value for w in app.get("html"))
    assert not any(">Second job</div>" in w.value for w in app.get("html"))
    app.button(key=f"download_application_{application.id}").click().run()
    chooser = app.selectbox(key=f"application_download_choice_{application.id}")
    assert set(chooser.options) == {"same-name.pdf", "updated.pdf"}
    assert [w.proto.label for w in app.get("download_button")] == ["Download"]
    app.button(key=f"remove_application_{application.id}").click().run()
    updated = next(
        doc for doc in ats.applications.list(vacancy.id)[0].documents
        if doc.original_filename == "updated.pdf"
    )
    app.selectbox(key=f"application_remove_choice_{application.id}").set_value(updated.id).run()
    app.button(key=f"confirm_remove_application_{application.id}").click().run()
    remaining = ats.applications.list(vacancy.id)[0]
    assert remaining.status == "Uploaded"
    assert [doc.original_filename for doc in remaining.documents] == ["same-name.pdf"]


def test_offline_manual_draft_editor_and_approval(ats, vacancy):
    app = page(ats, "jobs")
    open_scoring(app, vacancy)
    assert not app.exception
    assert not app.warning
    assert not any(e.label == "Technical details" for e in app.expander)
    assert not any(b.label == "View logs" for b in app.button)
    next(button for button in app.button if button.label == "Create New Draft").click().run()
    assert not app.exception
    draft = ats.criteria.history(vacancy.id)[0]
    value = CriterionInput(
        name="Java",
        category="Technical skills",
        description="Java services experience",
        requirement_type="REQUIRED",
        source_excerpt="Java services",
        weight=100,
        display_order=1,
    )
    ats.criteria.save_draft(draft.id, [value.model_dump()], draft.revision)
    app.run()
    assert not app.exception
    assert not any(e.label == "More scoring options" for e in app.expander)
    app.button(key=f"apply_quick_criteria_{draft.id}").click().run()
    assert not app.exception
    assert ats.criteria.get(draft.id).status == "APPROVED"
    assert any("Scoring is active" in item.value for item in app.caption)


def test_mocked_analysis_button_creates_unweighted_draft(ats, vacancy, monkeypatch):

    from job_hire_ai.ai.provider import AnalysisOutput
    from job_hire_ai.ai.schemas import Extraction

    monkeypatch.setattr(
        "job_hire_ai.ai.ollama_provider.OllamaProvider.check",
        lambda self: ModelStatus(True, True, self.settings.model, "Ollama connected (test)."),
    )
    extraction = Extraction.model_validate_json(
        json.dumps(
            {
                "criteria": [
                    {
                        "name": "Java",
                        "category": "Technical skills",
                        "description": "Maintain Java services",
                        "requirement_type": "REQUIRED",
                        "source_excerpt": "Java services",
                        "extraction_notes": "",
                        "uncertainty": "",
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(
        "job_hire_ai.ai.ollama_provider.OllamaProvider.analyze",
        lambda self, _: AnalysisOutput(extraction, "llama3.2:1b", "test-digest", 1),
    )
    app = page(ats, "jobs")
    open_scoring(app, vacancy)
    app.button(key=f"analyze_{vacancy.id}").click().run()
    assert not app.exception
    draft = ats.criteria.history(vacancy.id)[0]
    assert draft.status == "DRAFT" and draft.criteria[0].weight is None
    assert not app.data_editor
    assert app.button(key=f"apply_quick_criteria_{draft.id}").label == (
        "Use these criteria for scoring"
    )


def test_criteria_table_add_edit_delete_reorder(ats, vacancy):
    draft_id = ats.criteria.create_draft(vacancy.id)
    app = page(ats, "jobs")
    open_scoring(app, vacancy)
    assert not app.exception
    key = app.data_editor[0].key
    app.session_state[key] = {
        "edited_rows": {},
        "deleted_rows": [],
        "added_rows": [
            {
                "name": "Java",
                "category": "Technical skills",
                "description": "Java services",
                "requirement_type": "REQUIRED",
                "source_excerpt": "Java services",
                "weight": 60,
                "display_order": 2,
            },
            {
                "name": "Maintenance",
                "category": "Professional experience",
                "description": "Maintain Java services",
                "requirement_type": "REQUIRED",
                "source_excerpt": "maintain Java services",
                "weight": 40,
                "display_order": 1,
            },
        ],
    }
    app.run()
    assert not app.exception
    assert any(c.value == "Weights: 100 of 100% assigned." for c in app.caption)
    next(button for button in app.button if button.label == "Save Draft").click().run()
    assert not app.exception
    saved = ats.criteria.get(draft_id)
    assert [c.name for c in saved.criteria] == ["Maintenance", "Java"]
    key = app.data_editor[0].key
    app.session_state[key] = {
        "edited_rows": {0: {"name": "Java maintenance", "weight": 100}},
        "deleted_rows": [1],
        "added_rows": [],
    }
    app.run()
    assert not app.exception
    next(button for button in app.button if button.label == "Save Draft").click().run()
    assert not app.exception
    saved = ats.criteria.get(draft_id)
    assert len(saved.criteria) == 1 and saved.criteria[0].name == "Java maintenance"
    assert saved.criteria[0].weight == 100


def test_dashboard_navigates_to_unfinished_job(ats, vacancy, monkeypatch):
    import streamlit as st

    st.cache_resource.clear()
    monkeypatch.setenv("ATS_DATA_DIR", str(ats.storage.directory.parent))
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    next(button for button in app.button if button.key == f"configure_{vacancy.id}").click().run()
    assert not app.exception
    assert app.title[0].value == "Edit job"
    assert not app.header and not app.tabs
    next(button for button in app.button if button.label == "Cancel").click().run()
    assert app.title[0].value == vacancy.title
    assert app.session_state.navigation == "Dashboard"
    st.cache_resource.clear()


def test_create_job_keeps_ambiguous_extraction_in_draft(ats, monkeypatch):
    from job_hire_ai.ai.provider import AnalysisOutput
    from job_hire_ai.ai.schemas import Category, ExtractedCriterion, Extraction, RequirementType

    extracted = Extraction(criteria=[ExtractedCriterion(
        name="Technical skills", category=Category.TECHNICAL_SKILLS,
        description="Redis and Java", requirement_type=RequirementType.REQUIRED,
        source_excerpt="Redis\nJava", extraction_notes="", uncertainty="",
    )])
    monkeypatch.setattr("job_hire_ai.ai.ollama_provider.OllamaProvider.analyze",
                        lambda *_: AnalysisOutput(extracted, "test-model", "test-digest", 1))
    app = page(ats, "jobs")
    app.button(key="jobs_create").click().run()
    app.text_input(key="new_t").input("Software engineer")
    app.text_area(key="new_desc").input("Redis\nJava\nPlaying Tennis").run()
    app.button(key="new_suggest").click().run()
    assert not app.exception
    assert app.button(key="new_publish").disabled
    app.button(key="new_save_form").click().run()
    assert [r["Requirement"] for r in ats.vacancies.load_form()["rows"]] == ["Redis", "Java"]
    assert not ats.vacancies.list()


def test_edit_job_review_replaces_invented_quotes_with_literal_skills(ats, vacancy, monkeypatch):
    from job_hire_ai.ai.provider import AnalysisOutput
    from job_hire_ai.ai.schemas import Category, ExtractedCriterion, Extraction, RequirementType

    extracted = Extraction(criteria=[ExtractedCriterion(
        name=name, category=Category.TECHNICAL_SKILLS,
        description=quote, requirement_type=RequirementType.REQUIRED,
        source_excerpt=quote, extraction_notes="", uncertainty="",
    ) for name, quote in (
        ("Redis", "Redis is a key-value store."),
        ("Java", "Java is a popular programming language."),
        ("Playing Tennis", "Playing tennis is a sport."),
        ("Spring", "Spring is a framework."),
    )])
    monkeypatch.setattr("job_hire_ai.ai.ollama_provider.OllamaProvider.analyze",
                        lambda *_: AnalysisOutput(extracted, "test-model", "test-digest", 1))
    app = page(ats, "jobs")
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    app.button(key=f"configure_{vacancy.id}").click().run()
    app.text_area(key=f"edit_{vacancy.id}_desc").input("Redis\nJava\nPlaying Tennis\nSpring").run()
    app.button(key=f"edit_{vacancy.id}_suggest").click().run()
    assert not app.exception and app.button(key=f"edit_{vacancy.id}_publish").disabled
    app.button(key=f"edit_{vacancy.id}_save_form").click().run()
    rows = ats.vacancies.load_form(vacancy.id)["rows"]
    assert [r["Quote from job description"] for r in rows] == ["Redis", "Java", "Spring"]
    assert ats.vacancies.list()[0].description == vacancy.description
    assert not ats.criteria.history(vacancy.id)


def test_edit_without_valid_criteria_leaves_existing_job_untouched(ats, vacancy, pdf):
    assert ats.documents.upload_batch(vacancy.id, [("sample.pdf", pdf)])[0].success
    app = page(ats, "jobs")
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    alert = next(item for item in app.get("html") if "Scoring is paused." in item.proto.body)
    assert 'role="alert"' in alert.proto.body
    app.button(key=f"review_job_criteria_{vacancy.id}").click().run()
    assert app.session_state[f"ats_job_tabs_{vacancy.id}"] == "JD Requirements"
    app.button(key=f"configure_{vacancy.id}").click().run()
    app.text_area(key=f"edit_{vacancy.id}_desc").input("No required skills").run()
    assert not app.exception and app.button(key=f"edit_{vacancy.id}_publish").disabled
    app.button(key=f"edit_{vacancy.id}_save_form").click().run()
    assert ats.vacancies.list()[0].description == vacancy.description
    assert ats.vacancies.load_form(vacancy.id)["description"] == "No required skills"
    assert len(ats.applications.list(vacancy.id)) == 1


def test_stale_draft_shows_refresh_not_unrelated_edit_warnings(ats, vacancy):
    ats.criteria.create_draft(vacancy.id)
    ats.vacancies.edit(vacancy.id, VacancyInput(
        title=vacancy.title, description="Redis is required.", weighting_mode="DEFAULT",
    ))
    app = page(ats, "jobs")
    open_scoring(app, vacancy)
    assert not app.exception and not app.warning
    assert [
        item.value for item in app.markdown if "job description changed" in item.value
    ] == ["The job description changed. Approve updated criteria to resume."]
    assert not app.info
    assert not any("Scoring needs review" in item.value for item in app.caption)
    assert app.button(key=f"analyze_{vacancy.id}").label == "Refresh criteria"
    assert not app.button(key=f"analyze_{vacancy.id}").disabled
    app.button(key=f"analyze_{vacancy.id}").click().run()
    assert app.button(key=f"refresh_yes_{vacancy.id}").label == "Replace draft and refresh"
    assert not app.data_editor


def _checklist_draft(ats, *, manual=False):
    vacancy = ats.vacancies.create(VacancyInput(
        title="Backend engineer",
        description="Java\nRedis\nSpring",
        weighting_mode="MANUAL" if manual else "DEFAULT",
        weighting_rules="Java = 70\nRedis = 30\nSpring = 0" if manual else "",
    ))
    draft_id = ats.criteria.create_draft(vacancy.id)
    ats.criteria.save_draft(draft_id, [
        CriterionInput(
            name=name, category="Technical skills", description=name,
            requirement_type="UNCLEAR", source_excerpt=name, display_order=order,
        ).model_dump()
        for order, name in enumerate(("Java", "Redis", "Spring"), 1)
    ], 1)
    app = page(ats, "jobs")
    open_scoring(app, vacancy)
    return app, vacancy, draft_id


@pytest.mark.parametrize("manual,expected", [(False, [75, 25]), (True, [70, 30])])
def test_checklist_chooses_priorities_excludes_item_and_applies_weights(ats, manual, expected):
    app, vacancy, draft_id = _checklist_draft(ats, manual=manual)
    apply_key = f"apply_quick_criteria_{draft_id}"
    assert not any(w.label == "Set weights manually" for w in app.checkbox)
    assert sum(w.value for w in app.number_input if w.label.startswith("Weight for ")) == 100
    assert all(w.value == "Required" for w in app.segmented_control
               if w.label.startswith("Priority for "))
    assert not app.button(key=apply_key).disabled
    assert not app.data_editor
    assert not any(b.label in {"Save Draft", "Approve criteria"} for b in app.button)
    assert not any("From the job description:" in c.value for c in app.caption)
    for name, value in (("Java", "Required"), ("Redis", "Preferred")):
        next(w for w in app.segmented_control if w.label == f"Priority for {name}").set_value(value)
    next(w for w in app.button if w.proto.help == "Remove Spring").click().run()
    assert not app.exception
    assert not app.button(key=apply_key).disabled
    assert [w.value for w in app.number_input if w.label.startswith("Weight for ")] == expected
    assert not ats.job_matching.ready(vacancy.id)
    app.button(key=apply_key).click().run()
    assert not app.exception
    result = ats.criteria.get(draft_id)
    assert result.status == "APPROVED"
    assert [(r.name, r.requirement_type) for r in result.criteria] == [
        ("Java", "REQUIRED"), ("Redis", "PREFERRED"),
    ]
    assert [r.weight for r in result.criteria] == expected
    assert ats.job_matching.ready(vacancy.id)
    assert any("scoring criteria are active" in w.value for w in app.success)


def test_checklist_edits_prefilled_weights_directly_and_validates_total(ats):
    app, _, draft_id = _checklist_draft(ats)
    next(w for w in app.button if w.proto.help == "Remove Spring").click().run()

    def weight(name):
        return next(w for w in app.number_input if w.label == f"Weight for {name} (%)")

    apply_key = f"apply_quick_criteria_{draft_id}"
    assert (weight("Java").value, weight("Redis").value) == (50, 50)
    weight("Java").set_value(60).run()
    assert app.button(key=apply_key).disabled
    assert (weight("Java").value, weight("Redis").value) == (60, 50)
    next(w for w in app.button if w.label == "Reset to suggested weights").click().run()
    assert (weight("Java").value, weight("Redis").value) == (50, 50)
    weight("Java").set_value(65).run()
    weight("Redis").set_value(35).run()
    assert not app.button(key=apply_key).disabled
    app.button(key=apply_key).click().run()
    assert [row.weight for row in ats.criteria.get(draft_id).criteria] == [65, 35]


def test_checklist_add_and_remove_requirement_before_approval(ats):
    vacancy = ats.vacancies.create(VacancyInput(
        title="Backend engineer", description="Required: Java. Preferred: Redis.",
    ))
    draft_id = ats.criteria.create_draft(vacancy.id)
    ats.criteria.save_draft(draft_id, [CriterionInput(
        name="Java", category="Technical skills", description="Java",
        requirement_type="REQUIRED", source_excerpt="Required: Java.", display_order=1,
    ).model_dump()], 1)
    app = page(ats, "jobs")
    open_scoring(app, vacancy)
    assert all(w.options == ["Required", "Preferred"] for w in app.segmented_control
               if w.label.startswith("Priority for "))
    next(w for w in app.button if w.label == "Add requirement").click().run()
    next(w for w in app.text_input if w.label == "Requirement").input("Redis")
    next(w for w in app.text_area if w.label == "Exact quote from job description").input(
        "Preferred: Redis.",
    )
    next(w for w in app.button if w.label == "Add").click().run()
    assert not app.exception
    assert len(ats.criteria.get(draft_id).criteria) == 1
    next(w for w in app.segmented_control if w.label == "Priority for Redis").set_value(
        "Preferred",
    ).run()
    assert [w.value for w in app.number_input if w.label.startswith("Weight for ")] == [75, 25]
    next(w for w in app.button if w.proto.help == "Remove Java").click().run()
    assert [w.value for w in app.number_input if w.label.startswith("Weight for ")] == [100]
    app.button(key=f"apply_quick_criteria_{draft_id}").click().run()
    assert not app.exception
    approved = ats.criteria.get(draft_id)
    assert approved.status == "APPROVED"
    assert [(r.name, r.weight) for r in approved.criteria] == [("Redis", 100)]


def test_quick_review_requires_an_exact_quote(ats):
    _, vacancy, draft_id = _checklist_draft(ats)
    draft = ats.criteria.get(draft_id)
    from job_hire_ai.services.criteria_service import criterion_input

    rows = [criterion_input(r).model_dump() for r in draft.criteria]
    rows[0]["source_excerpt"] = "Java is a programming language."
    ats.criteria.save_draft(draft.id, rows, draft.revision)
    app = page(ats, "jobs")
    open_scoring(app, vacancy)
    for name in ("Java", "Redis", "Spring"):
        next(w for w in app.segmented_control if w.label == f"Priority for {name}").set_value(
            "Required",
        )
    app.run()
    apply_key = f"apply_quick_criteria_{draft_id}"
    assert app.button(key=apply_key).disabled
    assert not any(w.label == "Exact quote for Java" for w in app.text_area)
    assert any("Couldn’t verify these criteria" in w.value for w in app.caption)
    next(w for w in app.button if w.proto.help == "Remove Java").click().run()
    assert not app.button(key=apply_key).disabled


def test_quick_review_removes_redundant_skill_aliases_from_saved_draft(ats):
    vacancy = ats.vacancies.create(VacancyInput(
        title="Software engineer", description="C++\nPython\nGo\nRequired: Java.",
    ))
    draft_id = ats.criteria.create_draft(vacancy.id)
    ats.criteria.save_draft(draft_id, [
        CriterionInput(
            name=name, category=category, description=name, source_excerpt=quote,
            requirement_type="REQUIRED", display_order=index,
        ).model_dump()
        for index, (name, category, quote) in enumerate((
            ("Technical skills", "Technical skills", "C++"),
            ("Professional experience", "Professional experience", "Go"),
            ("C++", "Technical skills", "C++"),
            ("Python", "Technical skills", "Python"),
            ("Go", "Technical skills", "Go"),
            ("Java", "Technical skills", "Required: Java."),
        ), 1)
    ], 1)
    app = page(ats, "jobs")
    open_scoring(app, vacancy)
    assert [w.label for w in app.segmented_control if w.label.startswith("Priority for ")] == [
        "Priority for C++", "Priority for Python", "Priority for Go", "Priority for Java",
    ]
    assert not any("From the job description" in w.value for w in app.caption)
    assert len(ats.criteria.get(draft_id).criteria) == 6
    app.button(key=f"apply_quick_criteria_{draft_id}").click().run()
    result = ats.criteria.get(draft_id)
    assert result.status == "APPROVED"
    assert [row.name for row in result.criteria] == ["C++", "Python", "Go", "Java"]
    assert sum(row.weight for row in result.criteria) == 100


def test_checklist_keeps_tentative_choices_without_more_scoring_options(ats):
    app, _, draft_id = _checklist_draft(ats)
    java = next(w for w in app.segmented_control if w.label == "Priority for Java")
    java.set_value("Preferred").run()
    assert not app.exception
    assert not any(e.label == "More scoring options" for e in app.expander)
    assert not any(w.label == "Edit criteria manually" for w in app.button)
    assert not app.data_editor
    app.run()
    assert next(w for w in app.segmented_control if w.label == "Priority for Java").value == (
        "Preferred"
    )
    assert ats.criteria.get(draft_id).status == "DRAFT"


def test_description_edit_keeps_old_scoring_until_replacement_is_confirmed(
    ats, vacancy, pdf, monkeypatch,
):
    criteria = CriterionInput(
        name="Java", category="Technical skills", description="Java",
        requirement_type="REQUIRED", weight=100, source_excerpt="Java services", display_order=1,
    )
    draft_id = ats.criteria.create_draft(vacancy.id)
    revision = ats.criteria.save_draft(draft_id, [criteria.model_dump()], 1)
    ats.criteria.approve(draft_id, revision)
    assert ats.documents.upload_batch(vacancy.id, [("sample.pdf", pdf)])[0].success
    app = page(ats, "jobs")
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    app.button(key=f"configure_{vacancy.id}").click().run()
    app.text_area(key=f"edit_{vacancy.id}_desc").input("Redis is required.").run()
    assert app.button(key=f"edit_{vacancy.id}_publish").disabled
    assert ats.job_matching.ready(vacancy.id)
    assert ats.criteria.get(draft_id).status == "APPROVED"
    _suggest_job_criterion(monkeypatch, "Redis", "Redis is required.")
    app.button(key=f"edit_{vacancy.id}_suggest").click().run()
    next(box for box in app.checkbox if box.label.startswith("I confirm")).check().run()
    app.button(key=f"edit_{vacancy.id}_publish").click().run()
    assert not app.exception and ats.job_matching.ready(vacancy.id)
    assert not app.error, [item.value for item in app.error]
    assert ats.vacancies.list()[0].description == "Redis is required."
    current, previous = ats.criteria.history(vacancy.id)
    assert current.status == "APPROVED" and current.criteria[0].name == "Redis"
    assert previous.id == draft_id and previous.status == "SUPERSEDED"
    assert len(ats.applications.list(vacancy.id)) == 1


@pytest.mark.parametrize("fix", ["quote", "remove"])
def test_quick_quote_issue_can_be_fixed_by_removing_or_readding(ats, fix):
    _, vacancy, draft_id = _checklist_draft(ats)
    draft = ats.criteria.get(draft_id)
    from job_hire_ai.services.criteria_service import criterion_input

    records = [criterion_input(row).model_dump() for row in draft.criteria]
    records[0]["source_excerpt"] = "Java is a programming language."
    ats.criteria.save_draft(draft.id, records, draft.revision)
    app = open_scoring(page(ats, "jobs"), vacancy)
    apply_key = f"apply_quick_criteria_{draft_id}"
    assert app.button(key=apply_key).disabled
    assert not any(e.label == "More scoring options" for e in app.expander)
    next(w for w in app.button if w.proto.help == "Remove Java").click().run()
    if fix == "quote":
        next(w for w in app.button if w.label == "Add requirement").click().run()
        next(w for w in app.text_input if w.label == "Requirement").input("Java")
        quote = next(w for w in app.text_area if w.label == "Exact quote from job description")
        quote.input("Java")
        next(w for w in app.button if w.label == "Add").click().run()
    assert not app.exception
    assert not app.button(key=apply_key).disabled
    app.button(key=apply_key).click().run()
    assert not app.exception
    revised = ats.criteria.get(draft_id)
    assert revised.status == "APPROVED"
    assert [(r.name, r.source_excerpt) for r in revised.criteria] == (
        [("Redis", "Redis"), ("Spring", "Spring"), ("Java", "Java")]
        if fix == "quote" else [("Redis", "Redis"), ("Spring", "Spring")]
    )
    assert sum(r.weight for r in revised.criteria) == 100


def test_cv_diagnostics_are_only_shown_in_troubleshooting_logs(
    ats, vacancy, pdf, monkeypatch,
):
    import streamlit as st

    from job_hire_ai.services.candidate_profile_service import CandidateProfileService

    assert ats.documents.upload_batch(vacancy.id, [("sample.pdf", pdf)])[0].success
    _, items = ats.pipeline.overview(vacancy.id)
    document_id = items[0]["CV"]
    warning = "PARTIAL DETERMINISTIC EXTRACTION: synthetic diagnostic"
    profile = SimpleNamespace(
        warnings=[warning], reviews=[], extraction_version=2,
        original_extraction={"technical_skills": [{"name": "Java"}]},
    )
    previous = SimpleNamespace(
        warnings=["PARTIAL DETERMINISTIC EXTRACTION: earlier diagnostic"],
        reviews=[], extraction_version=1,
        original_extraction={"technical_skills": [{"name": "Java"}]},
    )
    monkeypatch.setattr(
        CandidateProfileService, "list",
        lambda self, vacancy_id=None, document_id=None: [profile, previous],
    )
    st.cache_resource.clear()
    monkeypatch.setenv("ATS_DATA_DIR", str(ats.storage.directory.parent))
    monkeypatch.setenv("ATS_WORKER_STARTED", "1")
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    app.sidebar.button(key="nav_jobs").click().run()
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    app.session_state[f"ats_cv_tabs_{document_id}"] = "CV Summary"
    app.run()
    assert any("This summary may be incomplete" in h.proto.body for h in app.get("html"))
    assert not any(e.label == "Technical details" for e in app.expander)
    assert not app.toggle and not app.json

    app.sidebar.button(key="nav_troubleshooting").click().run()
    app.session_state.troubleshooting_tab = "Logs"
    app.run()
    app.session_state.cv_extraction_diagnostics_open = True
    app.run()
    cv = app.selectbox(key=f"diagnostic_cv_{vacancy.id}")
    assert cv.value is None
    cv.set_value(document_id).run()
    assert not app.exception and not app.json
    app.toggle(key=f"diagnostic_cv_raw_{document_id}").set_value(True).run()
    assert not app.exception
    assert any(warning in w.value for w in app.text)
    assert not app.json
    version = app.selectbox(key=f"diagnostic_version_{document_id}")
    assert version.value == 2
    version.set_value(1).run()
    assert any("earlier diagnostic" in w.value for w in app.text)
    assert not app.json


def test_scoring_history_moves_to_logs_and_shows_changes_read_only(ats, vacancy, monkeypatch):
    import streamlit as st

    from job_hire_ai.services.criteria_service import criterion_input
    from job_hire_ai.troubleshooting_ui import _scoring_details_json

    first = ats.criteria.create_draft(vacancy.id)
    value = CriterionInput(
        name="Java", category="Technical skills", description="Java",
        requirement_type="REQUIRED", weight=100, source_excerpt="Java services", display_order=1,
    )
    revision = ats.criteria.save_draft(first, [value.model_dump()], 1)
    ats.criteria.approve(first, revision, "Reviewer A")
    second = ats.criteria.create_draft(vacancy.id)
    second_draft = ats.criteria.get(second)
    row, = second_draft.criteria
    data = criterion_input(row).model_dump()
    data["requirement_type"] = "PREFERRED"
    revision = ats.criteria.save_draft(second, [data], second_draft.revision)
    ats.criteria.approve(second, revision, "Reviewer B")
    st.cache_resource.clear()
    monkeypatch.setenv("ATS_DATA_DIR", str(ats.storage.directory.parent))
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    app.sidebar.button(key="nav_jobs").click().run()
    open_scoring(app, vacancy)
    assert not app.exception
    assert not any(e.label in {"Scoring history", "Version history"} for e in app.expander)
    assert any("Scoring is active" in w.value for w in app.caption)

    app.sidebar.button(key="nav_troubleshooting").click().run()
    app.session_state.troubleshooting_tab = "Logs"
    app.run()
    assert any(e.label == "Scoring history" for e in app.expander)
    assert not any(w.label == "Scoring version" for w in app.selectbox)
    app.session_state.scoring_history_open = True
    app.run()
    assert not app.exception
    assert any("Approved by Reviewer B" in w.value for w in app.caption)
    assert any("Java" in w.value and "Required → Preferred" in w.value for w in app.markdown)
    assert not app.code
    app.selectbox(key=f"log_version_{vacancy.id}").set_value(1).run()
    assert any("Approved by Reviewer A" in w.value for w in app.caption)
    assert not app.code
    assert not any(e.label == "Raw scoring records" for e in app.expander)
    download, = app.get("download_button")
    assert download.proto.label == "Download technical details"
    original = ats.criteria.get(first)
    export = json.loads(_scoring_details_json(original))
    assert set(export) == {"job_id", "scoring_version", "status",
                           "job_description_fingerprint", "criteria"}
    assert export["job_id"] == vacancy.id and export["scoring_version"] == 1
    assert export["job_description_fingerprint"] == original.job_description_hash
    criterion, = export["criteria"]
    assert criterion["name"] == "Java" and criterion["requirement_type"] == "REQUIRED"
    assert ats.criteria.get(second).status == "APPROVED"
    st.cache_resource.clear()


def test_failed_job_opens_central_logs_for_the_right_job(ats, vacancy, monkeypatch):
    import streamlit as st

    from job_hire_ai.ai.provider import ProviderError

    def fail(*_args):
        raise ProviderError("Local model is unavailable.")

    st.cache_resource.clear()
    monkeypatch.setenv("ATS_DATA_DIR", str(ats.storage.directory.parent))
    monkeypatch.setattr("job_hire_ai.ai.ollama_provider.OllamaProvider.analyze", fail)
    other = ats.vacancies.create(VacancyInput(title="Other job", description="Other requirements"))
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    app.sidebar.button(key="nav_jobs").click().run()
    open_scoring(app, vacancy)
    app.button(key=f"analyze_{vacancy.id}").click().run()
    assert not app.exception
    assert not ats.job_matching.ready(vacancy.id)
    assert app.button(key=f"retry_jd_{vacancy.id}").label == "Retry extraction"
    assert not app.dataframe
    app.button(key=f"criteria_logs_{vacancy.id}").click().run()
    assert not app.exception
    assert app.title[0].value == "Troubleshooting"
    job_select = app.selectbox(key="troubleshooting_log_job")
    assert job_select.value == vacancy.id
    assert any('ats-alert">Failed' in w.value for w in app.get("html"))
    assert any("Local model is unavailable." in w.value for w in app.get("html"))
    details = next(b for b in app.button if b.key.startswith("log_view_details_"))
    details.click().run()
    assert not app.exception
    assert any("Local model is unavailable." in w.value for w in app.get("html"))
    job_select.set_value(other.id).run()
    assert not app.dataframe
    assert any("No extraction runs" in item.value for item in app.info)
    st.cache_resource.clear()


@pytest.mark.parametrize("entry", ["Jobs", "Applicants"])
def test_failed_cv_opens_monitor_filtered_to_the_exact_cv(
    ats, vacancy, pdf, docx, monkeypatch, entry,
):
    import streamlit as st

    from job_hire_ai.services.pipeline_service import PipelineService

    st.cache_resource.clear()
    monkeypatch.setenv("ATS_DATA_DIR", str(ats.storage.directory.parent))
    monkeypatch.setenv("ATS_WORKER_STARTED", "1")
    other = ats.vacancies.create(VacancyInput(title="Other job", description="Other requirements"))
    assert all(r.success for r in ats.documents.upload_batch(
        vacancy.id, [("failed.pdf", pdf), ("pending.docx", docx)],
    ))
    assert ats.documents.upload_batch(other.id, [("failed.pdf", pdf)])[0].success
    _, items = ats.pipeline.overview(vacancy.id)
    failed = next(item for item in items if item["Filename"] == "failed.pdf")
    document_id = failed["CV"]
    original_overview = PipelineService.overview
    message = "Synthetic pipeline error"

    def overview(service, vacancy_id=None):
        summary, rows = original_overview(service, vacancy_id)
        for item in rows:
            if item["CV"] == document_id:
                item.update(TEXT_EXTRACTION="FAILED", TEXT_EXTRACTION_error=message)
        return summary, rows

    monkeypatch.setattr(PipelineService, "overview", overview)
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    app.sidebar.button(key="nav_jobs").click().run()
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    if entry == "Jobs":
        assert any("Processing" in caption for caption in app.radio[0].proto.captions)
        app.radio(key=f"ats_cv_radio_{vacancy.id}").set_value(document_id).run()
        key = f"candidate_pipeline_{document_id}"
    else:
        app.sidebar.button(key="nav_applicants").click().run()
        app.selectbox(key="applicant_job_choice").set_value(vacancy.id).run()
        key = f"application_pipeline_{document_id}"
        if not any(button.key == key for button in app.button):
            app.button(key=f"view_application_{failed['Application']}").click().run()
        assert app.button(key=key).label == "View processing details"
    assert not app.exception
    assert not any(message in error.value for error in app.error)
    app.button(key=key).click().run()
    assert not app.exception
    assert app.title[0].value == "Troubleshooting"
    assert app.selectbox(key="pipeline_monitor_job").value == vacancy.id
    assert any("Showing stages for" in w.value and "failed" in w.value for w in app.caption)
    assert len([w for w in app.get("html") if 'class="ats-monitor-primary"' in w.value]) == 6
    assert not any("pending.docx" in w.value for w in app.get("html"))
    app.button(key=f"pipeline_view_details_{document_id}_0").click().run()
    assert not app.exception
    assert any(message in w.value for w in app.get("html"))
    app.button(key="pipeline_clear_cv").click().run()
    assert not app.exception
    assert any("pending.docx" in w.value for w in app.get("html"))
    st.cache_resource.clear()


def test_pipeline_monitor_opens_full_details_for_the_clicked_stage(ats, monkeypatch):
    from html import escape

    message = "A partial analysis was saved. " * 15 + "<check the last page>"
    item = {
        "CV": 4, "Job": "Backend role", "Filename": "candidate.pdf",
        "TEXT_EXTRACTION": "FAILED", "TEXT_EXTRACTION_attempts": 2,
        "TEXT_EXTRACTION_error": message,
    }
    items = [item, {"CV": 8, "Job": "Backend role", "Filename": "clean.pdf"}]
    monkeypatch.setattr(
        "job_hire_ai.services.pipeline_service.PipelineService.overview",
        lambda *_: ([], items),
    )
    app = AppTest.from_string(f"""
import streamlit as st
from pathlib import Path
from job_hire_ai.runtime import Runtime
from job_hire_ai.settings import Settings
from job_hire_ai.troubleshooting_ui import troubleshooting_workspace
ats = Runtime(Settings(data_dir=Path({str(ats.storage.directory.parent)!r})))
troubleshooting_workspace(ats)
""").run()
    app.session_state.troubleshooting_tab = "Pipeline Monitor"
    app.run()
    assert not app.exception
    buttons = [b for b in app.button if b.label == "View details"]
    assert [b.key for b in buttons] == ["pipeline_view_details_4_0"]
    assert any('class="ats-job-status ats-alert">Failed' in w.value for w in app.get("html"))
    assert any(w.value == "**Attempts**" for w in app.markdown)
    assert any('class="ats-monitor-attempts">2<' in w.value for w in app.get("html"))
    assert not any(escape(message) in w.value for w in app.get("html"))
    buttons[0].click().run()
    assert not app.exception
    assert any("candidate" in w.value and "Reading CV" in w.value for w in app.markdown)
    assert any(escape(message) in w.value for w in app.get("html"))
    assert any("Failed · Attempts: 2" in w.value for w in app.caption)
    assert not any("Select a row" in w.value for w in app.caption)

    assert app.checkbox(key="pipeline_monitor_only_messages").value
    app.checkbox(key="pipeline_monitor_only_messages").uncheck().run()
    items.extend(
        {"CV": number, "Job": "Backend role", "Filename": f"extra{number}.pdf"}
        for number in range(10, 14)
    )
    app.run()
    for page_number, count in [(1, 15), (2, 15), (3, 6)]:
        assert any(w.value == f"{page_number} of 3" for w in app.caption)
        assert sum('class="ats-monitor-primary"' in w.value for w in app.get("html")) == count
        if page_number < 3:
            app.button(key="pipeline_next_page").click().run()
    app.checkbox(key="pipeline_monitor_only_messages").check().run()
    assert [b.key for b in app.button if b.label == "View details"] == [
        "pipeline_view_details_4_0",
    ]
    assert not any(b.key == "pipeline_next_page" for b in app.button)


def test_hr_pipeline_shows_live_progress_across_jobs_with_filters(ats, vacancy, pdf, monkeypatch):
    import streamlit as st
    from sqlalchemy import update

    from job_hire_ai.database.models import DocumentPipelineStage

    other = ats.vacancies.create(VacancyInput(title="QA Engineer", description="Test Java."))
    assert all(result.success for result in ats.documents.upload_batch(vacancy.id, [
        (f"Java CV {i:02}.pdf", pdf + f"\n% {i}\n".encode()) for i in range(1, 50)
    ]))
    assert ats.documents.upload_batch(other.id, [("QA CV.pdf", pdf)])[0].success
    _, items = ats.pipeline.overview(vacancy.id)
    by_name = {item["Filename"]: item["CV"] for item in items}
    with ats.db.transaction() as session:
        for i, status in ((1, "FAILED"), (2, "RUNNING"), (3, "COMPLETED")):
            session.execute(update(DocumentPipelineStage).where(
                DocumentPipelineStage.document_id == by_name[f"Java CV {i:02}.pdf"],
                DocumentPipelineStage.stage == "TEXT_EXTRACTION",
            ).values(status=status, error_summary="private diagnostic" if i == 1 else None))
        session.execute(update(DocumentPipelineStage).where(
            DocumentPipelineStage.document_id == by_name["Java CV 03.pdf"],
            DocumentPipelineStage.stage.in_(("EMBEDDING", "PROFILE_EXTRACTION",
                                             "EVIDENCE_VALIDATION")),
        ).values(status="COMPLETED"))

    def tables(app):
        return [element.proto.body for element in app.get("html")
                if element.proto.body.startswith('<div class="ats-hr-pipeline-wrap"')]

    st.cache_resource.clear()
    monkeypatch.setenv("ATS_DATA_DIR", str(ats.storage.directory.parent))
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    app.sidebar.button(key="nav_cv_pipeline").click().run()
    assert not app.exception
    assert app.title[0].value == "CV Pipeline"
    assert app.selectbox(key="hr_pipeline_job").value is None
    assert any("0 of 50 CVs scored" in element.value for element in app.markdown)
    assert "Needs review" not in app.selectbox(key="hr_pipeline_status").options
    assert "Showing 1–15 of 50 CVs" in [w.value for w in app.caption]
    cv_rows, stages = tables(app)
    assert app.expander[0].label == "Pipeline stages"
    assert app.expander[0].proto.expanded
    assert 'aria-label="Has failed CVs"' in stages and "Reading CV" in stages
    assert 'ats-pipeline-processing">47</span>' in stages
    assert 'ats-pipeline-failed">1</span>' in stages
    assert "1 / 50" in stages
    assert "QA CV.pdf" in cv_rows
    assert "Attempts" not in stages and "private diagnostic" not in cv_rows

    app.button(key="hr_pipeline_next").click().run()
    assert "Showing 16–30 of 50 CVs" in [w.value for w in app.caption]
    app.selectbox(key="hr_pipeline_job").set_value(vacancy.id).run()
    assert "Showing 1–15 of 49 CVs" in [w.value for w in app.caption]
    assert "QA CV.pdf" not in tables(app)[0]
    app.selectbox(key="hr_pipeline_status").set_value("Needs criteria").run()
    assert "Java CV 03.pdf" in tables(app)[0]
    assert "Approve job criteria to score" in tables(app)[0]
    app.selectbox(key="hr_pipeline_status").set_value("Failed").run()
    assert "Java CV 01.pdf" in tables(app)[0]
    assert "private diagnostic" not in tables(app)[0]
    app.text_input(key="hr_pipeline_query").set_value("not found").run()
    assert len(tables(app)) == 1  # Filtering the CV list does not hide stage totals.
    assert "No CVs match these filters." in [w.value for w in app.info]
    app.button(key="hr_pipeline_review_criteria").click().run()
    assert not app.exception
    assert app.title[0].value == vacancy.title
    assert app.session_state[f"ats_job_tabs_{vacancy.id}"] == "JD Requirements"
    st.cache_resource.clear()


def test_hr_pipeline_readiness_requires_approval_for_current_description(ats, vacancy):
    config_id = ats.criteria.create_draft(vacancy.id)
    value = CriterionInput(
        name="Java", category="Technical skills", description="Java",
        requirement_type="REQUIRED", weight=100, source_excerpt="Java services", display_order=1,
    )
    revision = ats.criteria.save_draft(config_id, [value.model_dump()], 1)
    assert not ats.criteria.current_approved_job_ids(ats.vacancies.list())
    ats.criteria.approve(config_id, revision)
    assert ats.criteria.current_approved_job_ids(ats.vacancies.list()) == {vacancy.id}
    ats.vacancies.edit(
        vacancy.id, VacancyInput(title=vacancy.title, description="Required: Python.")
    )
    assert not ats.criteria.current_approved_job_ids(ats.vacancies.list())


def test_hr_can_enter_valid_criteria_without_an_ai_suggestion(ats):
    app = page(ats, "jobs")
    app.button(key="jobs_create").click().run()
    app.text_input(key="new_t").input("Java engineer")
    app.text_area(key="new_desc").input("Required: Java.").run()
    app.session_state["new_criteria_0"] = {
        "edited_rows": {}, "deleted_rows": [], "added_rows": [{
            "Requirement": "Java", "Priority": "Required", "Weight (%)": 100,
            "Quote from job description": "Required: Java.",
        }],
    }
    app.run()
    next(box for box in app.checkbox if box.label.startswith("I confirm")).check().run()
    app.button(key="new_publish").click().run()
    assert not app.exception and not app.error
    job, = ats.vacancies.list()
    assert ats.job_matching.ready(job.id)


@pytest.mark.parametrize("view", ["jobs", "dashboard"])
def test_job_lists_show_one_status_without_changing_lifecycle(ats, vacancy, view):
    values = VacancyInput(title="Ready job", description="Required: Redis.")
    required = CriterionInput(
        name="Redis", category="Technical skills", description="Redis", requirement_type="REQUIRED",
        weight=100, source_excerpt="Required: Redis.", display_order=1,
    )
    ready = ats.vacancies.publish(values, [required])
    archived = ats.vacancies.create(VacancyInput(title="Archived job", description="No criteria."))
    ats.vacancies.set_status(archived.id, "Archived")

    def labels(app):
        return [w.proto.body for w in app.get("html") if "ats-job-listing-status" in w.proto.body]

    app = page(ats, view)
    rows = labels(app)
    assert len(rows) == 3
    assert all(row.count('class="ats-job-status ') == 1 for row in rows)
    assert all(sum(f">{status}<" in row for row in rows) == 1
               for status in ("Active", "Needs criteria", "Archived"))
    # An approval for an earlier description must not hide a job's readiness warning.
    ats.vacancies.edit(
        ready.id, VacancyInput(title=ready.title, description="Required: Redis and Java."),
    )
    app.run()
    assert sum("Needs criteria" in row for row in labels(app)) == 2
    assert all(">Active<" not in row for row in labels(app))
    assert {job.id for job in ats.vacancies.list("Active")} == {vacancy.id, ready.id}
