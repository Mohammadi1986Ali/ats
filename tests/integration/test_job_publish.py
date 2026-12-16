import pytest

from job_hire_ai.ai.schemas import CriterionInput
from job_hire_ai.errors import ATSError
from job_hire_ai.schemas import VacancyInput
from job_hire_ai.services import vacancy_service


def criteria(name, quote, **overrides):
    data = {
        "name": name, "category": "Technical skills", "description": name,
        "requirement_type": "REQUIRED", "source_excerpt": quote, "weight": 100,
        "display_order": 1,
    }
    return CriterionInput(**(data | overrides))


@pytest.mark.parametrize("rows", [
    [], [criteria("Java", "Not in the job description")],
    [criteria("Java", "Java.", weight=75)],
    [criteria("Java", "Java.", requirement_type="UNCLEAR")],
])
def test_publish_cannot_create_job_without_valid_criteria(ats, rows):
    values = VacancyInput(title="Developer", description="Required: Java.")
    with pytest.raises(ATSError):
        ats.vacancies.publish(values, rows)
    assert not ats.vacancies.list()


def test_job_and_criteria_changes_roll_back_together(ats, pdf, monkeypatch):
    prior_values = VacancyInput(title="Developer", description="Required: Java.")
    job = ats.vacancies.publish(prior_values, [criteria("Java", "Java.")])
    assert ats.documents.upload_batch(job.id, [("sample.pdf", pdf)])[0].success
    prior, = ats.criteria.history(job.id)
    next_values = VacancyInput(title="New developer", description="Required: Redis.")
    ats.vacancies.save_form({"description": next_values.description}, job.id)

    activate = vacancy_service._publish_criteria

    def fail_after_activation(*args, **kwargs):
        activate(*args, **kwargs)
        raise ATSError("Simulated failure.")

    monkeypatch.setattr(vacancy_service, "_publish_criteria", fail_after_activation)
    with pytest.raises(ATSError, match="Simulated failure"):
        ats.vacancies.publish(
            next_values, [criteria("Redis", "Redis.")],
            vacancy_id=job.id, expected_description=prior_values.description,
        )
    saved, = ats.vacancies.list()
    assert saved.description == prior_values.description and saved.title == prior_values.title
    retained, = ats.criteria.history(job.id)
    assert retained.id == prior.id and retained.status == "APPROVED"
    assert ats.job_matching.ready(job.id)
    assert len(ats.applications.list(job.id)) == 1
    assert ats.vacancies.load_form(job.id)["description"] == next_values.description
