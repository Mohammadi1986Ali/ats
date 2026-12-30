"""Exercise the normal automatic queue with real documents and deterministic inference."""

from unittest.mock import Mock
from urllib.parse import unquote

import pytest
from sqlalchemy import func, select
from streamlit.testing.v1 import AppTest

from job_hire_ai.ai.cv_schemas import ClaimStatus, EvidenceQuote, LanguageRecord
from job_hire_ai.ai.literal_cv_fallback import extract_literal_skills
from job_hire_ai.ai.provider import AnalysisOutput, ModelStatus
from job_hire_ai.ai.schemas import Category, ExtractedCriterion, Extraction, RequirementType
from job_hire_ai.database.models import CandidateScoreSnapshot, EmbeddingChunk, ProfileReviewEvent
from job_hire_ai.schemas import VacancyInput
from job_hire_ai.services.legacy_jd_activation import recover_legacy_jd_weights
from job_hire_ai.services.pipeline_service import PipelineService
from tests.cv_fixtures import pdf_bytes
from tests.integration.test_phase32_embeddings import FakeEmbedder


@pytest.mark.parametrize("count", [3, 101])
def test_upload_runs_through_jd_evidence_scoring(ats, count):
    job = ats.vacancies.create(VacancyInput(
        title="Platform engineer", description="Docker required. SQL preferred.",
    ))
    cases = (
        ("North Labs", "Platform Engineer", "Cloud: Docker, Azure", 75),
        ("South Labs", "Data Analyst", "SQL", 25),
        ("West Labs", "Programmer", "Java", 0),
    )
    docs = []
    for i in range(count):
        employer, title, stack, _ = cases[i % len(cases)]
        docs.append((f"candidate-{i}.pdf", pdf_bytes(
            f"EXPERIENCE\n{employer} - {title} - 2020 to 2023\nSKILLS\n{stack}\nCV {i}"
        )))
    assert all(result.success for result in ats.documents.upload_batch(job.id, docs))
    assert not ats.documents.upload_batch(job.id, [("duplicate.pdf", docs[0][1])])[0].success
    if count == 3:
        jd = Extraction(criteria=[
            ExtractedCriterion(
                name=name, category=Category.TECHNICAL_SKILLS,
                description=f"Experience with {name}", requirement_type=kind,
                source_excerpt=source, extraction_notes="", uncertainty="",
            )
            for name, kind, source in (
                ("Docker", RequirementType.REQUIRED, "Docker required."),
                ("SQL", RequirementType.PREFERRED, "SQL preferred."),
            )
        ])
        ats.job_analysis.provider = Mock()
        ats.job_analysis.provider.analyze.return_value = AnalysisOutput(
            jd, ats.ollama_settings.model, "fixture-digest", 1,
        )
        draft = ats.job_analysis.analyze(job.id)
        ats.criteria.activate_entered_weights(draft, mode="DEFAULT")
    else:
        assert job.id in recover_legacy_jd_weights(ats.db)

    def mocked_inference(segments, *, call_budget=None):
        extraction = extract_literal_skills(segments)
        # A small model can associate a verified Docker quote with a language.
        for segment in segments:
            if "Cloud: Docker, Azure" in segment["text"]:
                extraction.language_skills.append(LanguageRecord(
                    language="en", proficiency=None, claim_status=ClaimStatus.SUPPORTED,
                    uncertainty="", evidence=[EvidenceQuote(
                        source_excerpt="Cloud: Docker, Azure",
                        source_reference=segment["reference"],
                    )],
                ))
        return AnalysisOutput(extraction, model, "fixture-digest", 1)

    model = ats.ollama_settings.model
    provider = Mock()
    provider.check.return_value = ModelStatus(True, True, model, "Fixture", "fixture-digest")
    provider.analyze_cv.side_effect = mocked_inference
    ats.cv_analysis.provider = provider
    pipeline = PipelineService(
        ats.db, ats.documents, ats.pipeline.data_dir, embeddings_enabled=True,
        embedder=FakeEmbedder(), profile_extraction_enabled=True,
        profile_analyzer=ats.cv_analysis, evidence_validation_enabled=True,
        matching_enabled=True, scoring_enabled=True,
    )
    # Bound the drain so a stuck stage fails the test instead of hanging it.
    for _ in range(count * 7 + 10):
        if not pipeline.process_next():
            break
    else:
        pytest.fail("Automatic CV pipeline did not drain")
    assert provider.analyze_cv.call_count >= count
    _, rows = pipeline.overview(job.id)
    assert len(rows) == count
    assert all(row["SCORING"] == "COMPLETED" for row in rows), rows
    profiles = {profile.document_id: profile for profile in ats.profiles.list()}
    scores = {score.document_id: score for score in ats.candidate_scoring.list_for_vacancy(job.id)}
    batched = ats.candidate_scoring.list_for_vacancies([job.id, job.id + 100_000, job.id])
    assert {row.document_id: row.id for row in batched} == {
        document: row.id for document, row in scores.items()
    }
    assert len(profiles) == len(scores) == count
    with ats.db.transaction() as session:
        assert session.scalar(select(func.count(CandidateScoreSnapshot.id))) == count
        assert session.scalar(select(func.count(EmbeddingChunk.id))) >= count + 1

    for row in rows:
        number = int(row["Filename"].removeprefix("candidate-").removesuffix(".pdf"))
        employer, title, stack, points = cases[number % len(cases)]
        profile = profiles[row["CV"]].original_extraction
        employment = [
            (item["employer"], item["job_title"]) for item in profile["employment_history"]
        ]
        assert employment == [(employer, title)]
        assert not profile["language_skills"]
        score = scores[row["CV"]]
        assert score.documented_weight == points
        by_name = {criterion["name"]: criterion for criterion in score.criterion_breakdown}
        assert set(by_name) == {"Docker", "SQL"}
        assert sum(criterion["weight"] for criterion in by_name.values()) == 100
        for name, criterion in by_name.items():
            quotes = criterion["evidence"]
            if name in stack:
                assert len(quotes) == 1 and quotes[0]["page_number"] == 1
                assert quotes[0]["source_excerpt"] == stack
            else:
                assert quotes == []

    pipeline.recover_interrupted()
    assert not pipeline.process_next()
    if count == 3:
        docker_score = next(score for score in scores.values() if score.documented_weight == 75)
        finding = next(row for row in docker_score.criterion_breakdown if row["name"] == "Docker")
        document_id = docker_score.document_id
        ats.jd_reviews.record(
            document_id, finding["criterion_id"], finding["evidence"][0],
            "REJECT", "Fixture reviewer", "Verify independent review scoring.",
        )
        event_id = ats.hr_scores.calculate(document_id, "Fixture reviewer", "Review Docker quote.")
        with ats.db.transaction() as session:
            assert session.get(ProfileReviewEvent, event_id).corrected_value["score"] == 0
            assert session.get(CandidateScoreSnapshot, docker_score.id).documented_weight == 75
        data_dir = str(ats.pipeline.data_dir)
        for module, view in [
            ("dashboard_ui", "dashboard"), ("hr_review_ui", "candidate_review"),
            ("troubleshooting_ui", "pipeline_monitor"),
        ]:
            view_call = (
                f"{view}(runtime, runtime.vacancies.list()[0])"
                if view == "candidate_review" else f"{view}(runtime)"
            )
            ui = AppTest.from_string(f"""
from pathlib import Path
from job_hire_ai.runtime import Runtime
from job_hire_ai.settings import Settings
from job_hire_ai.{module} import {view}
runtime = Runtime(Settings(data_dir=Path({data_dir!r})))
{view_call}
""", default_timeout=30).run()
            assert not ui.exception
            if view == "dashboard":
                assert {m.label: m.value for m in ui.metric} == {"Total Jobs": "1"}
                status_chart = next(
                    element.value for element in ui.get("html")
                    if 'aria-label="CV status counts"' in element.value
                )
                assert "<strong>3</strong><span>CVs</span>" in status_chart
                assert "</i>Scored</dt><dd>3</dd>" in status_chart
                assert "</i>Processing</dt><dd>0</dd>" in status_chart
                assert "</i>Failed</dt><dd>0</dd>" in status_chart
                assert 'aria-label="Scored: 100% (3 of 3 CVs)"' in unquote(status_chart)
                ui.button(key=f"open_job_{job.id}").click().run()
                assert not ui.exception
                assert ui.title[0].value == job.title
                chart = next(
                    element.value for element in ui.get("html")
                    if 'aria-label="CV processing by stage"' in element.value
                )
                svg = unquote(chart)
                assert "3 of 3 CVs scored" in svg
                assert 'stroke="#378add"' in svg
                assert 'aria-label="Scored: 100% (3 of 3 CVs)"' in svg
                assert "<strong>3 <small>(100%)</small>" in chart
                radio_key = f"ats_cv_radio_{job.id}"
                assert len(ui.radio(key=radio_key).options) == 3
                ui.radio(key=radio_key).set_value(document_id).run()
                assert ui.radio(key=radio_key).value == document_id
                assert not ui.exception
                assert any(
                    "Reviewed by HR" in element.value and ">0 / 100<" in element.value
                    for element in ui.get("html")
                )
                evidence = next(
                    element.value for element in ui.get("html")
                    if "ats-reviewed-evidence" in element.value
                )
                assert "<h4>Docker</h4>" in evidence
                assert "<dt>Weight</dt><dd>75%</dd>" in evidence
                assert "<dt>Points earned</dt><dd>0 / 75</dd>" in evidence
                assert "<dt>Quotes excluded</dt><dd>1</dd>" in evidence
                assert ui.expander[0].label == "Original automated evidence (before HR review)"
                automated = next(
                    element.value for element in ui.get("html")
                    if "ats-original-evidence" in element.value
                )
                assert "<dt>Points earned</dt><dd>75 / 75</dd>" in automated
                assert "CV page 1" in automated
                ui.text_input(key=f"result_query_{job.id}").input("candidate-1").run()
                assert not ui.exception
                assert any("25 / 100" in element.value for element in ui.get("html"))
                assert any(
                    "<dt>Points earned</dt><dd>25 / 25</dd>" in element.value
                    for element in ui.get("html")
                )
                sql_cv = next(row["CV"] for row in rows if row["Filename"] == "candidate-1.pdf")
                assert ui.radio(key=radio_key).value == sql_cv
                ui.text_input(key=f"result_query_{job.id}").input("").run()
                assert not ui.exception
                assert ui.radio(key=radio_key).value == document_id
                ui.radio(key=radio_key).set_value(sql_cv).run()
                ui.session_state[f"ats_cv_tabs_{sql_cv}"] = "CV Summary"
                ui.run()
                assert not ui.exception
                assert not ui.json
                assert not any(e.label == "Technical details" for e in ui.expander)
                assert any(
                    'class="ats-cv-summary"' in element.value for element in ui.get("html")
                )
                ui.session_state[f"ats_cv_tabs_{sql_cv}"] = "Original CV"
                ui.run()
                assert not ui.exception
                assert any(
                    button.proto.label == "Download CV"
                    for button in ui.get("download_button")
                )
            elif view == "pipeline_monitor":
                ui.selectbox(key="pipeline_monitor_job").set_value(job.id).run()
                assert not ui.exception
                assert ui.checkbox(key="pipeline_monitor_only_messages").value
                ui.checkbox(key="pipeline_monitor_only_messages").uncheck().run()
                assert not ui.exception
                assert any("Reading CV" == row.value for row in ui.markdown)
            else:
                ui.radio(key=f"ats_cv_radio_review_{job.id}").set_value(document_id).run()
                assert not ui.exception
                score, = [
                    w.value for w in ui.get("html") if 'class="ats-cv-stats"' in w.value
                ]
                assert "<strong>0 / 100</strong><small>Reviewed by HR</small>" in score
                assert not any(m.label in {"Points to review", "Still needs review"}
                               for m in ui.metric)
                other = next(cv for cv in scores if cv != document_id)
                ui.radio(key=f"ats_cv_radio_review_{job.id}").set_value(other).run()
                assert any("<small>Calculated by ATS</small>" in w.value for w in ui.get("html"))
                ui.radio(key=f"ats_cv_radio_review_{job.id}").set_value(document_id).run()
                assert not ui.json
                assert any("ats-reviewed-evidence" in w.value for w in ui.get("html"))
                assert not any(w.label == "Update the reviewed score" for w in ui.markdown)
