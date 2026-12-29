"""Deterministic weighted evidence coverage for HR review, not candidate ranking.

The result measures the fraction of *approved job criteria weights* for
which literal verified evidence was found. Missing evidence is unknown,
not evidence that a candidate lacks the qualification.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, tuple_

from job_hire_ai.database.models import (
    CandidateDocument,
    CandidateProfile,
    CandidateScoreSnapshot,
    CriteriaConfiguration,
    DocumentPipelineStage,
    JobApplication,
    JobCriterion,
    JobMatchResult,
    Vacancy,
)
from job_hire_ai.errors import ATSError
from job_hire_ai.services.criteria_service import description_hash
from job_hire_ai.services.job_matching_service import MATCH_VERSION

METHOD_VERSION = "verified-weight-coverage-v1"
STATES = {"EVIDENCED", "NOT_EVIDENCED", "REVIEW_REQUIRED"}


def latest_profile_id(document_id):
    return (
        select(func.max(CandidateProfile.id))
        .where(CandidateProfile.document_id == document_id)
        .scalar_subquery()
    )


@dataclass(frozen=True)
class EvidenceAssessment:
    id: int
    profile_id: int
    completed_at: datetime
    score: int
    review_weight: int
    breakdown: list[dict]
    status = "COMPLETED"


def as_assessment(snapshot):
    return EvidenceAssessment(
        snapshot.id, snapshot.profile_id, snapshot.created_at,
        snapshot.documented_weight, snapshot.review_weight,
        [
            {**row, "criterion": row["name"], "status": row["evidence_status"]}
            for row in snapshot.criterion_breakdown
        ],
    )


def current_snapshot(session, document_id, config_id, profile_id):
    return session.scalar(
        select(CandidateScoreSnapshot)
        .join(JobMatchResult, CandidateScoreSnapshot.match_result_id == JobMatchResult.id)
        .where(
            JobMatchResult.method_version == MATCH_VERSION,
            CandidateScoreSnapshot.method_version == METHOD_VERSION,
            CandidateScoreSnapshot.document_id == document_id,
            CandidateScoreSnapshot.configuration_id == config_id,
            CandidateScoreSnapshot.profile_id == profile_id,
        )
        .order_by(CandidateScoreSnapshot.id.desc())
        .limit(1)
    )


class CandidateScoringService:
    """Save an immutable, traceable breakdown tied to a specific matching snapshot."""

    def __init__(self, db):
        self.db = db

    def score_document(self, document_id: int) -> CandidateScoreSnapshot:
        with self.db.transaction() as session:
            document = session.get(CandidateDocument, document_id, with_for_update=True)
            if document is None:
                raise ATSError("CV no longer exists.")
            application = session.get(JobApplication, document.application_id)
            if application is None or application.status != "Uploaded":
                raise ATSError("Removed applications cannot be scored.")
            vacancy = session.get(Vacancy, document.vacancy_id)
            configuration = session.scalar(
                select(CriteriaConfiguration).where(
                    CriteriaConfiguration.vacancy_id == document.vacancy_id,
                    CriteriaConfiguration.status == "APPROVED",
                    CriteriaConfiguration.job_description_hash
                    == description_hash(vacancy.description),
                )
            )
            if configuration is None:
                raise ATSError("Current job criteria are not approved.")
            match = session.scalar(
                select(JobMatchResult).where(
                    JobMatchResult.document_id == document_id,
                    JobMatchResult.vacancy_id == vacancy.id,
                    JobMatchResult.configuration_id == configuration.id,
                    JobMatchResult.profile_id == latest_profile_id(document_id),
                    JobMatchResult.method_version == MATCH_VERSION,
                )
            )
            if match is None:
                raise ATSError("Matching for the current approved criteria is required.")
            existing = session.scalar(
                select(CandidateScoreSnapshot).where(
                    CandidateScoreSnapshot.match_result_id == match.id,
                    CandidateScoreSnapshot.method_version == METHOD_VERSION,
                )
            )
            if existing is not None:
                return existing
            criteria = list(
                session.scalars(
                    select(JobCriterion)
                    .where(JobCriterion.configuration_id == configuration.id)
                    .order_by(JobCriterion.display_order, JobCriterion.id)
                )
            )
            if not criteria or any(
                row.weight is None or not isinstance(row.weight, int)
                or not 0 <= row.weight <= 100 for row in criteria
            ):
                raise ATSError("Approved criteria have invalid or missing weights.")
            if sum(criterion.weight for criterion in criteria) != 100:
                raise ATSError("Approved criteria weights must total 100.")
            findings = match.criteria_results
            if not isinstance(findings, list) or len(findings) != len(criteria):
                raise ATSError("Stored matching breakdown is incomplete.")
            matched = {}
            for finding in findings:
                if not isinstance(finding, dict):
                    raise ATSError("Stored matching breakdown is malformed.")
                criterion_id = finding.get("criterion_id")
                if criterion_id in matched or finding.get("status") not in STATES:
                    raise ATSError("Stored matching breakdown has duplicate/unknown criteria.")
                matched[criterion_id] = finding
            breakdown = []
            totals = {"EVIDENCED": 0, "NOT_EVIDENCED": 0, "REVIEW_REQUIRED": 0}
            for criterion in criteria:
                finding = matched.get(criterion.id)
                if (
                    finding is None
                    or finding.get("criterion_key") != criterion.criterion_key
                    or finding.get("name") != criterion.name
                    or finding.get("requirement_type") != criterion.requirement_type
                ):
                    raise ATSError("Matching snapshot does not match approved job criteria.")
                state = finding["status"]
                evidence = finding.get("evidence")
                if not isinstance(evidence, list):
                    raise ATSError("Match evidence must be a list.")
                if state == "EVIDENCED" and not evidence:
                    raise ATSError("Evidenced criterion lacks source references.")
                if state != "EVIDENCED" and evidence:
                    raise ATSError("Non-evidenced criterion cannot carry positive evidence.")
                totals[state] += criterion.weight
                breakdown.append({
                    "criterion_id": criterion.id,
                    "criterion_key": criterion.criterion_key,
                    "name": criterion.name,
                    "requirement_type": criterion.requirement_type,
                    "weight": criterion.weight,
                    "evidence_status": state,
                    "documented_points": criterion.weight if state == "EVIDENCED" else 0,
                    "evidence": evidence,
                })
            # These are observed evidence-coverage buckets, NOT a suitability
            # score; unknown claims never become negative hiring conclusions.
            result = CandidateScoreSnapshot(
                match_result_id=match.id,
                document_id=document_id,
                vacancy_id=vacancy.id,
                configuration_id=configuration.id,
                profile_id=match.profile_id,
                method_version=METHOD_VERSION,
                documented_weight=totals["EVIDENCED"],
                unverified_weight=totals["NOT_EVIDENCED"],
                review_weight=totals["REVIEW_REQUIRED"],
                criterion_breakdown=breakdown,
            )
            session.add(result)
            session.flush()
            return result

    def list_for_vacancy(self, vacancy_id: int) -> list[CandidateScoreSnapshot]:
        return self.list_for_vacancies((vacancy_id,))

    def list_for_vacancies(self, vacancy_ids) -> list[CandidateScoreSnapshot]:
        """Read current scoring snapshots for a batch of jobs, without per-job queries."""
        ids = sorted(set(vacancy_ids))
        if not ids:
            return []
        rows = []
        with self.db.transaction() as session:
            for start in range(0, len(ids), 200):
                matches = [
                    (vacancy_id, description_hash(description))
                    for vacancy_id, description in session.execute(
                        select(Vacancy.id, Vacancy.description)
                        .where(Vacancy.id.in_(ids[start:start + 200]))
                    )
                ]
                if not matches:
                    continue
                rows.extend(session.scalars(
                    select(CandidateScoreSnapshot)
                    .join(
                        JobMatchResult, CandidateScoreSnapshot.match_result_id == JobMatchResult.id,
                    )
                    .join(
                        CandidateDocument,
                        CandidateScoreSnapshot.document_id == CandidateDocument.id,
                    )
                    .join(JobApplication, CandidateDocument.application_id == JobApplication.id)
                    .join(
                        CriteriaConfiguration,
                        CandidateScoreSnapshot.configuration_id == CriteriaConfiguration.id,
                    )
                    .where(
                        tuple_(
                            CandidateScoreSnapshot.vacancy_id,
                            CriteriaConfiguration.job_description_hash,
                        ).in_(matches),
                        JobMatchResult.method_version == MATCH_VERSION,
                        CandidateScoreSnapshot.method_version == METHOD_VERSION,
                        CandidateScoreSnapshot.profile_id == latest_profile_id(
                            CandidateScoreSnapshot.document_id
                        ),
                        JobApplication.status == "Uploaded",
                        CriteriaConfiguration.status == "APPROVED",
                        ~select(DocumentPipelineStage.id).where(
                            DocumentPipelineStage.document_id == CandidateScoreSnapshot.document_id,
                            DocumentPipelineStage.stage == "PROFILE_EXTRACTION",
                            DocumentPipelineStage.force_reanalysis.is_(True),
                        ).correlate(CandidateScoreSnapshot).exists(),
                    )
                    .order_by(
                        CandidateScoreSnapshot.vacancy_id, CandidateScoreSnapshot.document_id,
                        CandidateScoreSnapshot.id.desc(),
                    )
                ))
        return rows
