from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from job_hire_ai.ai.jd_grounding import independent_criteria_needed
from job_hire_ai.ai.requirement_text import declares_no_requirements, is_absence_criterion
from job_hire_ai.ai.schemas import Category, CriterionInput, RequirementType, verify_evidence
from job_hire_ai.database.models import CriteriaConfiguration, JobFormDraft, Vacancy, now
from job_hire_ai.database.repositories import Repository
from job_hire_ai.errors import ATSError
from job_hire_ai.schemas import VacancyInput
from job_hire_ai.services.criteria_service import CriteriaService, description_hash


def _criterion_name(row):
    return " ".join(row.name.casefold().split())


def validate_job_criteria(description, rows):
    """Validate confirmed criteria before they can become a job's scoring rules."""
    if declares_no_requirements(description):
        raise ATSError("Add actual job requirements to the description.")
    if not 1 <= len(rows) <= 50:
        raise ATSError("Add between 1 and 50 scoring criteria.")
    try:
        values = [
            CriterionInput.model_validate(row).model_copy(update={"display_order": order})
            for order, row in enumerate(rows, 1)
        ]
    except ValidationError:
        raise ATSError(
            "Each criterion needs a name, priority, quote and a whole-number weight."
        ) from None
    if len({_criterion_name(row) for row in values}) != len(values):
        raise ATSError("Use a different name for each criterion.")
    for row in values:
        if is_absence_criterion(row):
            raise ATSError("A statement that no skill is required is not a criterion.")
        if row.requirement_type == RequirementType.UNCLEAR:
            raise ATSError(f"{row.name}: choose Required or Preferred.")
        if verify_evidence(row.source_excerpt, description) != "VERIFIED":
            raise ATSError(f"{row.name}: use an exact quote from this job description.")
        if row.category == Category.TECHNICAL_SKILLS and independent_criteria_needed(
            row.name, row.description, row.source_excerpt,
        ):
            raise ATSError(f"{row.name}: list each job skill separately.")
        if row.weight is None:
            raise ATSError(f"{row.name}: enter a whole-number weight.")
    if sum(row.weight for row in values) != 100:
        raise ATSError("The weights must add up to 100%.")
    return values


def _form_scope(vacancy_id):
    return "new" if vacancy_id is None else f"edit-{vacancy_id}"


def _clear_form(session, vacancy_id):
    draft = session.get(JobFormDraft, _form_scope(vacancy_id))
    if draft:
        session.delete(draft)


def _approved_for(session, vacancy_id):
    return session.scalar(select(CriteriaConfiguration).where(
        CriteriaConfiguration.vacancy_id == vacancy_id,
        CriteriaConfiguration.status == "APPROVED",
    ))


def _publish_criteria(session, vacancy, rows, previous=None):
    keys = {_criterion_name(row): row.criterion_key
            for row in (previous.criteria if previous else ())}
    draft = session.scalar(select(CriteriaConfiguration).where(
        CriteriaConfiguration.vacancy_id == vacancy.id,
        CriteriaConfiguration.status == "DRAFT",
    ))
    if draft:
        draft.criteria.clear()
        draft.analysis_run_id = None
        draft.job_description_hash = description_hash(vacancy.description)
        draft.job_description_snapshot = vacancy.description
        session.flush()
    else:
        draft = CriteriaService._new_draft(session, vacancy)
    draft.criteria.extend(
        CriteriaService._row(
            value.model_copy(update={"criterion_id": keys.get(_criterion_name(value))}),
            vacancy.description,
        )
        for value in rows
    )
    # The database freezes approved criteria, so insert the rows while the
    # configuration is still a draft, then approve it in the same transaction.
    session.flush()
    if previous:
        previous.status = "SUPERSEDED"
        session.flush()
    draft.status = "APPROVED"
    draft.approved_at = now()
    session.flush()


class VacancyService:
    def __init__(self, db):
        self.db = db

    def list(self, status=None):
        with self.db.transaction() as session:
            return Repository.vacancies(session, status)

    def load_form(self, vacancy_id=None):
        with self.db.transaction() as session:
            draft = session.get(JobFormDraft, _form_scope(vacancy_id))
            return draft.payload if draft else None

    def save_form(self, payload, vacancy_id=None):
        with self.db.transaction() as session:
            scope = _form_scope(vacancy_id)
            draft = session.get(JobFormDraft, scope)
            if draft:
                draft.payload = payload
            else:
                session.add(JobFormDraft(scope=scope, vacancy_id=vacancy_id, payload=payload))

    def publish(
        self, values: VacancyInput, rows=None, *, vacancy_id=None, expected_description=None,
    ):
        """Apply the job and its approved criteria together, or change neither."""
        validated = None if rows is None else validate_job_criteria(values.description, rows)
        try:
            with self.db.transaction() as session:
                if vacancy_id is None:
                    if validated is None:
                        raise ATSError("Confirm valid scoring criteria before creating this job.")
                    vacancy = Vacancy(**values.model_dump())
                    session.add(vacancy)
                    session.flush()
                    previous = None
                else:
                    vacancy = session.get(Vacancy, vacancy_id, with_for_update=True)
                    if vacancy is None:
                        raise ATSError("This job no longer exists.")
                    if vacancy.description != expected_description:
                        raise ATSError("This job changed in another session. Reopen it.")
                    previous = _approved_for(session, vacancy_id)
                    if validated is None and (
                        previous is None or CriteriaService.issues(previous, values.description)
                    ):
                        raise ATSError("Confirm valid scoring criteria before saving this job.")
                    for key, value in values.model_dump().items():
                        setattr(vacancy, key, value)
                if validated is not None:
                    vacancy.weighting_mode = "MANUAL"
                    vacancy.weighting_rules = ""
                    _publish_criteria(session, vacancy, validated, previous)
                _clear_form(session, vacancy_id)
                return vacancy
        except (IntegrityError, StaleDataError):
            raise ATSError("The job could not be saved. Reopen it and try again.") from None

    def create(self, values: VacancyInput):
        """Load a legacy vacancy; the interactive job flow must use publish()."""
        with self.db.transaction() as session:
            vacancy = Vacancy(**values.model_dump())
            session.add(vacancy)
            session.flush()
            return vacancy

    def edit(self, vacancy_id: int, values: VacancyInput):
        """Update imported data; the interactive job flow must use publish()."""
        with self.db.transaction() as session:
            vacancy = session.get(Vacancy, vacancy_id)
            if vacancy is None:
                raise ATSError("Vacancy no longer exists.")
            for key, value in values.model_dump().items():
                setattr(vacancy, key, value)

    def set_status(self, vacancy_id: int, status: str):
        if status not in {"Active", "Archived"}:
            raise ATSError("Invalid vacancy status.")
        with self.db.transaction() as session:
            vacancy = session.get(Vacancy, vacancy_id)
            if vacancy is None:
                raise ATSError("Vacancy no longer exists.")
            if status == "Active" and vacancy.status != "Active":
                approved = _approved_for(session, vacancy_id)
                if approved is None or CriteriaService.issues(approved, vacancy.description):
                    raise ATSError("Approve valid scoring criteria before reactivating this job.")
            vacancy.status = status

    def set_score_bands(self, vacancy_id: int, good: int, medium: int):
        if not 1 <= medium < good <= 100:
            raise ATSError("Thresholds must satisfy 1 <= Medium < Good <= 100.")
        with self.db.transaction() as session:
            vacancy = session.get(Vacancy, vacancy_id)
            if vacancy is None:
                raise ATSError("Job no longer exists.")
            vacancy.good_threshold = good
            vacancy.medium_threshold = medium
