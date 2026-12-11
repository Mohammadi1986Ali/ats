"""Recover legacy jobs that never received a weighting choice at JD entry.

Runs locally on pipeline-worker startup without invoking Ollama or changing CV
files, profile versions, embeddings, or past match/score snapshots.
"""

import logging

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from job_hire_ai.ai.jd_grounding import source_parts, technology_matches
from job_hire_ai.ai.schemas import Category, CriterionInput, RequirementType
from job_hire_ai.database.models import (
    CandidateDocument,
    CriteriaConfiguration,
    JobApplication,
    Vacancy,
)
from job_hire_ai.errors import ATSError
from job_hire_ai.services.criteria_service import CriteriaService, description_hash
from job_hire_ai.services.job_matching_service import LITERAL_TECHNOLOGY, QUALIFIER

logger = logging.getLogger(__name__)

def literal_jd_criteria(description: str) -> list[CriterionInput]:
    """Recover literal technology candidates without inventing their priority."""
    entries = {}
    conflicts = set()
    parts = list(source_parts(description))
    waived = {
        match.group().casefold().removeprefix("apache ")
        for context, kind in parts if kind is None
        for match in technology_matches(context)
    }
    for context, kind in parts:
        if kind is None:
            continue
        for match in technology_matches(context):
            name = match.group()
            key = name.casefold().removeprefix("apache ")
            if key in waived and kind != RequirementType.PREFERRED:
                continue
            previous = entries.get(key)
            if previous is not None:
                if (
                    kind != RequirementType.UNCLEAR
                    and previous.requirement_type not in {RequirementType.UNCLEAR, kind}
                ):
                    conflicts.add(key)
                if key in conflicts:
                    previous.requirement_type = RequirementType.UNCLEAR
                    continue
                if previous.requirement_type != RequirementType.UNCLEAR:
                    continue
            elif len(entries) >= 50:
                continue
            qualification = QUALIFIER.search(context)
            entries[key] = CriterionInput(
                name=name,
                category=Category.TECHNICAL_SKILLS,
                description=context[:3000] if qualification else LITERAL_TECHNOLOGY,
                requirement_type=kind,
                source_excerpt=context[:3000],
                extraction_notes="Literal JD token; conservative system-default recovery.",
                uncertainty=(
                    "Required or preferred is not stated clearly."
                    if kind == RequirementType.UNCLEAR else ""
                ),
                display_order=previous.display_order if previous is not None else len(entries) + 1,
            )
    return list(entries.values())


def recover_legacy_jd_weights(db) -> dict[int, str]:
    """Activate missing default criteria for jobs with existing uploaded CVs.

    Explicit user-defined manual rules and human-edited drafts remain untouched.
    Errors are logged; re-running is idempotent once an active config exists.
    """
    outcomes = {}
    with db.transaction() as session:
        vacancy_ids = list(session.scalars(
            select(Vacancy.id)
            .join(JobApplication, JobApplication.vacancy_id == Vacancy.id)
            .join(CandidateDocument, CandidateDocument.application_id == JobApplication.id)
            .where(Vacancy.status == "Active", JobApplication.status == "Uploaded")
            .distinct()
        ))
    service = CriteriaService(db)
    for vacancy_id in vacancy_ids:
        try:
            with db.transaction() as session:
                vacancy = session.get(Vacancy, vacancy_id)
                if vacancy is None:
                    continue
                # Empty manual rules = legacy job created before JD-time weighting.
                if vacancy.weighting_mode == "MANUAL" and vacancy.weighting_rules.strip():
                    continue
                current = session.scalar(select(CriteriaConfiguration.id).where(
                    CriteriaConfiguration.vacancy_id == vacancy_id,
                    CriteriaConfiguration.status == "APPROVED",
                    CriteriaConfiguration.job_description_hash
                    == description_hash(vacancy.description),
                ))
                if current is not None:
                    continue
                draft = session.scalar(
                    select(CriteriaConfiguration)
                    .where(CriteriaConfiguration.vacancy_id == vacancy_id,
                           CriteriaConfiguration.status == "DRAFT")
                    .options(selectinload(CriteriaConfiguration.criteria))
                )
                if draft is not None and any(
                    row.created_by != "AI" or row.evidence_acknowledged
                    for row in draft.criteria
                ):
                    outcomes[vacancy_id] = "Manual draft requires owner review"
                    continue
                needs_new = (
                    draft is None
                    or draft.job_description_hash != description_hash(vacancy.description)
                    or not draft.criteria
                    or any(row.evidence_status != "VERIFIED" for row in draft.criteria)
                )
                if needs_new:
                    extracted = literal_jd_criteria(vacancy.description)
                    if not extracted:
                        outcomes[vacancy_id] = "No explicit supported JD skills found"
                        continue
                    if draft is None:
                        draft = CriteriaService._new_draft(session, vacancy)
                    else:
                        draft.criteria.clear()
                        session.flush()
                        draft.revision += 1
                        draft.job_description_hash = description_hash(vacancy.description)
                        draft.job_description_snapshot = vacancy.description
                        draft.analysis_run_id = None
                    draft.criteria.extend(
                        CriteriaService._row(value, vacancy.description, created_by="AI")
                        for value in extracted
                    )
                draft_id = draft.id
                # Persist this backfill as a system default, never HR approval.
                vacancy.weighting_mode = "DEFAULT"
            service.activate_entered_weights(draft_id, mode="DEFAULT")
            outcomes[vacancy_id] = "Activated default JD criteria"
        except ATSError as exc:
            outcomes[vacancy_id] = str(exc)
            logger.warning("JD activation skipped for job %s: %s", vacancy_id, exc)
    return outcomes
