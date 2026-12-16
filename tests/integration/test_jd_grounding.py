from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config

from job_hire_ai.ai.provider import AnalysisOutput
from job_hire_ai.ai.schemas import Category, ExtractedCriterion, Extraction, RequirementType
from job_hire_ai.database.models import CriteriaConfiguration, now
from job_hire_ai.errors import ATSError
from job_hire_ai.schemas import VacancyInput
from job_hire_ai.settings import ROOT
from job_hire_ai.ui import _configure_jd_weighting
from tests.test_job_matching import make_data


def proposal(name, desc, quote):
    return ExtractedCriterion(
        name=name, category=Category.TECHNICAL_SKILLS, description=desc,
        requirement_type=RequirementType.REQUIRED, source_excerpt=quote,
        uncertainty="", extraction_notes="",
    )


def mock_rows(ats, *rows):
    provider = Mock()
    provider.analyze.return_value = AnalysisOutput(
        Extraction(criteria=list(rows)), "test-model", "test-digest", 1,
    )
    ats.job_analysis.provider = provider


@pytest.mark.parametrize("quote", ["Redis\nJava", "Redis"])
def test_bare_list_splits_group_omits_hobby_and_does_not_enable_scoring(ats, quote):
    vacancy = ats.vacancies.create(VacancyInput(
        weighting_mode="DEFAULT", title="Software engineer",
        description="Redis\nJava\nPlaying Tennis",
    ))
    mock_rows(ats, proposal("Technical skills", "Redis and Java", quote),
              proposal("Playing Tennis", "Playing Tennis", "Playing Tennis"))
    with pytest.raises(ATSError, match="Review the JD criteria"):
        _configure_jd_weighting(ats, vacancy.id)
    config, = ats.criteria.history(vacancy.id)
    assert config.status == "DRAFT"
    assert [(r.name, r.requirement_type) for r in config.criteria] == [
        ("Redis", "UNCLEAR"), ("Java", "UNCLEAR"),
    ]
    assert not ats.job_matching.ready(vacancy.id)


def test_single_skill_category_aliases_are_removed_but_real_experience_is_kept(ats):
    experience = "Required: 3 years of backend development."
    description = f"C++\nPython\nGo\n{experience}"
    mock_rows(
        ats, proposal("Technical skills", "C++", "C++"),
        proposal("Professional experience", "Go", "Go").model_copy(
            update={"category": Category.EXPERIENCE},
        ),
        proposal("Professional experience", "3 years of backend development", experience)
        .model_copy(update={"category": Category.EXPERIENCE}),
    )
    rows = ats.job_analysis.suggest_for_form(description)
    assert {row.name: row.source_excerpt for row in rows} == {
        "C++": "C++", "Python": "Python", "Go": "Go", "Professional experience": experience,
    }
    assert len(rows) == 4
    assert sum(row.weight for row in rows) == 100


def test_separated_skills_have_independent_matching_and_weights(ats, pdf):
    vacancy = ats.vacancies.create(VacancyInput(
        weighting_mode="DEFAULT", title="Software engineer",
        description="Required: Redis and Java.",
    ))
    mock_rows(ats, proposal("Technical skills", "Redis and Java", vacancy.description))
    _configure_jd_weighting(ats, vacancy.id)
    config, = ats.criteria.history(vacancy.id)
    assert [(r.name, r.requirement_type, r.weight) for r in config.criteria] == [
        ("Redis", "REQUIRED", 50), ("Java", "REQUIRED", 50),
    ]
    document_id, _ = make_data(ats, vacancy, pdf)
    match = ats.job_matching.match_document(document_id)
    statuses = {row["name"]: row["status"] for row in match.criteria_results}
    assert statuses == {"Redis": "NOT_EVIDENCED", "Java": "EVIDENCED"}
    assert ats.candidate_scoring.score_document(document_id).documented_weight == 50


def test_source_wording_overrides_model_priority_and_ignores_negated_criterion(ats):
    vacancy = ats.vacancies.create(VacancyInput(
        weighting_mode="DEFAULT", title="Software engineer",
        description="Java is not required. Redis is preferred.",
    ))
    mock_rows(ats, proposal("Java", "Java", "Java"),
              proposal("Redis", "Redis", "Redis"))
    _configure_jd_weighting(ats, vacancy.id)
    config, = ats.criteria.history(vacancy.id)
    assert [(r.name, r.requirement_type, r.weight) for r in config.criteria] == [
        ("Redis", "PREFERRED", 100),
    ]


def test_alternatives_are_not_independent_mandatory_criteria(ats):
    vacancy = ats.vacancies.create(VacancyInput(
        weighting_mode="DEFAULT", title="Software engineer",
        description="Java or Redis is required.",
    ))
    mock_rows(ats, proposal("Java", "Java", "Java"),
              proposal("Redis", "Redis", "Redis"))
    with pytest.raises(ATSError, match="Review the JD criteria"):
        _configure_jd_weighting(ats, vacancy.id)
    assert not ats.job_matching.ready(vacancy.id)


def test_exact_quote_for_wrong_technology_does_not_enable_scoring(ats):
    vacancy = ats.vacancies.create(VacancyInput(
        weighting_mode="DEFAULT", title="Software engineer",
        description="Java is required.",
    ))
    mock_rows(ats, proposal("Redis", "Redis", "Java is required"))
    with pytest.raises(ATSError, match="Review the JD criteria"):
        _configure_jd_weighting(ats, vacancy.id)
    assert not ats.job_matching.ready(vacancy.id)


def test_upgrade_retires_grouped_automatic_but_preserves_human_approval(ats):
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["database_url"] = ats.db.engine.url.render_as_string()
    command.downgrade(config, "2d284e15f3c1")
    ids = []
    for reviewer in ("SYSTEM_DEFAULT_NOT_HR", "HR"):
        job = ats.vacancies.create(VacancyInput(title="Test job", description="Redis\nJava"))
        draft_id = ats.criteria.create_draft(job.id)
        criterion = {
            **proposal("Technical skills", "Redis and Java", job.description).model_dump(),
            "weight": 100, "display_order": 1,
        }
        ats.criteria.save_draft(draft_id, [criterion], 1)
        with ats.db.transaction() as session:
            stored = session.get(CriteriaConfiguration, draft_id)
            stored.status, stored.approved_by, stored.approved_at = "APPROVED", reviewer, now()
        assert ats.job_matching.ready(job.id)
        ids.append((job.id, draft_id))
    command.upgrade(config, "head")
    (automatic_job, automatic_version), (manual_job, manual_version) = ids
    assert ats.criteria.get(automatic_version).status == "SUPERSEDED"
    assert [r.name for r in ats.criteria.get(automatic_version).criteria] == ["Technical skills"]
    assert not ats.job_matching.ready(automatic_job)
    assert ats.criteria.get(manual_version).status == "APPROVED"
    assert ats.job_matching.ready(manual_job)
