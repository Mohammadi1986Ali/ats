import time
from collections import Counter

from sqlalchemy import select

from job_hire_ai.ai.jd_grounding import ground_criteria
from job_hire_ai.ai.prompts import PROMPT_VERSION
from job_hire_ai.ai.provider import ProviderError
from job_hire_ai.ai.requirement_text import declares_no_requirements, is_absence_criterion
from job_hire_ai.ai.schemas import CriterionInput, verify_evidence
from job_hire_ai.database.models import CriteriaConfiguration, JobAnalysisRun, now
from job_hire_ai.errors import ATSError
from job_hire_ai.services.criteria_service import CriteriaService, default_weights, description_hash


def _criterion_identity(criterion):
    return criterion.category, " ".join(criterion.name.casefold().split())


def _unique_requirements(criteria, description):
    if declares_no_requirements(description):
        return []
    unique = {}
    for row in criteria:
        if is_absence_criterion(row):
            continue
        key = (*_criterion_identity(row), row.requirement_type,
               " ".join(row.description.casefold().split()))
        prior = unique.get(key)
        if prior is None or (
            verify_evidence(prior.source_excerpt, description) != "VERIFIED"
            and verify_evidence(row.source_excerpt, description) == "VERIFIED"
        ):
            unique[key] = row
    return list(unique.values())


class JobAnalysisService:
    def __init__(self, db, provider, settings):
        self.db, self.provider, self.settings = db, provider, settings

    def suggest_for_form(self, description):
        """Suggest criteria for an unpublished job without creating a vacancy."""
        if declares_no_requirements(description):
            return []
        output = self.provider.analyze(description)
        grounded = ground_criteria(
            _unique_requirements(output.extraction.criteria, description), description,
        )
        values = [
            CriterionInput(**row.model_dump(mode="json"), display_order=index)
            for index, row in enumerate(grounded, 1)
        ]
        for value, weight in zip(values, default_weights(values) if values else [], strict=True):
            value.weight = weight
        return values

    def runs(self, vacancy_id):
        with self.db.transaction() as session:
            return list(
                session.scalars(
                    select(JobAnalysisRun)
                    .where(JobAnalysisRun.vacancy_id == vacancy_id)
                    .order_by(JobAnalysisRun.id.desc())
                    .limit(10)
                )
            )

    def analyze(self, vacancy_id, replace_draft=False):
        with self.db.transaction() as session:
            vacancy = CriteriaService._vacancy(session, vacancy_id)
            description = vacancy.description
            existing = session.scalar(
                select(CriteriaConfiguration).where(
                    CriteriaConfiguration.vacancy_id == vacancy_id,
                    CriteriaConfiguration.status == "DRAFT",
                )
            )
            if existing and not replace_draft:
                raise ATSError(
                    "A draft exists. Explicitly confirm replacement before re-analyzing."
                )
            existing_id = existing.id if existing else None
            existing_revision = existing.revision if existing else None
            run = JobAnalysisRun(
                vacancy_id=vacancy_id,
                model_name=self.settings.model,
                prompt_version=PROMPT_VERSION,
                input_description_hash=description_hash(description),
                inference_options=self.settings.options(),
            )
            session.add(run)
            session.flush()
            run_id = run.id
        started = time.perf_counter()
        try:
            output = self.provider.analyze(description)
            with self.db.transaction() as session:
                vacancy = CriteriaService._vacancy(session, vacancy_id)
                if description_hash(vacancy.description) != description_hash(description):
                    raise ATSError("Job description changed during analysis. Analyze it again.")
                if existing_id:
                    draft = CriteriaService._editable(session, existing_id, existing_revision)
                    previous = list(draft.criteria)
                    draft.criteria.clear()
                    session.flush()
                    draft.revision += 1
                else:
                    approved = session.scalar(select(CriteriaConfiguration).where(
                        CriteriaConfiguration.vacancy_id == vacancy_id,
                        CriteriaConfiguration.status == "APPROVED",
                    ))
                    previous = list(approved.criteria) if approved else []
                    draft = CriteriaService._new_draft(session, vacancy)
                draft.job_description_hash = description_hash(description)
                draft.job_description_snapshot = description
                draft.analysis_run_id = run_id
                previous_counts = Counter(map(_criterion_identity, previous))
                previous_keys = {
                    _criterion_identity(row): row.criterion_key for row in previous
                    if previous_counts[_criterion_identity(row)] == 1
                }
                extracted_rows = ground_criteria(
                    _unique_requirements(output.extraction.criteria, description), description,
                )
                extracted_counts = Counter(map(_criterion_identity, extracted_rows))
                for index, extracted in enumerate(extracted_rows, 1):
                    original = extracted.model_dump(mode="json")
                    identity = _criterion_identity(extracted)
                    stable_id = (
                        previous_keys.get(identity) if extracted_counts[identity] == 1 else None
                    )
                    value = CriterionInput(**original, display_order=index, criterion_id=stable_id)
                    draft.criteria.append(
                        CriteriaService._row(value, description, created_by="AI", original=original)
                    )
                run = session.get(JobAnalysisRun, run_id)
                run.model_digest, run.model_name = output.digest, output.model
                run.status, run.completed_at = "SUCCEEDED", now()
                run.duration_ms = int((time.perf_counter() - started) * 1000)
                session.flush()
                return draft.id
        except Exception as exc:
            summary = (
                str(exc)
                if isinstance(exc, ATSError)
                else (
                    "Analysis could not be saved. Check the local database and service, then retry."
                )
            )
            with self.db.transaction() as session:
                run = session.get(JobAnalysisRun, run_id)
                run.status, run.completed_at = "FAILED", now()
                run.duration_ms = int((time.perf_counter() - started) * 1000)
                run.error_summary = summary[:500]
            raise ProviderError(summary) from None
