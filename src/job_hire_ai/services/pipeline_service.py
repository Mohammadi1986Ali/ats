"""Durable automatic CV processing pipeline with separately gated model stages."""

import hashlib
import logging
import os
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

from sqlalchemy import or_, select, update
from sqlalchemy.orm import aliased

from job_hire_ai.ai.provider import TransientProviderError
from job_hire_ai.database.models import (
    Candidate,
    CandidateDocument,
    DocumentPipelineStage,
    DocumentTextExtraction,
    JobApplication,
    Vacancy,
    now,
)
from job_hire_ai.errors import ATSError
from job_hire_ai.services.candidate_scoring_service import CandidateScoringService
from job_hire_ai.services.embedding_service import (
    EmbeddingService,
    LocalEmbedder,
    TransientEmbeddingError,
    chunk_cv,
    chunk_jd,
    source_hash,
)
from job_hire_ai.services.evidence_validation_service import EvidenceValidationService
from job_hire_ai.services.job_matching_service import JobMatchingService
from job_hire_ai.services.semantic_matching_service import SemanticMatchingService
from job_hire_ai.text_extraction import EXTRACTOR_VERSION, ExtractedText, TextExtractor
from job_hire_ai.workers.local_lock import WorkerBusyError

logger = logging.getLogger(__name__)
MAX_STAGE_ATTEMPTS = 3
RETRY_DELAY = timedelta(seconds=30)

PIPELINE_STAGES = (
    "TEXT_EXTRACTION",
    "EMBEDDING",
    "PROFILE_EXTRACTION",
    "EVIDENCE_VALIDATION",
    "MATCHING",
    "SCORING",
    "HR_REVIEW",
)


def enqueue_document(session, document_id: int) -> None:
    """Called inside the upload transaction: no uploaded CV can miss its queue record."""
    for stage in PIPELINE_STAGES:
        session.add(
            DocumentPipelineStage(
                document_id=document_id,
                stage=stage,
                status="PENDING" if stage == "TEXT_EXTRACTION" else "WAITING",
            )
        )


def _retry_ready():
    return (
        DocumentPipelineStage.status.in_(["PENDING", "WAITING"]),
        or_(DocumentPipelineStage.completed_at.is_(None),
            DocumentPipelineStage.completed_at <= now() - RETRY_DELAY),
    )


def _previous_stage_complete(name):
    previous = aliased(DocumentPipelineStage)
    return select(previous.id).where(
        previous.document_id == DocumentPipelineStage.document_id,
        previous.stage == name, previous.status == "COMPLETED",
    ).correlate(DocumentPipelineStage).exists()


class PipelineService:
    def __init__(
        self, db, documents, data_dir: Path, *, embeddings_enabled=False,
        embedding_model="nomic-embed-text", embedding_base_url="http://127.0.0.1:11434",
        embedder=None, profile_extraction_enabled=False, profile_analyzer=None,
        evidence_validation_enabled=False, evidence_validator=None,
        matching_enabled=False, matcher=None, semantic_matcher=None,
        scoring_enabled=False, scorer=None,
    ):
        self.db, self.documents = db, documents
        self.data_dir = data_dir
        self.extractor = TextExtractor(documents.validator)
        self.embeddings_enabled = embeddings_enabled
        self.embedding_service = (
            EmbeddingService(db, embedder or LocalEmbedder(embedding_base_url, embedding_model))
            if embeddings_enabled else None
        )
        self.profile_extraction_enabled = profile_extraction_enabled
        self.profile_analyzer = profile_analyzer
        self.evidence_validation_enabled = evidence_validation_enabled
        self.evidence_validator = evidence_validator or EvidenceValidationService(db)
        self.matching_enabled = matching_enabled
        self.matcher = matcher or JobMatchingService(db)
        self.semantic_matcher = semantic_matcher or SemanticMatchingService(db, embedding_model)
        self.scoring_enabled = scoring_enabled
        self.scorer = scorer or CandidateScoringService(db)
        self._jd_embedding_failures = {}

    def ensure_worker(self, *, supervised=False) -> subprocess.Popen:
        """Start a detached local worker; an OS lock allows only one active worker.

        Invoked *after* Alembic migration validation. The worker keeps running
        independently of a Streamlit session or browser tab.
        """
        log_path = self.data_dir / "pipeline-worker.log"
        with log_path.open("ab") as log:
            # Reloading .env in the child must not change the database paired
            # with this data directory. Keep credentials out of the command line.
            env = os.environ.copy()
            env["ATS_DATABASE_URL_OVERRIDE"] = self.db.engine.url.render_as_string(
                hide_password=False,
            )
            options = {}
            if os.name == "nt":
                # Run the worker without opening a visible Python console window.
                options["creationflags"] = subprocess.CREATE_NO_WINDOW
            else:
                options["start_new_session"] = True
            try:
                return subprocess.Popen(  # noqa: S603 - fixed interpreter; no shell
                    [
                        sys.executable,
                        "-m",
                        "job_hire_ai.workers.pipeline_worker",
                        "--data-dir",
                        str(self.data_dir),
                        *(["--stop-on-stdin-close"] if supervised else []),
                    ],
                    stdin=subprocess.PIPE if supervised else subprocess.DEVNULL,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                    **options,
                )
            except OSError as exc:
                logger.warning("Unable to start pipeline worker: %s", type(exc).__name__)
                raise ATSError(
                    "Automatic text processing worker could not start. "
                    "Check data/pipeline-worker.log and restart the ATS."
                ) from exc

    def reprocess_document(self, document_id: int) -> None:
        """Queue a fresh analysis; preserve the original file and historical snapshots."""
        with self.db.transaction() as session:
            document = session.get(CandidateDocument, document_id, with_for_update=True)
            if document is None:
                raise ATSError("CV no longer exists.")
            application = session.get(JobApplication, document.application_id)
            if application is None or application.status != "Uploaded":
                raise ATSError("Only uploaded CVs can be reprocessed.")
            stages = {row.stage: row for row in session.scalars(
                select(DocumentPipelineStage)
                .where(DocumentPipelineStage.document_id == document_id)
                .order_by(DocumentPipelineStage.id).with_for_update()
            )}
            if not set(PIPELINE_STAGES) <= stages.keys():
                raise ATSError("This CV does not have a complete pipeline record.")
            if any(row.status in {"PENDING", "RUNNING"} for row in stages.values()):
                raise ATSError("This CV is already queued or processing.")
            for name in PIPELINE_STAGES:
                row = stages[name]
                row.status = "PENDING" if name == "TEXT_EXTRACTION" else "WAITING"
                row.attempts = 0
                row.started_at = row.completed_at = row.duration_ms = row.error_summary = None
                row.force_reanalysis = name == "PROFILE_EXTRACTION"

    def process_next(self) -> bool:
        """Claim one pending text stage atomically; release DB while extracting."""
        with self.db.transaction() as session:
            stage_id = session.scalar(
                select(DocumentPipelineStage.id)
                .join(CandidateDocument, DocumentPipelineStage.document_id == CandidateDocument.id)
                .join(JobApplication, CandidateDocument.application_id == JobApplication.id)
                .where(
                    DocumentPipelineStage.stage == "TEXT_EXTRACTION",
                    DocumentPipelineStage.status == "PENDING",
                    JobApplication.status == "Uploaded",
                )
                .order_by(DocumentPipelineStage.id)
                .limit(1)
            )
            if stage_id is not None:
                claimed = session.execute(
                    update(DocumentPipelineStage)
                    .where(
                        DocumentPipelineStage.id == stage_id,
                        DocumentPipelineStage.status == "PENDING",
                    )
                    .values(
                        status="RUNNING",
                        started_at=now(),
                        completed_at=None,
                        error_summary=None,
                        attempts=DocumentPipelineStage.attempts + 1,
                    )
                ).rowcount
                if not claimed:
                    return True
                document_id = session.get(DocumentPipelineStage, stage_id).document_id
        if stage_id is None:
            if self.embeddings_enabled and self.process_embedding_next():
                return True
            if self.profile_extraction_enabled and self.process_profile_next():
                return True
            if self.evidence_validation_enabled and self.process_evidence_next():
                return True
            if self.scoring_enabled and self.process_scoring_next():
                return True
            return self.process_matching_next() if self.matching_enabled else False

        started = time.perf_counter()
        error = None
        try:
            filename, data, _ = self.documents.download(document_id)
            checksum = hashlib.sha256(data).hexdigest()
            with self.db.transaction() as session:
                saved = session.scalar(
                    select(DocumentTextExtraction.id).where(
                        DocumentTextExtraction.document_id == document_id,
                        DocumentTextExtraction.checksum == checksum,
                        DocumentTextExtraction.extractor_version == EXTRACTOR_VERSION,
                    )
                )
            if saved is None:
                extracted = self.extractor.extract(filename, data)
                if not extracted.segments:
                    raise ATSError("No readable text found. Scanned PDFs require OCR.")
                with self.db.transaction() as session:
                    # A completed earlier analysis may have saved the same text concurrently.
                    saved = session.scalar(
                        select(DocumentTextExtraction.id).where(
                            DocumentTextExtraction.document_id == document_id,
                            DocumentTextExtraction.checksum == checksum,
                            DocumentTextExtraction.extractor_version == EXTRACTOR_VERSION,
                        )
                    )
                    if saved is None:
                        session.add(
                            DocumentTextExtraction(
                                document_id=document_id,
                                checksum=checksum,
                                extractor_version=EXTRACTOR_VERSION,
                                source=extracted.serialize(),
                            )
                        )
        except (ATSError, OSError, ValueError) as exc:
            error = str(exc)[:500]
        except Exception:
            logger.exception("Unexpected text-extraction failure for document %s", document_id)
            error = "Unexpected document extraction failure. Inspect the worker log."

        with self.db.transaction() as session:
            stage = session.get(DocumentPipelineStage, stage_id)
            if stage is None:
                return True  # Application removed while work was in progress.
            stage.status = "FAILED" if error else "COMPLETED"
            if not error and self.embeddings_enabled:
                embedding = session.scalar(select(DocumentPipelineStage).where(
                    DocumentPipelineStage.document_id == document_id,
                    DocumentPipelineStage.stage == "EMBEDDING",
                ))
                if embedding is not None and embedding.status == "WAITING":
                    embedding.status = "PENDING"
            stage.error_summary = error
            stage.completed_at = now()
            stage.duration_ms = round((time.perf_counter() - started) * 1000)
        return True

    def process_embedding_next(self) -> bool:
        """Process one pending CV embedding; then index an unprocessed JD."""
        if not self.embeddings_enabled:
            return False
        ready = _retry_ready()
        with self.db.transaction() as session:
            text_stage = aliased(DocumentPipelineStage)
            stage_id = session.scalar(
                select(DocumentPipelineStage.id)
                .join(text_stage, text_stage.document_id == DocumentPipelineStage.document_id)
                .join(CandidateDocument, CandidateDocument.id == DocumentPipelineStage.document_id)
                .join(JobApplication, CandidateDocument.application_id == JobApplication.id)
                .where(
                    DocumentPipelineStage.stage == "EMBEDDING",
                    *ready,
                    text_stage.stage == "TEXT_EXTRACTION",
                    text_stage.status == "COMPLETED",
                    JobApplication.status == "Uploaded",
                )
                .order_by(DocumentPipelineStage.id).limit(1)
            )
            if stage_id is not None:
                claimed = session.execute(
                    update(DocumentPipelineStage)
                    .where(
                        DocumentPipelineStage.id == stage_id,
                        _previous_stage_complete("TEXT_EXTRACTION"),
                        *ready,
                    )
                    .values(
                        status="RUNNING", started_at=now(), completed_at=None,
                        error_summary=None, attempts=DocumentPipelineStage.attempts + 1,
                    )
                ).rowcount
                if not claimed:
                    return True
                document_id = session.get(DocumentPipelineStage, stage_id).document_id
        if stage_id is None:
            return self._index_next_jd()
        started = time.perf_counter()
        error = None
        transient = False
        try:
            with self.db.transaction() as session:
                document = session.get(CandidateDocument, document_id)
                source = (
                    session.scalar(
                        select(DocumentTextExtraction)
                        .where(
                            DocumentTextExtraction.document_id == document_id,
                            DocumentTextExtraction.checksum == document.checksum,
                        )
                        .order_by(DocumentTextExtraction.id.desc()).limit(1)
                    )
                    if document is not None else None
                )
                if source is None:
                    raise ATSError("Text extraction missing; cannot embed this CV.")
                vacancy_id = document.vacancy_id
                fingerprint = source.checksum + ":" + source.extractor_version
                extracted = ExtractedText.deserialize(source.source)
            self.embedding_service.index(
                source_type="CV", vacancy_id=vacancy_id, document_id=document_id,
                source=fingerprint, chunks=chunk_cv(extracted),
            )
        except Exception as exc:
            transient = isinstance(exc, TransientEmbeddingError)
            logger.warning(
                "CV embedding failed for document %s: %s",
                document_id, type(exc).__name__,
            )
            error = (
                str(exc) if isinstance(exc, ATSError)
                else "Unexpected embedding failure; inspect the worker log."
            )[:500]
        with self.db.transaction() as session:
            stage = session.get(DocumentPipelineStage, stage_id)
            if stage is not None:
                retry = transient and stage.attempts < MAX_STAGE_ATTEMPTS
                stage.status = "PENDING" if retry else "FAILED" if error else "COMPLETED"
                stage.error_summary = f"{error} Automatic retry scheduled." if retry else error
                stage.completed_at = now()
                stage.duration_ms = round((time.perf_counter() - started) * 1000)
        return True


    def process_profile_next(self) -> bool:
        """Run existing source-verified CV analysis after embedding, without a UI click.

        An analysis that yields NEEDS_REVIEW still produced a persisted profile.
        Do not mark the later EVIDENCE_VALIDATION pipeline stage as completed:
        human review and separate evidence validation remain explicit.
        """
        if not self.profile_extraction_enabled or self.profile_analyzer is None:
            return False
        ready = _retry_ready()
        with self.db.transaction() as session:
            embedding = aliased(DocumentPipelineStage)
            stage_id = session.scalar(
                select(DocumentPipelineStage.id)
                .join(embedding, embedding.document_id == DocumentPipelineStage.document_id)
                .join(CandidateDocument, CandidateDocument.id == DocumentPipelineStage.document_id)
                .join(JobApplication, CandidateDocument.application_id == JobApplication.id)
                .where(
                    DocumentPipelineStage.stage == "PROFILE_EXTRACTION",
                    *ready,
                    embedding.stage == "EMBEDDING",
                    embedding.status == "COMPLETED",
                    JobApplication.status == "Uploaded",
                )
                .order_by(DocumentPipelineStage.id).limit(1)
            )
            if stage_id is not None:
                claimed = session.execute(
                    update(DocumentPipelineStage)
                    .where(
                        DocumentPipelineStage.id == stage_id,
                        _previous_stage_complete("EMBEDDING"),
                        *ready,
                    )
                    .values(
                        status="RUNNING", started_at=now(), completed_at=None,
                        error_summary=None, attempts=DocumentPipelineStage.attempts + 1,
                    )
                ).rowcount
                if not claimed:
                    return True
                stage = session.get(DocumentPipelineStage, stage_id)
                force_reanalysis = stage.force_reanalysis
                document = session.get(CandidateDocument, stage.document_id)
                document_id, vacancy_id = document.id, document.vacancy_id

        if stage_id is None:
            return False
        started = time.perf_counter()
        error = None
        transient = False
        review_note = None
        try:
            # CVAnalysisService already enforces strict schemas, real evidence
            # references, bounded Ollama retries, and transactional profile saving.
            job = self.profile_analyzer.process_automatic(
                vacancy_id, document_id, **({"force": True} if force_reanalysis else {}),
            )
            if job.status not in {"COMPLETED", "NEEDS_REVIEW"}:
                raise ATSError(
                    job.error_summary or "CV profile extraction failed; inspect the analysis run."
                )
            if job.status == "NEEDS_REVIEW":
                review_note = (
                    "A partial or uncertain CV profile was saved. "
                    "Inspect original source evidence; human review required."
                )
        except WorkerBusyError:
            with self.db.transaction() as session:
                stage = session.get(DocumentPipelineStage, stage_id)
                if stage is not None:
                    stage.status = "PENDING"
                    stage.attempts -= 1
                    stage.started_at = None
            return False
        except ATSError as exc:
            error = str(exc)[:500]
            transient = isinstance(exc, TransientProviderError)
        except Exception:
            logger.exception("Unexpected profile-extraction failure for document %s", document_id)
            error = "Unexpected profile extraction error; inspect the worker log."

        with self.db.transaction() as session:
            stage = session.get(DocumentPipelineStage, stage_id)
            if stage is not None:
                retry = transient and stage.attempts < MAX_STAGE_ATTEMPTS
                stage.status = "PENDING" if retry else "FAILED" if error else "COMPLETED"
                if not error:
                    stage.force_reanalysis = False
                stage.error_summary = (
                    f"{error} Automatic retry scheduled." if retry else error or review_note
                )
                stage.completed_at = now()
                stage.duration_ms = round((time.perf_counter() - started) * 1000)
        return True

    def process_evidence_next(self) -> bool:
        """Audit claims after a persisted profile exists; no automatic HR approval."""
        if not self.evidence_validation_enabled:
            return False
        with self.db.transaction() as session:
            profile_stage = aliased(DocumentPipelineStage)
            stage_id = session.scalar(
                select(DocumentPipelineStage.id)
                .join(
                    profile_stage,
                    profile_stage.document_id == DocumentPipelineStage.document_id,
                )
                .join(CandidateDocument, CandidateDocument.id == DocumentPipelineStage.document_id)
                .join(JobApplication, CandidateDocument.application_id == JobApplication.id)
                .where(
                    DocumentPipelineStage.stage == "EVIDENCE_VALIDATION",
                    DocumentPipelineStage.status.in_(["PENDING", "WAITING"]),
                    profile_stage.stage == "PROFILE_EXTRACTION",
                    profile_stage.status == "COMPLETED",
                    JobApplication.status == "Uploaded",
                )
                .order_by(DocumentPipelineStage.id)
                .limit(1)
            )
            if stage_id is not None:
                claimed = session.execute(
                    update(DocumentPipelineStage)
                    .where(
                        DocumentPipelineStage.id == stage_id,
                        _previous_stage_complete("PROFILE_EXTRACTION"),
                        DocumentPipelineStage.status.in_(["PENDING", "WAITING"]),
                    )
                    .values(
                        status="RUNNING", started_at=now(), completed_at=None,
                        error_summary=None, attempts=DocumentPipelineStage.attempts + 1,
                    )
                ).rowcount
                if not claimed:
                    return True
                document_id = session.get(DocumentPipelineStage, stage_id).document_id
        if stage_id is None:
            return False

        started = time.perf_counter()
        error = None
        issues = 0
        needs_review = False
        try:
            audit = self.evidence_validator.validate_document(document_id)
            issues = len(audit.issues)
            needs_review = getattr(audit, "needs_review", bool(audit.issues))
        except ATSError as exc:
            error = str(exc)[:500]
        except Exception:
            logger.exception("Unexpected evidence audit error for document %s", document_id)
            error = "Unexpected evidence-validation failure; inspect the worker log."
        with self.db.transaction() as session:
            stage = session.get(DocumentPipelineStage, stage_id)
            if stage is not None:
                stage.status = "FAILED" if error else "COMPLETED"
                stage.error_summary = (
                    error if error else
                    f"Evidence audit found {issues} issue(s); human review required."
                    if needs_review else None
                )
                stage.completed_at = now()
                stage.duration_ms = round((time.perf_counter() - started) * 1000)
        return True

    def process_matching_next(self) -> bool:
        """Retrieve JD/CV semantic passages automatically; preserve HR matching."""
        if not self.matching_enabled:
            return False
        with self.db.transaction() as session:
            audit_stage = aliased(DocumentPipelineStage)
            candidates = list(
                session.execute(
                    select(
                        DocumentPipelineStage.id,
                        DocumentPipelineStage.document_id,
                        CandidateDocument.vacancy_id,
                    )
                    .join(
                        audit_stage,
                        audit_stage.document_id == DocumentPipelineStage.document_id,
                    )
                    .join(
                        CandidateDocument,
                        CandidateDocument.id == DocumentPipelineStage.document_id,
                    )
                    .join(JobApplication, CandidateDocument.application_id == JobApplication.id)
                    .where(
                        DocumentPipelineStage.stage == "MATCHING",
                        DocumentPipelineStage.status.in_(["PENDING", "WAITING"]),
                        audit_stage.stage == "EVIDENCE_VALIDATION",
                        audit_stage.status == "COMPLETED",
                        JobApplication.status == "Uploaded",
                    )
                    .order_by(DocumentPipelineStage.id)
                )
            )
        for stage_id, document_id, vacancy_id in candidates:
            criteria_ready = self.matcher.ready(vacancy_id)
            semantic_ready = self.semantic_matcher.ready(vacancy_id)
            if not (criteria_ready or semantic_ready):
                continue
            with self.db.transaction() as session:
                claimed = session.execute(
                    update(DocumentPipelineStage)
                    .where(
                        DocumentPipelineStage.id == stage_id,
                        _previous_stage_complete("EVIDENCE_VALIDATION"),
                        DocumentPipelineStage.status.in_(["PENDING", "WAITING"]),
                    )
                    .values(
                        status="RUNNING", started_at=now(), completed_at=None,
                        error_summary=None, attempts=DocumentPipelineStage.attempts + 1,
                    )
                ).rowcount
            if not claimed:
                return True

            started = time.perf_counter()
            error = None
            try:
                if semantic_ready:
                    self.semantic_matcher.match_document(document_id)
                if criteria_ready:
                    self.matcher.match_document(document_id)
            except ATSError as exc:
                error = str(exc)[:500]
            except Exception:
                logger.exception("Unexpected job matching failure for document %s", document_id)
                error = "Unexpected job matching failure; inspect the worker log."

            with self.db.transaction() as session:
                stage = session.get(DocumentPipelineStage, stage_id)
                if stage is not None:
                    stage.status = "FAILED" if error else "COMPLETED"
                    stage.error_summary = error
                    stage.completed_at = now()
                    stage.duration_ms = round((time.perf_counter() - started) * 1000)
                    if not error and self.scoring_enabled and criteria_ready:
                        score_stage = session.scalar(
                            select(DocumentPipelineStage).where(
                                DocumentPipelineStage.document_id == document_id,
                                DocumentPipelineStage.stage == "SCORING",
                            )
                        )
                        if score_stage is not None and score_stage.status in (
                            "WAITING", "COMPLETED", "FAILED"
                        ):
                            score_stage.status = "PENDING"
                            score_stage.error_summary = None
            return True
        if self.matcher.requeue_stale():
            return True
        return self._requeue_stale_semantic_matches()

    def _requeue_stale_semantic_matches(self) -> bool:
        """Refresh stored similarity when current JD or CV differs from its snapshot."""
        from job_hire_ai.database.models import SemanticMatchResult

        with self.db.transaction() as session:
            completed = list(session.scalars(
                select(DocumentPipelineStage)
                .join(CandidateDocument,
                      CandidateDocument.id == DocumentPipelineStage.document_id)
                .join(JobApplication,
                      JobApplication.id == CandidateDocument.application_id)
                .where(
                    DocumentPipelineStage.stage == "MATCHING",
                    DocumentPipelineStage.status == "COMPLETED",
                    JobApplication.status == "Uploaded",
                )
            ))
            for stage in completed:
                document = session.get(CandidateDocument, stage.document_id)
                vacancy = session.get(Vacancy, document.vacancy_id)
                if not self.semantic_matcher.ready(vacancy.id):
                    continue
                source = session.scalar(
                    select(DocumentTextExtraction)
                    .where(
                        DocumentTextExtraction.document_id == document.id,
                        DocumentTextExtraction.checksum == document.checksum,
                    )
                    .order_by(DocumentTextExtraction.id.desc()).limit(1)
                )
                if source is None:
                    continue
                cv_hash = source_hash(source.checksum + ":" + source.extractor_version)
                saved = session.scalar(
                    select(SemanticMatchResult.id).where(
                        SemanticMatchResult.document_id == document.id,
                        SemanticMatchResult.jd_source_hash == source_hash(vacancy.description),
                        SemanticMatchResult.cv_source_hash == cv_hash,
                        SemanticMatchResult.embedding_model
                        == self.semantic_matcher.embedding_model,
                        SemanticMatchResult.method_version == "cosine-retrieval-v1",
                    )
                )
                if saved is None:
                    stage.status = "PENDING"
                    stage.error_summary = None
                    stage.completed_at = None
                    return True
        return False

    def process_scoring_next(self) -> bool:
        """Score the next eligible CV; an unconfigured JD cannot block other CVs."""
        if not self.scoring_enabled:
            return False
        with self.db.transaction() as session:
            match_stage = aliased(DocumentPipelineStage)
            candidates = list(session.execute(
                select(
                    DocumentPipelineStage.id,
                    DocumentPipelineStage.document_id,
                    CandidateDocument.vacancy_id,
                )
                .join(
                    match_stage,
                    match_stage.document_id == DocumentPipelineStage.document_id,
                )
                .join(
                    CandidateDocument,
                    CandidateDocument.id == DocumentPipelineStage.document_id,
                )
                .join(JobApplication, CandidateDocument.application_id == JobApplication.id)
                .where(
                    DocumentPipelineStage.stage == "SCORING",
                    DocumentPipelineStage.status.in_(["PENDING", "WAITING"]),
                    match_stage.stage == "MATCHING",
                    match_stage.status == "COMPLETED",
                    JobApplication.status == "Uploaded",
                )
                .order_by(DocumentPipelineStage.id)
            ))

        for stage_id, document_id, vacancy_id in candidates:
            # Check eligibility before claiming the stage. Otherwise the first
            # unconfigured JD can block every other CV in the queue indefinitely.
            if not self.matcher.ready(vacancy_id):
                with self.db.transaction() as session:
                    stage = session.get(DocumentPipelineStage, stage_id)
                    if stage is not None and stage.status in ("PENDING", "WAITING"):
                        stage.status = "WAITING"
                        stage.error_summary = (
                            "No activated JD criteria. Use default weighting in Job "
                            "Management or enter manual criteria; other CVs continue."
                        )
                continue

            with self.db.transaction() as session:
                claimed = session.execute(
                    update(DocumentPipelineStage)
                    .where(
                        DocumentPipelineStage.id == stage_id,
                        _previous_stage_complete("MATCHING"),
                        DocumentPipelineStage.status.in_(["PENDING", "WAITING"]),
                    )
                    .values(
                        status="RUNNING", started_at=now(), completed_at=None,
                        error_summary=None,
                        attempts=DocumentPipelineStage.attempts + 1,
                    )
                ).rowcount
            if not claimed:
                return True

            started = time.perf_counter()
            error = None
            try:
                self.scorer.score_document(document_id)
            except ATSError as exc:
                error = str(exc)[:500]
            except Exception:
                logger.exception("Unexpected scoring failure for CV %s", document_id)
                error = "Unexpected scoring failure; inspect the worker log."
            with self.db.transaction() as session:
                stage = session.get(DocumentPipelineStage, stage_id)
                if stage is not None:
                    stage.status = "FAILED" if error else "COMPLETED"
                    stage.error_summary = error
                    stage.completed_at = now()
                    stage.duration_ms = round((time.perf_counter() - started) * 1000)
            return True
        return False

    def _index_next_jd(self) -> bool:
        """Refresh changed job descriptions without blocking CV processing."""
        with self.db.transaction() as session:
            jobs = [
                (v.id, v.description)
                for v in session.scalars(
                    select(Vacancy).where(Vacancy.status == "Active").order_by(Vacancy.id)
                )
            ]
        for vacancy_id, description in jobs:
            key = (vacancy_id, source_hash(description))
            attempts, retry_at = self._jd_embedding_failures.get(key, (0, None))
            if attempts >= MAX_STAGE_ATTEMPTS or (retry_at is not None and retry_at > now()):
                continue
            if self.embedding_service.current(
                source_type="JD", vacancy_id=vacancy_id,
                document_id=None, source=description,
            ):
                continue
            try:
                self.embedding_service.index(
                    source_type="JD", vacancy_id=vacancy_id, document_id=None,
                    source=description, chunks=chunk_jd(description),
                )
                self._jd_embedding_failures.pop(key, None)
            except Exception as exc:
                logger.warning(
                    "JD embedding failed for vacancy %s: %s",
                    vacancy_id, type(exc).__name__,
                )
                next_attempt = (
                    attempts + 1 if isinstance(exc, TransientEmbeddingError) else MAX_STAGE_ATTEMPTS
                )
                self._jd_embedding_failures[key] = (
                    next_attempt,
                    now() + RETRY_DELAY,
                )
            return True
        return False

    def recover_interrupted(self, max_attempts: int = MAX_STAGE_ATTEMPTS) -> None:
        """Called after obtaining the exclusive worker lock, including after a crash."""
        interrupted_profiles = []
        with self.db.transaction() as session:
            for stage in session.scalars(
                select(DocumentPipelineStage).where(
                    DocumentPipelineStage.stage.in_(
                        ["TEXT_EXTRACTION"]
                        + (["EMBEDDING"] if self.embeddings_enabled else [])
                        + (["PROFILE_EXTRACTION"] if self.profile_extraction_enabled else [])
                        + (["EVIDENCE_VALIDATION"] if self.evidence_validation_enabled else [])
                        + (["MATCHING"] if self.matching_enabled else [])
                        + (["SCORING"] if self.scoring_enabled else [])
                    ),
                    DocumentPipelineStage.status == "RUNNING",
                )
            ):
                if stage.stage == "PROFILE_EXTRACTION":
                    interrupted_profiles.append(stage.document_id)
                if stage.attempts >= max_attempts:
                    stage.status = "FAILED"
                    stage.error_summary = "Interrupted repeatedly; manual review required."
                    stage.completed_at = now()
                else:
                    stage.status = "PENDING"
                    stage.error_summary = "Interrupted worker; automatically queued for recovery."
        if interrupted_profiles and self.profile_analyzer is not None:
            try:
                self.profile_analyzer.close_interrupted(interrupted_profiles)
            except WorkerBusyError:
                logger.info("A running CV analysis still holds the inference lock.")

    def overview(self, vacancy_id: int | None = None) -> tuple[list[dict], list[dict]]:
        """Read-only live summary and per-document status for the dashboard."""
        with self.db.transaction() as session:
            statement = (
                select(Vacancy, CandidateDocument, JobApplication, Candidate, DocumentPipelineStage)
                .join(JobApplication, JobApplication.vacancy_id == Vacancy.id)
                .join(Candidate, Candidate.id == JobApplication.candidate_id)
                .join(CandidateDocument, CandidateDocument.application_id == JobApplication.id)
                .outerjoin(
                    DocumentPipelineStage,
                    DocumentPipelineStage.document_id == CandidateDocument.id,
                )
                .where(JobApplication.status == "Uploaded")
            )
            if vacancy_id is not None:
                statement = statement.where(Vacancy.id == vacancy_id)
            entries = session.execute(statement).all()
            summary = {}
            details = {}
            for vacancy, document, application, candidate, stage in entries:
                key = (vacancy.id, document.id)
                if key not in details:
                    details[key] = {
                        "Job ID": vacancy.id,
                        "Job": vacancy.title,
                        "Application": application.id,
                        "CV": document.id,
                        "Filename": document.original_filename,
                        "Candidate name": candidate.display_name,
                    }
                if stage is None:
                    continue
                details[key][stage.stage] = stage.status
                details[key][f"{stage.stage}_error"] = stage.error_summary
                details[key][f"{stage.stage}_duration_ms"] = stage.duration_ms
                details[key][f"{stage.stage}_attempts"] = stage.attempts
                details[key][f"{stage.stage}_started_at"] = stage.started_at
                if stage.stage == "TEXT_EXTRACTION":
                    info = summary.setdefault(
                        vacancy.id,
                        {"Job ID": vacancy.id, "Job": vacancy.title, "Uploaded": 0,
                         "Queued": 0, "Extracting": 0, "Text complete": 0, "Failed": 0},
                    )
                    info["Uploaded"] += 1
                    column = {"PENDING": "Queued", "RUNNING": "Extracting",
                              "COMPLETED": "Text complete", "FAILED": "Failed"}.get(stage.status)
                    if column:
                        info[column] += 1
            result = []
            for row in details.values():
                row["Current stage"] = next(
                    (
                        label
                        for label in PIPELINE_STAGES
                        if row.get(label) in {"PENDING", "RUNNING", "FAILED"}
                    ),
                    "Ready for HR review" if row.get("SCORING") == "COMPLETED" else next(
                        (label for label in PIPELINE_STAGES[:-1] if row.get(label) == "WAITING"),
                        "Unknown",
                    ),
                )
                result.append(row)
            return list(summary.values()), result
