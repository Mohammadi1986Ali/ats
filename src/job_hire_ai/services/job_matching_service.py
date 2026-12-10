"""Conservative job-criterion to CV evidence matching, without suitability scores.

Verified source passages establish coverage for explicit JD requirements.
Literal technology mentions can be checked directly against the source.
Compound requirements require support in the quoted passage.
"""

import json
import re

from sqlalchemy import func, select

from job_hire_ai.ai.cv_schemas import PROFILE_SECTIONS, CVExtraction, EvidenceQuote
from job_hire_ai.ai.literal_cv_fallback import KNOWN_TERMS
from job_hire_ai.database.models import (
    CandidateDocument,
    CandidateProfile,
    CriteriaConfiguration,
    DocumentTextExtraction,
    EvidenceReference,
    JobApplication,
    JobCriterion,
    JobMatchResult,
    Vacancy,
)
from job_hire_ai.errors import ATSError
from job_hire_ai.services.criteria_service import description_hash
from job_hire_ai.services.evidence_service import verify_quote
from job_hire_ai.text_extraction import ExtractedText

MATCH_VERSION = "literal-verified-v3"
LITERAL_TECHNOLOGY = "Explicit technology mentioned in the job description."
TECHNOLOGY_NAMES = {term.casefold() for term in KNOWN_TERMS}
QUALIFIER = re.compile(
    r"\b(?:years?|months?|certified|certifications?|fluent|fluency|native[- ]level|"
    r"[abc][12]|production|enterprise|advanced|expert|proficien\w*|hands[- ]on)\b", re.I,
)
SEARCHABLE_FIELDS = (
    "name", "original_wording", "employer", "job_title", "degree",
    "field_of_study", "institution", "project_name", "description",
    "technologies", "responsibilities", "certifications", "outcomes",
    "language", "proficiency", "information",
)


def _contains_phrase(haystack: str, phrase: str) -> bool:
    """Case-insensitive literal phrase with word boundaries, not fuzzy inference."""
    needle = " ".join(phrase.casefold().split())
    text = " ".join(haystack.casefold().split())
    return bool(needle) and bool(
        re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", text)
    )


def _positive_mention(text: str, phrase: str) -> bool:
    return _contains_phrase(text, phrase) and not re.search(
        r"\b(?:no|never|not|without|lack\w*|learning|interested in)\b", text, re.I,
    )


_NEGATIVE_SECTION = re.compile(
    r"\b(?:no (?:prior )?experience|without experience|not (?:yet )?(?:used|learned|worked)"
    r"|never (?:used|worked)|unfamiliar|no hands[- ]on experience)\b",
    re.I,
)
_POSITIVE_SECTION = re.compile(
    r"(?:technical skills|skills|technologies|tools|tech stack|professional experience"
    r"|work experience|employment history|experience|selected projects|projects"
    r"|education|certifications|summary|languages|language skills)\s*:?$",
    re.I,
)


def _source_lines(source):
    """Keep heading context across line breaks and separately extracted paragraphs."""
    excluded_section = False
    for segment in source.segments:
        for line in segment.text.splitlines():
            line = line.strip()
            if not line:
                continue
            if _NEGATIVE_SECTION.search(line) and (
                line.endswith(":") or segment.kind == "heading"
            ):
                excluded_section = True
            elif _POSITIVE_SECTION.fullmatch(line):
                excluded_section = False
            yield segment, line, excluded_section


def is_literal_technology(criterion):
    return (
        criterion.description == LITERAL_TECHNOLOGY
        or getattr(criterion, "category", None) == "Technical skills"
        and criterion.name.casefold() in TECHNOLOGY_NAMES
        and _required_phrase(criterion) == criterion.name
    )


def _required_phrase(criterion):
    name = " ".join(criterion.name.casefold().split())
    description = " ".join(criterion.description.casefold().split()).rstrip(".")
    excerpt = getattr(criterion, "source_excerpt", "")
    if QUALIFIER.search(excerpt) and not QUALIFIER.search(description):
        return excerpt.strip().rstrip(".")
    simple_descriptions = {
        name, f"{name} required", f"{name} preferred", f"{name} experience",
        f"experience with {name}", f"experience in {name}", f"experience using {name}",
    }
    if description in simple_descriptions or criterion.description == LITERAL_TECHNOLOGY:
        return criterion.name
    return criterion.description.rstrip(".")


def _citation(source, document_id, excerpt, reference, page, **details):
    if not reference or not 1 <= len(excerpt.strip()) <= 5000:
        return None
    verified = verify_quote(
        EvidenceQuote(source_excerpt=excerpt, source_reference=reference), source, document_id,
    )
    if verified.verification_status != "VERIFIED" or verified.page_number != page:
        return None
    return {
        **details, "document_id": document_id, "source_reference": verified.source_reference,
        "page_number": page, "source_excerpt": verified.source_excerpt,
    }


def _claim_values(claim) -> list[str]:
    result = []
    for field in SEARCHABLE_FIELDS:
        value = getattr(claim, field, None)
        if isinstance(value, str):
            result.append(value)
        elif isinstance(value, list):
            result.extend(item for item in value if isinstance(item, str))
    return result


class JobMatchingService:
    """Persist reproducible, candidate-scoped matches against approved JD criteria."""

    def __init__(self, db):
        self.db = db

    def ready(self, vacancy_id: int) -> bool:
        with self.db.transaction() as session:
            vacancy = session.get(Vacancy, vacancy_id)
            if vacancy is None:
                return False
            configuration = session.scalar(
                select(CriteriaConfiguration).where(
                    CriteriaConfiguration.vacancy_id == vacancy_id,
                    CriteriaConfiguration.status == "APPROVED",
                    CriteriaConfiguration.job_description_hash
                    == description_hash(vacancy.description),
                )
            )
            return configuration is not None

    def match_document(self, document_id: int) -> JobMatchResult:
        with self.db.transaction() as session:
            document = session.get(CandidateDocument, document_id, with_for_update=True)
            if document is None:
                raise ATSError("Candidate CV no longer exists.")
            application = session.get(JobApplication, document.application_id)
            if application is None or application.status != "Uploaded":
                raise ATSError("Removed applications cannot be matched.")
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
                raise ATSError("Approve criteria for the current job description first.")

            profile = session.scalar(
                select(CandidateProfile)
                .where(CandidateProfile.document_id == document_id)
                .order_by(CandidateProfile.id.desc())
                .limit(1)
            )
            if profile is None:
                raise ATSError("Extract a source-backed CV profile before job matching.")
            prior = session.scalar(
                select(JobMatchResult).where(
                    JobMatchResult.document_id == document_id,
                    JobMatchResult.configuration_id == configuration.id,
                    JobMatchResult.profile_id == profile.id,
                    JobMatchResult.method_version == MATCH_VERSION,
                )
            )
            if prior is not None:
                return prior
            try:
                payload = CVExtraction.model_validate_json(
                    json.dumps(profile.original_extraction)
                )
            except (ValueError, TypeError) as exc:
                raise ATSError("Candidate profile is invalid; matching was not saved.") from exc

            extraction = session.get(DocumentTextExtraction, profile.text_extraction_id)
            if extraction is None or extraction.document_id != document_id:
                raise ATSError("CV profile source does not match the selected document.")
            source = ExtractedText.deserialize(extraction.source)
            blocks = {segment.reference: segment.text for segment in source.segments}
            lines = list(_source_lines(source))
            excluded_lines = {}
            for segment, line, excluded in lines:
                if excluded:
                    excluded_lines.setdefault(segment.reference, []).append(line)

            saved_evidence = list(
                session.scalars(
                    select(EvidenceReference).where(
                        EvidenceReference.profile_id == profile.id,
                        EvidenceReference.document_id == document_id,
                        EvidenceReference.verification_status == "VERIFIED",
                    )
                )
            )
            references = {}
            for evidence in saved_evidence:
                citation = _citation(
                    source, document_id, evidence.source_excerpt, evidence.source_reference,
                    evidence.page_number, field_path=evidence.field_path, evidence_id=evidence.id,
                )
                if citation and citation["source_reference"] in blocks:
                    references.setdefault(evidence.field_path, []).append(citation)
            claims = []
            for section in PROFILE_SECTIONS:
                for index, claim in enumerate(getattr(payload, section)):
                    if claim.claim_status != "SUPPORTED":
                        continue
                    claims.append((f"{section}.{index}", _claim_values(claim)))

            criteria = list(
                session.scalars(
                    select(JobCriterion)
                    .where(JobCriterion.configuration_id == configuration.id)
                    .order_by(JobCriterion.display_order, JobCriterion.id)
                )
            )
            if not criteria:
                raise ATSError("Approved job configuration has no criteria.")
            findings = []
            for criterion in criteria:
                hits = []
                needs_review = profile.analysis_status == "NEEDS_REVIEW"
                required = _required_phrase(criterion)
                literal_technology = required == criterion.name and is_literal_technology(criterion)
                if criterion.evidence_status == "VERIFIED" or (
                    criterion.evidence_acknowledged
                ):
                    for path, claim_values in claims:
                        if literal_technology:
                            break
                        if criterion.category == "Language requirements" and not path.startswith(
                            "language_skills."
                        ):
                            continue
                        if not any(
                            _contains_phrase(value, criterion.name)
                            for value in claim_values
                        ):
                            continue
                        if not references.get(path):
                            needs_review = True
                        for citation in references.get(path, []):
                            excerpt = citation["source_excerpt"]
                            block = blocks[citation["source_reference"]]
                            local_lines = [line for line in block.splitlines() if excerpt in line]
                            local_context = "\n".join(local_lines) or excerpt
                            if any(
                                _contains_phrase(line, criterion.name)
                                and (_contains_phrase(line, excerpt)
                                     or _contains_phrase(excerpt, line))
                                for line in excluded_lines.get(citation["source_reference"], [])
                            ):
                                continue
                            if _contains_phrase(excerpt, criterion.name) and _positive_mention(
                                local_context, criterion.name,
                            ):
                                if not _positive_mention(excerpt, required):
                                    needs_review = True
                                else:
                                    hits.append(citation)
                    if literal_technology:
                        # The original CV can document a technology omitted or
                        # miscategorized by profile extraction.
                        for segment, line, excluded in lines:
                            if excluded or not _positive_mention(line, criterion.name):
                                continue
                            citation = _citation(
                                source, document_id, line, segment.reference,
                                segment.page_number,
                            )
                            if citation:
                                hits.append(citation)
                distinct = {}
                for hit in hits:
                    location = hit["page_number"] or hit["source_reference"]
                    excerpt = " ".join(hit["source_excerpt"].split())
                    distinct.setdefault((location, excerpt), hit)
                findings.append({
                    "criterion_id": criterion.id,
                    "criterion_key": criterion.criterion_key,
                    "name": criterion.name,
                    "requirement_type": criterion.requirement_type,
                    "status": (
                        "REVIEW_REQUIRED"
                        if criterion.evidence_status != "VERIFIED"
                        and not criterion.evidence_acknowledged
                        else "EVIDENCED" if hits
                        else "REVIEW_REQUIRED" if needs_review
                        else "NOT_EVIDENCED"
                    ),
                    "evidence": list(distinct.values()),
                    "method": MATCH_VERSION,
                })
            # This is a traceable lookup, not a prediction of job suitability.
            result = JobMatchResult(
                document_id=document_id,
                vacancy_id=document.vacancy_id,
                configuration_id=configuration.id,
                profile_id=profile.id,
                method_version=MATCH_VERSION,
                criteria_results=findings,
            )
            session.add(result)
            session.flush()
            return result

    def requeue_stale(self) -> bool:
        """Requeue a completed match when criteria, profile, or rules change.

        Preserve earlier match snapshots for audit; never overwrite or erase
        previous results. Only a current approved JD can trigger rematching.
        """
        from job_hire_ai.database.models import DocumentPipelineStage

        with self.db.transaction() as session:
            completed = list(
                session.scalars(
                    select(DocumentPipelineStage)
                    .join(
                        CandidateDocument,
                        DocumentPipelineStage.document_id == CandidateDocument.id,
                    )
                    .join(
                        JobApplication,
                        CandidateDocument.application_id == JobApplication.id,
                    )
                    .where(
                        DocumentPipelineStage.stage == "MATCHING",
                        DocumentPipelineStage.status == "COMPLETED",
                        JobApplication.status == "Uploaded",
                    )
                )
            )
            for stage in completed:
                document = session.get(CandidateDocument, stage.document_id)
                vacancy = session.get(Vacancy, document.vacancy_id)
                current = session.scalar(
                    select(CriteriaConfiguration).where(
                        CriteriaConfiguration.vacancy_id == vacancy.id,
                        CriteriaConfiguration.status == "APPROVED",
                        CriteriaConfiguration.job_description_hash
                        == description_hash(vacancy.description),
                    )
                )
                if current is None:
                    continue
                profile = session.scalar(
                    select(CandidateProfile.id)
                    .where(CandidateProfile.document_id == document.id)
                    .order_by(CandidateProfile.id.desc())
                    .limit(1)
                )
                if profile is None:
                    continue
                existing = session.scalar(
                    select(JobMatchResult.id).where(
                        JobMatchResult.document_id == document.id,
                        JobMatchResult.configuration_id == current.id,
                        JobMatchResult.profile_id == profile,
                        JobMatchResult.method_version == MATCH_VERSION,
                    )
                )
                if existing is None:
                    stage.status = "PENDING"
                    stage.error_summary = None
                    stage.completed_at = None
                    return True
        return False

    def list_for_vacancy(self, vacancy_id: int) -> list[JobMatchResult]:
        with self.db.transaction() as session:
            return list(
                session.scalars(
                    select(JobMatchResult)
                    .join(CandidateDocument, JobMatchResult.document_id == CandidateDocument.id)
                    .join(JobApplication, CandidateDocument.application_id == JobApplication.id)
                    .join(CriteriaConfiguration)
                    .join(Vacancy, Vacancy.id == JobMatchResult.vacancy_id)
                    .where(
                        JobMatchResult.vacancy_id == vacancy_id,
                        JobApplication.status == "Uploaded",
                        CriteriaConfiguration.status == "APPROVED",
                        JobMatchResult.method_version == MATCH_VERSION,
                        JobMatchResult.profile_id == (
                            select(func.max(CandidateProfile.id))
                            .where(CandidateProfile.document_id == JobMatchResult.document_id)
                            .correlate(JobMatchResult)
                            .scalar_subquery()
                        ),
                        CriteriaConfiguration.job_description_hash
                        == description_hash(session.get(Vacancy, vacancy_id).description),
                    )
                    .order_by(JobMatchResult.id.desc())
                )
            )
