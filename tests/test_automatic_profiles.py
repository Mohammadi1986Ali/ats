"""Automatic Phase 3.4 orchestration tests; no network or fabricated AI output."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from job_hire_ai.ai.provider import ModelStatus
from job_hire_ai.database.models import (
    CandidateDocument,
    CVAnalysisJob,
    DocumentPipelineStage,
    JobApplication,
)
from job_hire_ai.services.pipeline_service import PipelineService
from job_hire_ai.workers.local_lock import worker_lock
from tests.cv_fixtures import mock_provider


@dataclass
class FinishedJob:
    status: str
    error_summary: str | None = None


class FakeAnalyzer:
    def __init__(self, status="NEEDS_REVIEW", error=None):
        self.status = status
        self.error = error
        self.calls = []
        self.batch_id = 0

    def create_batch(self, vacancy_id, document_ids):
        self.calls.append((vacancy_id, list(document_ids)))
        self.batch_id += 1
        return self.batch_id

    def process_batch(self, batch_id):
        assert batch_id == self.batch_id

    def jobs(self, batch_id):
        assert batch_id == self.batch_id
        return [FinishedJob(self.status, self.error)]

    def process_automatic(self, vacancy_id, document_id):
        batch_id = self.create_batch(vacancy_id, [document_id])
        self.process_batch(batch_id)
        return self.jobs(batch_id)[0]

    def close_interrupted(self, document_ids):
        pass


def prepared_document(ats, vacancy, pdf):
    result = ats.documents.upload_batch(vacancy.id, [("profile.pdf", pdf)])
    assert result[0].success
    assert ats.pipeline.process_next()  # Existing automatic text extraction.
    with ats.db.transaction() as session:
        doc_id = session.scalar(
            select(CandidateDocument.id).where(CandidateDocument.vacancy_id == vacancy.id)
        )
        embedding = session.scalar(
            select(DocumentPipelineStage).where(
                DocumentPipelineStage.document_id == doc_id,
                DocumentPipelineStage.stage == "EMBEDDING",
            )
        )
        embedding.status = "COMPLETED"  # Existing successful embedding, without Ollama.
    return doc_id


def get_stage(ats, document_id, name):
    with ats.db.transaction() as session:
        return session.scalar(
            select(DocumentPipelineStage).where(
                DocumentPipelineStage.document_id == document_id,
                DocumentPipelineStage.stage == name,
            )
        )


def test_automatic_profile_started_after_embedding_and_left_review_separate(
    ats, vacancy, pdf,
):
    document_id = prepared_document(ats, vacancy, pdf)
    analyzer = FakeAnalyzer()
    pipeline = PipelineService(
        ats.db, ats.documents, ats.pipeline.data_dir,
        profile_extraction_enabled=True, profile_analyzer=analyzer,
    )
    assert pipeline.process_profile_next()
    assert analyzer.calls == [(vacancy.id, [document_id])]
    assert get_stage(ats, document_id, "PROFILE_EXTRACTION").status == "COMPLETED"
    assert get_stage(ats, document_id, "EVIDENCE_VALIDATION").status == "WAITING"
    assert not pipeline.process_profile_next()  # Must never reprocess a completed stage.


def test_automatic_profile_failure_is_visible_and_not_retried_forever(ats, vacancy, pdf):
    document_id = prepared_document(ats, vacancy, pdf)
    pipeline = PipelineService(
        ats.db, ats.documents, ats.pipeline.data_dir,
        profile_extraction_enabled=True,
        profile_analyzer=FakeAnalyzer("FAILED", "Model was unavailable."),
    )
    assert pipeline.process_profile_next()
    stage = get_stage(ats, document_id, "PROFILE_EXTRACTION")
    assert stage.status == "FAILED"
    assert stage.error_summary == "Model was unavailable."
    assert not pipeline.process_profile_next()


def test_interrupted_profile_is_requeued_without_rewriting_embeddings(ats, vacancy, pdf):
    document_id = prepared_document(ats, vacancy, pdf)
    with ats.db.transaction() as session:
        stage = session.scalar(
            select(DocumentPipelineStage).where(
                DocumentPipelineStage.document_id == document_id,
                DocumentPipelineStage.stage == "PROFILE_EXTRACTION",
            )
        )
        stage.status = "RUNNING"
        stage.attempts = 1
    pipeline = PipelineService(
        ats.db, ats.documents, ats.pipeline.data_dir,
        profile_extraction_enabled=True, profile_analyzer=FakeAnalyzer(),
    )
    pipeline.recover_interrupted()
    assert get_stage(ats, document_id, "PROFILE_EXTRACTION").status == "PENDING"
    assert get_stage(ats, document_id, "EMBEDDING").status == "COMPLETED"


def test_profile_waits_for_embedding_and_respects_removed_applications(ats, vacancy, pdf):
    assert ats.documents.upload_batch(vacancy.id, [("early.pdf", pdf)])[0].success
    with ats.db.transaction() as session:
        doc = session.scalar(
            select(CandidateDocument).where(CandidateDocument.vacancy_id == vacancy.id)
        )
        doc_id, application_id = doc.id, doc.application_id
    analyzer = FakeAnalyzer()
    pipeline = PipelineService(
        ats.db, ats.documents, ats.pipeline.data_dir,
        profile_extraction_enabled=True, profile_analyzer=analyzer,
    )
    assert not pipeline.process_profile_next()  # Text/embedding have not completed yet.
    assert analyzer.calls == []
    with ats.db.transaction() as session:
        session.get(JobApplication, application_id).status = "Removed"
        for stage in session.scalars(
            select(DocumentPipelineStage).where(
                DocumentPipelineStage.document_id == doc_id,
                DocumentPipelineStage.stage.in_(["TEXT_EXTRACTION", "EMBEDDING"]),
            )
        ):
            stage.status = "COMPLETED"
    assert not pipeline.process_profile_next()
    assert analyzer.calls == []


def test_profile_restart_closes_interrupted_attempt_without_creating_a_duplicate(ats, vacancy, pdf):
    document_id = prepared_document(ats, vacancy, pdf)
    batch = ats.cv_analysis.create_batch(vacancy.id, [document_id])
    with ats.db.transaction() as session:
        session.scalar(select(CVAnalysisJob).where(CVAnalysisJob.batch_id == batch)).status = (
            "ANALYZING"
        )
        stage = session.scalar(select(DocumentPipelineStage).where(
            DocumentPipelineStage.document_id == document_id,
            DocumentPipelineStage.stage == "PROFILE_EXTRACTION",
        ))
        stage.status, stage.attempts = "RUNNING", 3
    pipeline = PipelineService(
        ats.db, ats.documents, ats.pipeline.data_dir,
        profile_extraction_enabled=True, profile_analyzer=ats.cv_analysis,
    )
    pipeline.recover_interrupted()
    assert ats.cv_analysis.jobs(batch)[0].status == "FAILED"
    assert get_stage(ats, document_id, "PROFILE_EXTRACTION").status == "FAILED"
    assert not pipeline.process_profile_next()
    assert len(ats.cv_analysis.batches(vacancy.id)) == 1


def test_busy_inference_lock_does_not_consume_attempt_or_create_batch(ats, vacancy, pdf):
    document_id = prepared_document(ats, vacancy, pdf)
    pipeline = PipelineService(
        ats.db, ats.documents, ats.pipeline.data_dir,
        profile_extraction_enabled=True, profile_analyzer=ats.cv_analysis,
    )
    with worker_lock(ats.cv_analysis.lock_path):
        assert not pipeline.process_profile_next()
    stage = get_stage(ats, document_id, "PROFILE_EXTRACTION")
    assert stage.status == "PENDING" and stage.attempts == 0
    assert not ats.cv_analysis.batches(vacancy.id)


def test_profile_automatically_retries_after_ollama_recovers(ats, vacancy, pdf, monkeypatch):
    document_id = prepared_document(ats, vacancy, pdf)
    current_time = datetime(2030, 1, 1, tzinfo=UTC)
    monkeypatch.setattr("job_hire_ai.services.pipeline_service.now", lambda: current_time)
    provider = mock_provider()
    ready = provider.check.return_value
    provider.check.return_value = ModelStatus(False, False, ready.model, "Ollama disconnected")
    ats.cv_analysis.provider = provider
    pipeline = PipelineService(
        ats.db, ats.documents, ats.pipeline.data_dir,
        profile_extraction_enabled=True, profile_analyzer=ats.cv_analysis,
    )
    assert pipeline.process_profile_next()
    retry = get_stage(ats, document_id, "PROFILE_EXTRACTION")
    assert retry.status == "PENDING" and "Automatic retry scheduled" in retry.error_summary
    assert not pipeline.process_profile_next()
    provider.check.return_value = ready
    current_time += timedelta(seconds=31)
    assert pipeline.process_profile_next()
    assert get_stage(ats, document_id, "PROFILE_EXTRACTION").status == "COMPLETED"
    assert len(ats.profiles.list(document_id=document_id)) == 1
