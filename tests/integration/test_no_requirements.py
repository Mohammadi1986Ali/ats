import json
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config

from job_hire_ai.ai.job_analysis import JobAnalysisService
from job_hire_ai.ai.provider import AnalysisOutput
from job_hire_ai.ai.schemas import Extraction
from job_hire_ai.database.models import CriteriaConfiguration, now
from job_hire_ai.errors import ATSError
from job_hire_ai.schemas import VacancyInput
from job_hire_ai.settings import ROOT


def criterion(name, excerpt, weight=None, order=1):
    return {
        "name": name,
        "category": "Technical skills",
        "description": excerpt,
        "requirement_type": "REQUIRED",
        "source_excerpt": excerpt,
        "extraction_notes": "",
        "uncertainty": "",
        "weight": weight,
        "display_order": order,
    }


@pytest.mark.parametrize("with_real_skill", [False, True])
def test_model_absence_statement_never_becomes_a_criterion(ats, with_real_skill):
    description = "No required skills."
    rows = [criterion("No required skills", "No required skills.")]
    if with_real_skill:
        description += "\nSQL experience is preferred."
        rows.append({
            **criterion("SQL", "SQL experience is preferred."),
            "requirement_type": "PREFERRED",
        })
    # The model protocol must not supply weights or display order.
    extracted = [{k: v for k, v in row.items() if k not in {"weight", "display_order"}}
                 for row in rows]
    provider = Mock()
    provider.analyze.return_value = AnalysisOutput(
        Extraction.model_validate_json(json.dumps({"criteria": extracted})),
        "test-model", "test-digest", 1,
    )
    vacancy = ats.vacancies.create(VacancyInput(title="Test job", description=description))
    draft_id = JobAnalysisService(ats.db, provider, ats.ollama_settings).analyze(vacancy.id)
    assert [row.name for row in ats.criteria.get(draft_id).criteria] == (
        ["SQL"] if with_real_skill else []
    )
    if with_real_skill:
        ats.criteria.activate_entered_weights(draft_id, mode="DEFAULT")
        assert ats.criteria.get(draft_id).criteria[0].weight == 100
    else:
        with pytest.raises(ATSError, match="No job requirements"):
            ats.criteria.activate_entered_weights(draft_id, mode="DEFAULT")
        assert not ats.job_matching.ready(vacancy.id)


def test_absence_draft_cannot_be_approved_in_either_mode(ats):
    description = "No specific qualifications are required. SQL experience is preferred."
    vacancy = ats.vacancies.create(VacancyInput(title="Test job", description=description))
    draft_id = ats.criteria.create_draft(vacancy.id)
    revision = ats.criteria.save_draft(
        draft_id, [criterion("No qualifications required", description.split(".")[0], 100)], 1,
    )
    with pytest.raises(ATSError, match="Remove statements"):
        ats.criteria.approve(draft_id, revision)
    with pytest.raises(ATSError, match="Remove statements"):
        ats.criteria.activate_entered_weights(
            draft_id, mode="MANUAL", rules="No qualifications required = 100",
        )


def test_upgrade_retires_invalid_approval_without_deleting_history(ats):
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["database_url"] = ats.db.engine.url.render_as_string()
    command.downgrade(config, "78f23bcab901")
    bad = ats.vacancies.create(VacancyInput(title="Test job", description="No required skills."))
    good = ats.vacancies.create(VacancyInput(title="SQL job", description="SQL is required."))
    bad_id = ats.criteria.create_draft(bad.id)
    good_id = ats.criteria.create_draft(good.id)
    ats.criteria.save_draft(bad_id, [criterion("No required skills", bad.description, 100)], 1)
    ats.criteria.save_draft(good_id, [criterion("SQL", good.description, 100)], 1)
    with ats.db.transaction() as session:
        # Seed the historically valid database state without calling the new guard.
        for config_id in (bad_id, good_id):
            configuration = session.get(CriteriaConfiguration, config_id)
            configuration.status = "APPROVED"
            configuration.approved_at = now()
    assert ats.job_matching.ready(bad.id)
    command.upgrade(config, "head")
    historical = ats.criteria.get(bad_id)
    assert historical.status == "SUPERSEDED"
    assert [(row.name, row.weight) for row in historical.criteria] == [("No required skills", 100)]
    assert not ats.job_matching.ready(bad.id)
    assert ats.job_matching.ready(good.id)
