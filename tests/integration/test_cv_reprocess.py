from unittest.mock import Mock

import pytest
from sqlalchemy import func, select

from job_hire_ai.ai.literal_cv_fallback import extract_literal_skills
from job_hire_ai.ai.provider import AnalysisOutput, ModelStatus
from job_hire_ai.ai.schemas import CriterionInput
from job_hire_ai.database.models import CandidateScoreSnapshot, CVAnalysisJob, DocumentPipelineStage
from job_hire_ai.errors import ATSError
from job_hire_ai.schemas import VacancyInput
from job_hire_ai.services.pipeline_service import PipelineService
from tests.cv_fixtures import pdf_bytes
from tests.integration.test_phase32_embeddings import FakeEmbedder
from tests.integration.test_ui import page


def _setup(ats):
    job_data = VacancyInput(title="Java developer", description="Required: Java.")
    job = ats.vacancies.publish(job_data, [
        CriterionInput(name="Java", category="Technical skills", description="Java",
                       source_excerpt="Required: Java.", requirement_type="REQUIRED",
                       weight=100, display_order=1),
    ])
    content = pdf_bytes("SKILLS\nJava and SQL experience.")
    assert ats.documents.upload_batch(job.id, [("test.pdf", content)])[0].success
    provider = Mock()
    model = ats.ollama_settings.model
    provider.check.return_value = ModelStatus(True, True, model, "Fixture", "test-digest")
    provider.analyze_cv.side_effect = lambda segments, **_: AnalysisOutput(
        extract_literal_skills(segments), model, "test-digest", 1,
    )
    ats.cv_analysis.provider = provider
    pipeline = PipelineService(
        ats.db, ats.documents, ats.pipeline.data_dir, embeddings_enabled=True,
        embedder=FakeEmbedder(), profile_extraction_enabled=True,
        profile_analyzer=ats.cv_analysis, evidence_validation_enabled=True,
        matching_enabled=True, scoring_enabled=True,
    )
    _drain(pipeline)
    _, rows = pipeline.overview(job.id)
    assert rows[0]["SCORING"] == "COMPLETED"
    return job, rows[0]["CV"], content, pipeline, provider


def _drain(pipeline):
    for _ in range(20):
        if not pipeline.process_next():
            return
    pytest.fail("CV pipeline failed to drain")


def test_reprocess_preserves_original_and_creates_new_profile_and_score(ats):
    job, document_id, content, pipeline, provider = _setup(ats)
    first, = ats.candidate_scoring.list_for_vacancy(job.id)
    calls = provider.analyze_cv.call_count
    pipeline.reprocess_document(document_id)
    assert ats.candidate_scoring.list_for_vacancy(job.id) == []
    assert ats.documents.download(document_id)[1] == content
    with pytest.raises(ATSError, match="already queued"):
        pipeline.reprocess_document(document_id)
    _, rows = pipeline.overview(job.id)
    assert rows[0]["TEXT_EXTRACTION"] == "PENDING"
    assert rows[0]["SCORING"] == "WAITING"
    _drain(pipeline)
    second, = ats.candidate_scoring.list_for_vacancy(job.id)
    assert second.id != first.id and second.profile_id != first.profile_id
    assert second.documented_weight == first.documented_weight
    assert provider.analyze_cv.call_count > calls
    with ats.db.transaction() as session:
        assert session.scalar(select(func.count(CandidateScoreSnapshot.id))) == 2
        force = session.scalar(
            select(CVAnalysisJob).where(CVAnalysisJob.force_reanalysis.is_(True)),
        )
        assert force is not None and not force.reused_profile
        assert not session.scalar(select(DocumentPipelineStage.force_reanalysis).where(
            DocumentPipelineStage.document_id == document_id,
            DocumentPipelineStage.stage == "PROFILE_EXTRACTION",
        ))


def test_applicant_reprocess_action_queues_only_selected_cv(ats):
    job, document_id, content, pipeline, _ = _setup(ats)
    application, = ats.applications.list(job.id)
    app = page(ats, "candidates")
    app.button(key=f"reprocess_application_{application.id}").click().run()
    assert not app.exception
    app.button(key=f"confirm_reprocess_{application.id}").click().run()
    assert not app.exception
    assert ats.documents.download(document_id)[1] == content
    _, rows = pipeline.overview(job.id)
    assert rows[0]["TEXT_EXTRACTION"] == "PENDING"
    assert ats.candidate_scoring.list_for_vacancy(job.id) == []
