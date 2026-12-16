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
    assert [metric.value for metric in app.metric] == ["0", "0"]
    assert any("Create a job" in info.value for info in app.info)
    assert any(button.label == "New job" for button in app.button)


def test_create_and_edit_vacancy_ui(ats, monkeypatch):
    configured = []
    monkeypatch.setattr(
        "job_hire_ai.ui._configure_jd_weighting",
        lambda _ats, vacancy_id, **_kwargs: configured.append(vacancy_id),
    )
    app = page(ats, "jobs")
    app.button(key="jobs_create").click().run()
    assert [heading.value for heading in app.title] == ["New job"]
    app.text_input(key="new_t").input("Senior Java Developer")
    app.text_input(key="new_d").input("Engineering")
    app.text_area(key="new_desc").input("Develop Java applications.")
    next(button for button in app.button if button.label == "Create vacancy").click().run()
    assert not app.exception
    vacancy = ats.vacancies.list()[0]
    assert [heading.value for heading in app.title] == ["Jobs"]
    assert vacancy.title == "Senior Java Developer"
    assert configured == [vacancy.id]
    assert not app.warning
    app.button(key="jobs_create").click().run()
    assert not app.text_input(key="new_t").value
    assert not app.text_input(key="new_d").value
    assert not app.text_area(key="new_desc").value
    app.button(key="jobs_back").click().run()
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    assert app.title[0].value == vacancy.title
    app.button(key=f"configure_{vacancy.id}").click().run()
    assert [heading.value for heading in app.title] == ["Edit job"]
    assert not app.radio and not app.tabs and not app.expander
    assert app.text_input(key=f"edit_{vacancy.id}_t").value == vacancy.title
    assert app.text_area(key=f"edit_{vacancy.id}_desc").value == vacancy.description
    app.text_input(key=f"edit_{vacancy.id}_t").input("Lead Java Developer")
    next(button for button in app.button if button.label == "Save changes").click().run()
    assert not app.exception
    assert ats.vacancies.list()[0].title == "Lead Java Developer"
    assert app.title[0].value == "Lead Java Developer"
    assert app.success[0].value == "Job updated."
    assert configured == [vacancy.id]  # No scoring/model step when saving details.
    next(button for button in app.button if button.label == "Archive vacancy").click().run()
    assert not app.exception
    assert ats.vacancies.list()[0].status == "Archived"
    next(button for button in app.button if button.label == "Reactivate vacancy").click().run()
    assert not app.exception
    assert ats.vacancies.list()[0].status == "Active"


def test_created_job_with_incomplete_scoring_setup_remains_visible(ats, monkeypatch):
    def fail_setup(*_args, **_kwargs):
        raise ATSError("Model offline.")

    monkeypatch.setattr("job_hire_ai.ui._configure_jd_weighting", fail_setup)
    app = page(ats, "jobs")
    app.button(key="jobs_create").click().run()
    app.text_input(key="new_t").input("Java Developer")
    app.text_area(key="new_desc").input("Develop Java applications.")
    next(button for button in app.button if button.label == "Create vacancy").click().run()
    assert [heading.value for heading in app.title] == ["Jobs"]
    assert any("Criteria extraction couldn’t finish" in warning.value for warning in app.warning)
    vacancy = ats.vacancies.list()[0]
    open_scoring(app, vacancy)
    assert app.button(key=f"retry_jd_{vacancy.id}").label == "Retry extraction"


def test_weighting_modes_only_show_manual_fields_when_needed(ats):
    app = page(ats, "jobs")
    app.button(key="jobs_create").click().run()
    mode_key = "new_weighting_mode"
    rules_key = "new_weight_rules"
    assert app.radio(key=mode_key).value == "Automatic (recommended)"
    assert not any(field.key == rules_key for field in app.text_area)

    app.text_input(key="new_t").input("Screening demo").run()
    app.text_area(key="new_desc").input("Write Java applications.").run()
    app.radio(key=mode_key).set_value("Manual").run()
    assert app.text_input(key="new_t").value == "Screening demo"
    assert app.text_area(key=rules_key).value == ""
    app.text_area(key=rules_key).input("Java = 80").run()
    next(button for button in app.button if button.label == "Create vacancy").click().run()
    assert not ats.vacancies.list()
    assert any("totaling exactly 100%" in error.value for error in app.error)

    app.radio(key=mode_key).set_value("Automatic (recommended)").run()
    assert not any(field.key == rules_key for field in app.text_area)
    app.radio(key=mode_key).set_value("Manual").run()
    assert app.text_area(key=rules_key).value == "Java = 80"
    app.text_area(key=rules_key).input("Java = 100").run()
    next(button for button in app.button if button.label == "Create vacancy").click().run()
    assert not app.exception
    vacancy = ats.vacancies.list()[0]
    assert vacancy.weighting_mode == "MANUAL"
    assert vacancy.weighting_rules == "Java = 100"
    assert [heading.value for heading in app.title] == ["Jobs"]
    app.button(key="jobs_create").click().run()
    assert app.radio(key=mode_key).value == "Automatic (recommended)"
    app.radio(key=mode_key).set_value("Manual").run()
    assert app.text_area(key=rules_key).value == ""
    app.button(key="jobs_back").click().run()
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    app.button(key=f"configure_{vacancy.id}").click().run()
    app.text_input(key=f"edit_{vacancy.id}_d").input("Engineering")
    next(b for b in app.button if b.label == "Save changes").click().run()
    assert not app.exception
    assert ats.vacancies.list()[0].weighting_rules == "Java = 100"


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
    assert "Create a vacancy" in app.info[0].value


def test_candidate_details_and_removal_ui(ats, vacancy, pdf):
    ats.documents.upload_batch(vacancy.id, [("cv.pdf", pdf)])
    app = page(ats, "candidates")
    assert not app.exception
    assert app.get("download_button")
    next(box for box in app.checkbox if box.label == "Preview CV").check().run()
    assert not app.exception
    assert any(element.value == "**1 of 1**" for element in app.markdown)
    assert next(button for button in app.button if button.label == "Previous").disabled
    assert next(button for button in app.button if button.label == "Next").disabled
    next(box for box in app.checkbox if "confirm permanent" in box.label).check().run()
    next(button for button in app.button if button.label == "Remove application").click().run()
    assert not app.exception
    assert ats.applications.list()[0].status == "Removed"
    assert not list(ats.storage.directory.iterdir())


def test_docx_preview_ui(ats, vacancy, docx):
    ats.documents.upload_batch(vacancy.id, [("cv.docx", docx)])
    app = page(ats, "candidates")
    next(box for box in app.checkbox if box.label == "Preview CV").check().run()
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
    app.button(key=f"open_job_{vacancy.id}").click().run()
    assert not app.exception
    assert app.title[0].value == vacancy.title
    assert [button.label for button in app.sidebar.button] == menu
    assert [tab.label for tab in app.tabs] == [
        "Candidates (0)", "JD Requirements", "Analytics",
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
    assert app.title[0].value == "Applicants"
    assert [tab.label for tab in app.tabs] == [
        "Applications", "HR Candidate Review", "CV Analysis",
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
    assert not any(b.label == "Check Ollama connection" for b in app.button)
    app.sidebar.button(key="nav_troubleshooting").click().run()
    assert not app.exception
    assert app.title[0].value == "Troubleshooting"
    assert [tab.label for tab in app.tabs] == ["Model connection", "Pipeline Monitor", "Logs"]
    app.button(key="check_ollama_connection").click().run()
    assert any("Ollama disconnected" in warning.value for warning in app.warning)
    app.session_state.troubleshooting_tab = "Pipeline Monitor"
    app.run()
    assert any("Reading CV" == row.value for row in app.markdown)
    st.cache_resource.clear()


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
    app.button(key=f"open_manual_editor_{draft.id}").click().run()
    next(button for button in app.button if button.label == "Save Draft").click().run()
    assert not app.exception
    next(box for box in app.checkbox if "I checked" in box.label).check().run()
    next(button for button in app.button if button.label == "Approve criteria").click().run()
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
    app.text_area(key="new_desc").input("Redis\nJava\nPlaying Tennis")
    next(button for button in app.button if button.label == "Create vacancy").click().run()
    assert not app.exception
    assert [heading.value for heading in app.title] == ["Jobs"]
    assert any("review the draft" in warning.value for warning in app.warning)
    vacancy, = ats.vacancies.list()
    draft, = ats.criteria.history(vacancy.id)
    assert draft.status == "DRAFT"
    assert [row.name for row in draft.criteria] == ["Redis", "Java"]
    assert not ats.job_matching.ready(vacancy.id)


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
    app.text_area(key=f"edit_{vacancy.id}_desc").input("Redis\nJava\nPlaying Tennis\nSpring")
    next(b for b in app.button if b.label == "Save changes").click().run()
    assert not app.exception
    assert app.title[0].value == vacancy.title
    assert app.success[0].value == "Job updated."
    assert app.session_state[f"ats_job_tabs_{vacancy.id}"] == "JD Requirements"
    assert not ats.criteria.history(vacancy.id) and not ats.job_analysis.runs(vacancy.id)
    assert not ats.job_matching.ready(vacancy.id)
    assert any("Scoring needs review" in item.value for item in app.caption)
    app.button(key=f"analyze_{vacancy.id}").click().run()
    assert not app.exception
    draft, = ats.criteria.history(vacancy.id)
    assert [(r.name, r.evidence_status) for r in draft.criteria] == [
        ("Redis", "VERIFIED"), ("Java", "VERIFIED"), ("Spring", "VERIFIED"),
    ]
    assert not ats.job_matching.ready(vacancy.id)


def test_edit_job_without_criteria_reports_saved_but_not_activated(ats, vacancy):
    app = page(ats, "jobs")
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    app.button(key=f"configure_{vacancy.id}").click().run()
    app.text_area(key=f"edit_{vacancy.id}_desc").input("No required skills")
    next(b for b in app.button if b.label == "Save changes").click().run()
    assert not app.exception and not app.warning
    assert app.success[0].value == "Job updated."
    assert any("Scoring is off" in info.value for info in app.info)
    assert not any(b.label == "Suggest scoring criteria" for b in app.button)
    assert not any(b.label == "Retry extraction" for b in app.button)
    assert not ats.job_matching.ready(vacancy.id)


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
    assert app.button(key=apply_key).disabled
    assert not app.data_editor
    assert not any(b.label in {"Save Draft", "Approve criteria"} for b in app.button)
    assert not any("From the job description:" in c.value for c in app.caption)
    for name, value in (("Java", "Required"), ("Redis", "Preferred"), ("Spring", "Ignore")):
        next(w for w in app.segmented_control if w.label == f"Priority for {name}").set_value(value)
    app.run()
    assert not app.exception
    assert not app.button(key=apply_key).disabled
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
    next(w for w in app.text_area if w.label == "Exact quote for Java").input("Java").run()
    assert not app.button(key=apply_key).disabled


def test_manual_editor_replaces_checklist_without_losing_tentative_choices(ats):
    app, _, draft_id = _checklist_draft(ats)
    def java(app):
        return next(w for w in app.segmented_control if w.label == "Priority for Java")

    java(app).set_value("Required").run()
    app.button(key=f"open_manual_editor_{draft_id}").click().run()
    assert not app.exception
    assert app.data_editor
    assert not any(w.label.startswith("Priority for ") for w in app.segmented_control)
    assert not any(b.label == "Use these criteria for scoring" for b in app.button)
    app.button(key=f"back_to_review_{draft_id}").click().run()
    assert not app.exception
    assert not app.data_editor
    assert java(app).value == "Required"
    assert ats.criteria.get(draft_id).status == "DRAFT"


def test_metadata_edit_preserves_active_scoring_and_description_edit_pauses_it(ats, vacancy):
    criteria = CriterionInput(
        name="Java", category="Technical skills", description="Java",
        requirement_type="REQUIRED", weight=100, source_excerpt="Java services", display_order=1,
    )
    draft_id = ats.criteria.create_draft(vacancy.id)
    revision = ats.criteria.save_draft(draft_id, [criteria.model_dump()], 1)
    ats.criteria.approve(draft_id, revision)
    assert ats.job_matching.ready(vacancy.id)
    app = page(ats, "jobs")
    app.button(key=f"jobs_view_{vacancy.id}").click().run()
    app.button(key=f"configure_{vacancy.id}").click().run()
    app.text_input(key=f"edit_{vacancy.id}_t").input("Different title")
    app.text_input(key=f"edit_{vacancy.id}_d").input("Engineering")
    next(button for button in app.button if button.label == "Save changes").click().run()
    assert not app.exception
    assert ats.job_matching.ready(vacancy.id)
    assert [item.id for item in ats.criteria.history(vacancy.id)] == [draft_id]
    assert not ats.job_analysis.runs(vacancy.id)
    app.button(key=f"configure_{vacancy.id}").click().run()
    app.text_area(key=f"edit_{vacancy.id}_desc").input("Redis is required.")
    next(button for button in app.button if button.label == "Save changes").click().run()
    assert not app.exception
    assert not ats.job_matching.ready(vacancy.id)
    assert ats.criteria.get(draft_id).status == "APPROVED"  # History is retained.
    assert not ats.job_analysis.runs(vacancy.id)
    assert app.button(key=f"analyze_{vacancy.id}").label == "Suggest scoring criteria"


@pytest.mark.parametrize("fix", ["quote", "remove"])
def test_manual_quote_issue_can_be_fixed_or_removed_in_place(ats, fix):
    _, vacancy, draft_id = _checklist_draft(ats)
    draft = ats.criteria.get(draft_id)
    from job_hire_ai.services.criteria_service import criterion_input

    records = [criterion_input(row).model_dump() for row in draft.criteria]
    records[0]["source_excerpt"] = "Java is a programming language."
    records[0]["weight"] = 0
    records[1]["weight"] = 100
    records[2]["weight"] = 0
    ats.criteria.save_draft(draft.id, records, draft.revision)
    app = open_scoring(page(ats, "jobs"), vacancy)
    app.button(key=f"open_manual_editor_{draft_id}").click().run()
    assert not app.exception
    assert app.button(key=f"approve_{draft_id}").disabled
    assert not any(w.label == "Reviewer name or ID" for w in app.text_input)
    assert not any(w.label == "Approval details" for w in app.expander)
    if fix == "quote":
        next(w for w in app.text_area if w.label == "Fix quote for Java").input("Java").run()
    else:
        next(w for w in app.checkbox if w.label == "Remove Java from the draft").check().run()
    app.button(key=f"save_draft_{draft_id}").click().run()
    assert not app.exception
    assert any(w.label == "Reviewer name or ID" for w in app.text_input)
    revised = ats.criteria.get(draft_id)
    assert revised.status == "DRAFT"
    assert [(r.name, r.source_excerpt) for r in revised.criteria] == (
        [("Java", "Java"), ("Redis", "Redis"), ("Spring", "Spring")]
        if fix == "quote" else [("Redis", "Redis"), ("Spring", "Spring")]
    )
    next(w for w in app.checkbox if w.label.startswith("I checked")).check().run()
    assert not app.button(key=f"approve_{draft_id}").disabled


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
    assert app.dataframe[0].value.iloc[0]["Status"] == "FAILED"
    assert app.dataframe[0].value.iloc[0]["Error"] == "Local model is unavailable."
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
        app.button(key=f"upload_{vacancy.id}").click().run()
        key = f"application_pipeline_{document_id}"
        if not any(button.key == key for button in app.button):
            selection = next(w for w in app.selectbox if w.label == "View application")
            selection.set_value(next(
                a for a in ats.applications.list(vacancy.id) if a.id == failed["Application"]
            )).run()
        assert any("failed.pdf · Failed" == section.label for section in app.expander)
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
    assert "Showing 1–15 of 50 CVs" in [w.value for w in app.caption]
    stages, cv_rows = tables(app)
    assert "<th scope=\"row\">Reading CV</th><td>47</td><td>1</td><td>1</td><td>1</td>" in stages
    assert "QA CV.pdf" in cv_rows
    assert "Attempts" not in stages and "private diagnostic" not in cv_rows

    app.button(key="hr_pipeline_next").click().run()
    assert "Showing 16–30 of 50 CVs" in [w.value for w in app.caption]
    app.selectbox(key="hr_pipeline_job").set_value(vacancy.id).run()
    assert "Showing 1–15 of 49 CVs" in [w.value for w in app.caption]
    assert "QA CV.pdf" not in tables(app)[1]
    app.selectbox(key="hr_pipeline_status").set_value("Needs criteria").run()
    assert "Java CV 03.pdf" in tables(app)[1]
    assert "Approve job criteria to score" in tables(app)[1]
    app.selectbox(key="hr_pipeline_status").set_value("Failed").run()
    assert "Java CV 01.pdf" in tables(app)[1]
    assert "private diagnostic" not in tables(app)[1]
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
