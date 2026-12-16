import hashlib
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from job_hire_ai.ai.jd_grounding import independent_criteria_needed
from job_hire_ai.ai.requirement_text import declares_no_requirements, is_absence_criterion
from job_hire_ai.ai.schemas import CriterionInput, verify_evidence
from job_hire_ai.database.models import CriteriaConfiguration, JobCriterion, Vacancy, now
from job_hire_ai.errors import ATSError, CriteriaSetupBlocked


def description_hash(description):
    return hashlib.sha256(description.encode("utf-8")).hexdigest()


CONTENT_FIELDS = (
    "name",
    "category",
    "description",
    "requirement_type",
    "source_excerpt",
    "extraction_notes",
    "uncertainty",
)


def criterion_input(criterion):
    return CriterionInput(
        criterion_id=criterion.criterion_key,
        **{field: getattr(criterion, field) for field in CONTENT_FIELDS},
        weight=criterion.weight,
        display_order=criterion.display_order,
        evidence_acknowledged=criterion.evidence_acknowledged,
        acknowledgement_note=criterion.acknowledgement_note,
    )




def default_weights(criteria):
    """Deterministic percentages based on extracted JD requirement types.

    The model extracts the criteria; it does not invent or approve hiring weights.
    REQUIRED receives three shares, PREFERRED and UNCLEAR receive one.
    """
    if not criteria:
        raise ATSError("No requirements were extracted from this job description.")
    shares = [
        3 if row.requirement_type == "REQUIRED" else 1 for row in criteria
    ]
    total = sum(shares)
    whole = [100 * share // total for share in shares]
    remaining = 100 - sum(whole)
    # Stable largest-remainder allocation: no rounding drift.
    order = sorted(
        range(len(criteria)),
        key=lambda i: (-(100 * shares[i] % total), criteria[i].display_order),
    )
    for i in order[:remaining]:
        whole[i] += 1
    return whole


def parse_manual_weights(raw):
    """Accept one exact model-extracted criterion name and integer weight per line."""
    result = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        if "=" not in line:
            raise ATSError("Manual weights must use 'Criterion name = 25' per line.")
        name, weight = (part.strip() for part in line.split("=", 1))
        key = name.casefold()
        if not name or key in result or not weight.isdecimal():
            raise ATSError("Each criterion name must be unique and have an integer weight.")
        number = int(weight)
        if not 0 <= number <= 100:
            raise ATSError("Each weight must be between 0 and 100.")
        result[key] = number
    if not result or sum(result.values()) != 100:
        raise ATSError("Enter manual criterion weights totaling exactly 100%.")
    return result


class CriteriaService:
    def __init__(self, db):
        self.db = db

    def history(self, vacancy_id):
        with self.db.transaction() as session:
            return list(
                session.scalars(
                    select(CriteriaConfiguration)
                    .where(CriteriaConfiguration.vacancy_id == vacancy_id)
                    .options(selectinload(CriteriaConfiguration.criteria))
                    .order_by(CriteriaConfiguration.version.desc())
                )
            )

    def current_approved_job_ids(self, jobs):
        """Check scoring readiness without retrieving draft history or evidence."""
        hashes = {job.id: description_hash(job.description) for job in jobs}
        if not hashes:
            return set()
        ready = set()
        ids = list(hashes)
        with self.db.transaction() as session:
            for start in range(0, len(ids), 500):
                rows = session.execute(
                    select(
                        CriteriaConfiguration.vacancy_id,
                        CriteriaConfiguration.job_description_hash,
                    )
                    .where(
                        CriteriaConfiguration.vacancy_id.in_(ids[start:start + 500]),
                        CriteriaConfiguration.status == "APPROVED",
                    )
                )
                ready.update(job_id for job_id, jd_hash in rows if hashes[job_id] == jd_hash)
        return ready

    def get(self, configuration_id):
        with self.db.transaction() as session:
            configuration = session.scalar(
                select(CriteriaConfiguration)
                .where(CriteriaConfiguration.id == configuration_id)
                .options(selectinload(CriteriaConfiguration.criteria))
            )
            if configuration is None:
                raise ATSError("Criteria configuration no longer exists.")
            return configuration

    @staticmethod
    def _vacancy(session, vacancy_id):
        vacancy = session.get(Vacancy, vacancy_id)
        if vacancy is None:
            raise ATSError("Vacancy no longer exists.")
        return vacancy

    @staticmethod
    def _new_draft(session, vacancy):
        existing = session.scalar(
            select(CriteriaConfiguration).where(
                CriteriaConfiguration.vacancy_id == vacancy.id,
                CriteriaConfiguration.status == "DRAFT",
            )
        )
        if existing:
            raise ATSError("A draft already exists. Save or approve that draft first.")
        version = (
            session.scalar(
                select(func.max(CriteriaConfiguration.version)).where(
                    CriteriaConfiguration.vacancy_id == vacancy.id
                )
            )
            or 0
        )
        configuration = CriteriaConfiguration(
            vacancy_id=vacancy.id,
            version=version + 1,
            job_description_hash=description_hash(vacancy.description),
            job_description_snapshot=vacancy.description,
        )
        session.add(configuration)
        session.flush()
        return configuration

    def create_draft(self, vacancy_id):
        with self.db.transaction() as session:
            vacancy = self._vacancy(session, vacancy_id)
            draft = self._new_draft(session, vacancy)
            approved = session.scalar(
                select(CriteriaConfiguration).where(
                    CriteriaConfiguration.vacancy_id == vacancy_id,
                    CriteriaConfiguration.status == "APPROVED",
                )
            )
            if approved:
                draft.analysis_run_id = approved.analysis_run_id
                for old in approved.criteria:
                    values = criterion_input(old)
                    unchanged_source = approved.job_description_hash == draft.job_description_hash
                    draft.criteria.append(
                        self._row(
                            values,
                            draft.job_description_snapshot,
                            created_by=old.created_by,
                            original=old.original_extraction,
                            preserve_acknowledgement=unchanged_source,
                        )
                    )
            session.flush()
            return draft.id

    @staticmethod
    def _row(
        values, description, created_by="MANUAL", original=None, preserve_acknowledgement=True
    ):
        content = {field: getattr(values, field) for field in CONTENT_FIELDS}
        return JobCriterion(
            criterion_key=values.criterion_id or uuid4().hex,
            **content,
            weight=values.weight,
            display_order=values.display_order,
            evidence_status=verify_evidence(values.source_excerpt, description),
            evidence_acknowledged=values.evidence_acknowledged and preserve_acknowledgement,
            acknowledgement_note=values.acknowledgement_note if preserve_acknowledgement else "",
            created_by=created_by,
            original_extraction=original,
        )

    def save_draft(self, configuration_id, criteria, expected_revision):
        values = [CriterionInput.model_validate(value) for value in criteria]
        if len(values) > 50:
            raise ATSError("Use at most 50 criteria.")
        orders = [value.display_order for value in values]
        if len(set(orders)) != len(orders):
            raise ATSError("Each display order must be unique. Use 1, 2, 3… to reorder criteria.")
        keys = [value.criterion_id for value in values if value.criterion_id]
        if len(keys) != len(set(keys)):
            raise ATSError("Duplicate criterion references are not allowed.")
        with self.db.transaction() as session:
            draft = self._editable(session, configuration_id, expected_revision)
            previous = {row.criterion_key: row for row in draft.criteria}
            new_rows = []
            for value in values:
                old = previous.get(value.criterion_id)
                if value.criterion_id and old is None:
                    raise ATSError("Unknown criterion reference. Refresh the editor.")
                origin, original, keep_ack = "MANUAL", None, True
                if old:
                    original, origin = old.original_extraction, old.created_by
                    content = {field: getattr(value, field) for field in CONTENT_FIELDS}
                    if original and content != original:
                        origin = "AI_MODIFIED"
                    keep_ack = value.source_excerpt == old.source_excerpt
                    # An edited excerpt must be reviewed again. Verification is always recomputed.
                new_rows.append(
                    self._row(value, draft.job_description_snapshot, origin, original, keep_ack)
                )
            draft.criteria.clear()
            session.flush()  # release old criterion keys before inserting edited rows
            draft.criteria.extend(new_rows)
            draft.revision += 1
            session.flush()
            return draft.revision

    @staticmethod
    def _editable(session, configuration_id, expected_revision):
        draft = session.get(CriteriaConfiguration, configuration_id)
        if draft is None:
            raise ATSError("Configuration no longer exists.")
        if draft.status != "DRAFT":
            raise ATSError("Approved versions are immutable. Create a new draft to make changes.")
        if draft.revision != expected_revision:
            raise ATSError(
                "This draft changed in another session. Refresh before editing or approving."
            )
        return draft

    @staticmethod
    def issues(configuration, current_description):
        issues = []
        if configuration.job_description_hash != description_hash(current_description):
            issues.append("The job description changed. Re-analyze it before approving this draft.")
        if declares_no_requirements(current_description):
            issues.append("Add actual requirements to the job description before enabling scoring.")
        if not configuration.criteria:
            issues.append("Add at least one criterion.")
        if any(is_absence_criterion(row) for row in configuration.criteria):
            issues.append("Remove statements that say no qualification is required.")
        if any(row.weight is None for row in configuration.criteria):
            issues.append("Assign a whole-number percentage weight to every criterion.")
        if sum(row.weight or 0 for row in configuration.criteria) != 100:
            issues.append("Weights must total exactly 100%.")
        for row in configuration.criteria:
            if (
                verify_evidence(row.source_excerpt, configuration.job_description_snapshot)
                != "VERIFIED"
            ):
                if not row.evidence_acknowledged or not row.acknowledgement_note.strip():
                    issues.append(
                        f"{row.name}: correct the source excerpt or acknowledge the evidence issue "
                        "with a review note."
                    )
        return issues

    def approve(self, configuration_id, expected_revision, reviewer=None):
        reviewer = (reviewer or "").strip() or None
        if reviewer and len(reviewer) > 200:
            raise ATSError("Reviewer identifier must be at most 200 characters.")
        with self.db.transaction() as session:
            draft = self._editable(session, configuration_id, expected_revision)
            vacancy = self._vacancy(session, draft.vacancy_id)
            issues = self.issues(draft, vacancy.description)
            if issues:
                raise ATSError(" ".join(issues))
            previous = session.scalar(
                select(CriteriaConfiguration).where(
                    CriteriaConfiguration.vacancy_id == draft.vacancy_id,
                    CriteriaConfiguration.status == "APPROVED",
                )
            )
            if previous:
                previous.status = "SUPERSEDED"
                session.flush()
            draft.status = "APPROVED"
            draft.approved_at, draft.approved_by = now(), reviewer
            session.flush()
            return draft.version

    def activate_entered_weights(self, draft_id: int, *, mode: str, rules: str = ""):
        """Apply JD-time weights and activate a saved, auditable configuration.

        System defaults are identified by SYSTEM_DEFAULT, not attributed to HR.
        Only source-verified criteria can be activated without a human review.
        """
        if mode not in {"DEFAULT", "MANUAL"}:
            raise ATSError("Invalid weighting mode.")
        manual = parse_manual_weights(rules) if mode == "MANUAL" else None
        with self.db.transaction() as session:
            draft = session.get(CriteriaConfiguration, draft_id)
            if draft is None or draft.status != "DRAFT":
                raise ATSError("A current editable job-criteria draft is required.")
            vacancy = self._vacancy(session, draft.vacancy_id)
            if draft.job_description_hash != description_hash(vacancy.description):
                raise ATSError("The JD changed during criteria extraction. Analyze again.")
            criteria = sorted(draft.criteria, key=lambda row: row.display_order)
            if not criteria or declares_no_requirements(vacancy.description):
                raise CriteriaSetupBlocked("empty", "No job requirements are defined.")
            if any(is_absence_criterion(row) for row in criteria):
                raise CriteriaSetupBlocked(
                    "review", "Remove statements that say no qualification is required.",
                )
            if manual is not None:
                names = [row.name.casefold() for row in criteria]
                if len(names) != len(set(names)) or set(names) != set(manual):
                    raise CriteriaSetupBlocked(
                        "review",
                        "Manual weight names must exactly match the extracted JD criteria. "
                        "Edit the saved draft to resolve differences."
                    )
                weights = [manual[row.name.casefold()] for row in criteria]
            else:
                weights = default_weights(criteria)
            for row, weight in zip(criteria, weights, strict=True):
                row.weight = weight
            # Do not silently acknowledge model excerpts without textual support.
            if any(row.evidence_status != "VERIFIED" for row in criteria):
                raise CriteriaSetupBlocked(
                    "review",
                    "Some model-extracted JD excerpts were not verified. "
                    "Review the draft; automatic activation is blocked."
                )
            if any(row.requirement_type == "UNCLEAR" or (
                row.category == "Technical skills" and independent_criteria_needed(
                    row.name, row.description, row.source_excerpt,
                )
            ) for row in criteria):
                raise CriteriaSetupBlocked(
                    "review",
                    "Review the JD criteria in the JD Requirements tab before enabling scoring. "
                    "Separate independent skills and mark each as Required or Preferred."
                )
            # The existing database approval trigger validates evidence + total.
            previous = session.scalar(
                select(CriteriaConfiguration).where(
                    CriteriaConfiguration.vacancy_id == draft.vacancy_id,
                    CriteriaConfiguration.status == "APPROVED",
                )
            )
            if previous is not None:
                previous.status = "SUPERSEDED"
                session.flush()
            draft.status = "APPROVED"
            draft.approved_at = now()
            draft.approved_by = (
                "SYSTEM_DEFAULT_NOT_HR" if mode == "DEFAULT"
                else "USER_ENTERED_JD_WEIGHTS"
            )
            session.flush()
            return draft.version
