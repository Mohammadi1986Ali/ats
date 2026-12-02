"""Upgraded workers recover pre-fix JSON failures once, without CLI intervention."""

from sqlalchemy import select

from job_hire_ai.database.models import CandidateDocument, DocumentPipelineStage
from job_hire_ai.services.pipeline_service import PipelineService
from job_hire_ai.storage import MISSING_FILE_MESSAGE
from job_hire_ai.workers.automatic_profile_recovery import (
    RECOVERY_VERSION,
    recover_legacy_profiles_once,
    recover_restored_profiles,
)
from tests.cv_fixtures import mock_provider


def prepare(ats, vacancy, pdf):
    assert ats.documents.upload_batch(vacancy.id, [("previous.pdf", pdf)])[0].success
    assert ats.pipeline.process_next()
    with ats.db.transaction() as session:
        document_id = session.scalar(select(CandidateDocument.id))
        stages = {
            row.stage: row for row in session.scalars(
                select(DocumentPipelineStage).where(
                    DocumentPipelineStage.document_id == document_id
                )
            )
        }
        stages["EMBEDDING"].status = "COMPLETED"
        return document_id


def stage(ats, document_id, name):
    with ats.db.transaction() as session:
        return session.scalar(
            select(DocumentPipelineStage).where(
                DocumentPipelineStage.document_id == document_id,
                DocumentPipelineStage.stage == name,
            )
        )


def test_restored_original_resumes_profile_processing_without_reupload(ats, vacancy, pdf):
    doc_id = prepare(ats, vacancy, pdf)
    with ats.db.transaction() as session:
        key = session.get(CandidateDocument, doc_id).storage_key
        row = session.scalar(select(DocumentPipelineStage).where(
            DocumentPipelineStage.document_id == doc_id,
            DocumentPipelineStage.stage == "PROFILE_EXTRACTION",
        ))
        row.status, row.attempts, row.error_summary = "FAILED", 6, MISSING_FILE_MESSAGE

    original = ats.storage.path(key)
    original.unlink()
    assert recover_restored_profiles(ats.db, ats.storage) == {}
    original.write_bytes(pdf)
    assert recover_restored_profiles(ats.db, ats.storage) == {doc_id: "Requeued"}
    assert recover_restored_profiles(ats.db, ats.storage) == {}

    ats.cv_analysis.provider = mock_provider()
    worker = PipelineService(
        ats.db, ats.documents, ats.pipeline.data_dir,
        profile_extraction_enabled=True, profile_analyzer=ats.cv_analysis,
    )
    assert worker.process_profile_next()
    assert stage(ats, doc_id, "PROFILE_EXTRACTION").status == "COMPLETED"
    assert len(ats.profiles.list(document_id=doc_id)) == 1
    assert ats.documents.download(doc_id)[1] == pdf


def test_automatic_legacy_recovery_only_once(ats, vacancy, pdf, tmp_path):
    doc_id = prepare(ats, vacancy, pdf)
    with ats.db.transaction() as session:
        profile = session.scalar(
            select(DocumentPipelineStage).where(
                DocumentPipelineStage.document_id == doc_id,
                DocumentPipelineStage.stage == "PROFILE_EXTRACTION",
            )
        )
        profile.status = "FAILED"
        profile.attempts = 3
        profile.error_summary = (
            "CV extraction could not produce complete valid structured output "
            "within bounded retries for source splitting."
        )
    directory = tmp_path / "recover"
    assert recover_legacy_profiles_once(
        ats.db, directory, fallback_enabled=True
    ) == {doc_id: "Requeued"}
    assert stage(ats, doc_id, "PROFILE_EXTRACTION").status == "PENDING"
    assert stage(ats, doc_id, "EMBEDDING").status == "COMPLETED"
    assert (directory / f".{RECOVERY_VERSION}.done").exists()
    with ats.db.transaction() as session:
        profile = session.scalar(
            select(DocumentPipelineStage).where(
                DocumentPipelineStage.document_id == doc_id,
                DocumentPipelineStage.stage == "PROFILE_EXTRACTION",
            )
        )
        profile.status = "FAILED"
        profile.error_summary = "Same bad JSON again"
    assert recover_legacy_profiles_once(
        ats.db, directory, fallback_enabled=True
    ) == {}
    assert stage(ats, doc_id, "PROFILE_EXTRACTION").status == "FAILED"


def test_recovery_refuses_other_failures_and_respects_disabled_mode(
    ats, vacancy, pdf, tmp_path
):
    doc_id = prepare(ats, vacancy, pdf)
    with ats.db.transaction() as session:
        profile = session.scalar(
            select(DocumentPipelineStage).where(
                DocumentPipelineStage.document_id == doc_id,
                DocumentPipelineStage.stage == "PROFILE_EXTRACTION",
            )
        )
        profile.status = "FAILED"
        profile.error_summary = "Uploaded CV has no readable text"
    directory = tmp_path / "disabled"
    assert not recover_legacy_profiles_once(
        ats.db, directory, fallback_enabled=False
    )
    assert not (directory / f".{RECOVERY_VERSION}.done").exists()
    assert not recover_legacy_profiles_once(
        ats.db, directory, fallback_enabled=True
    )
    assert stage(ats, doc_id, "PROFILE_EXTRACTION").status == "FAILED"


def test_upgraded_worker_requeues_missing_model_failure_once(ats, vacancy, pdf, tmp_path):
    doc_id = prepare(ats, vacancy, pdf)
    with ats.db.transaction() as session:
        row = session.scalar(
            select(DocumentPipelineStage).where(
                DocumentPipelineStage.document_id == doc_id,
                DocumentPipelineStage.stage == "PROFILE_EXTRACTION",
            )
        )
        row.status = "FAILED"
        row.attempts = 3
        row.error_summary = "Model missing. Run: ollama pull qwen2.5:0.5b"
    marker_dir = tmp_path / "missing_model_recovery"
    assert recover_legacy_profiles_once(
        ats.db, marker_dir, fallback_enabled=True
    ) == {doc_id: "Requeued"}
    assert stage(ats, doc_id, "PROFILE_EXTRACTION").status == "PENDING"
    assert stage(ats, doc_id, "EMBEDDING").status == "COMPLETED"
    assert recover_legacy_profiles_once(
        ats.db, marker_dir, fallback_enabled=True
    ) == {}


def test_worker_recovers_previous_1131_second_ollama_timeout(ats, vacancy, pdf, tmp_path):
    doc_id = prepare(ats, vacancy, pdf)
    with ats.db.transaction() as session:
        row = session.scalar(
            select(DocumentPipelineStage).where(
                DocumentPipelineStage.document_id == doc_id,
                DocumentPipelineStage.stage == "PROFILE_EXTRACTION",
            )
        )
        row.status = "FAILED"
        row.attempts = 2
        row.error_summary = (
            "Ollama timed out or disconnected. Check the local service; "
            "CPU inference may need a higher OLLAMA_TIMEOUT. "
            "No generated extraction was saved."
        )
    folder = tmp_path / "timed_out"
    assert recover_legacy_profiles_once(
        ats.db, folder, fallback_enabled=True
    ) == {doc_id: "Requeued"}
    assert stage(ats, doc_id, "PROFILE_EXTRACTION").status == "PENDING"
    assert stage(ats, doc_id, "EMBEDDING").status == "COMPLETED"
    assert recover_legacy_profiles_once(
        ats.db, folder, fallback_enabled=True
    ) == {}
