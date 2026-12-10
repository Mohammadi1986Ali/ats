"""Regression cases for evidence context and matching ruleset upgrades."""
from pathlib import Path

import pymupdf
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from job_hire_ai.database.models import (
    CandidateScoreSnapshot,
    DocumentPipelineStage,
    JobMatchResult,
)
from job_hire_ai.schemas import VacancyInput
from job_hire_ai.services import candidate_scoring_service, job_matching_service
from job_hire_ai.services.pipeline_service import PipelineService
from tests.test_job_matching import approve_criteria, make_data


def _setup(ats, text):
    job = ats.vacancies.create(VacancyInput(title="Docker", description="Docker required."))
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        for index, line in enumerate(text.splitlines()):
            # Separate PDF blocks, as often happens with headings and bullets.
            page.insert_text((72, 72 + 28 * index), line)
        doc_id, _ = make_data(ats, job, pdf.tobytes(), supported=False)
    approve_criteria(ats, job, names=("Docker",), category="Technical skills")
    return job.id, doc_id


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Technologies I have not used:\nDocker", 0),
        ("Technologies I have not used:\n- Docker\n- Redis", 0),
        ("Technologies I have not used:\nDocker\nProjects:\nDeployed with Docker.", 100),
    ],
)
def test_literal_skills_respect_section_context(ats, text, expected):
    _, doc_id = _setup(ats, text)
    finding = ats.job_matching.match_document(doc_id).criteria_results[0]
    assert ats.candidate_scoring.score_document(doc_id).documented_weight == expected
    assert [citation["source_excerpt"] for citation in finding["evidence"]] == (
        ["Deployed with Docker."] if expected else []
    )


def test_upgrade_hides_and_recalculates_stale_scores_without_losing_history(ats, monkeypatch):
    job_id, doc_id = _setup(ats, "Technologies I have not used:\nDocker")
    with monkeypatch.context() as legacy:
        source_lines = job_matching_service._source_lines
        legacy.setattr(job_matching_service, "MATCH_VERSION", "literal-verified-v2")
        legacy.setattr(candidate_scoring_service, "MATCH_VERSION", "literal-verified-v2")
        legacy.setattr(job_matching_service, "_source_lines", lambda source: (
            (segment, line, False) for segment, line, _ in source_lines(source)
        ))
        old_match = ats.job_matching.match_document(doc_id)
        old_score = ats.candidate_scoring.score_document(doc_id)
        assert old_score.documented_weight == 100

    with ats.db.transaction() as session:
        for stage in session.scalars(select(DocumentPipelineStage).where(
            DocumentPipelineStage.document_id == doc_id,
        )):
            stage.status = "COMPLETED"

    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.attributes["database_url"] = ats.db.engine.url.render_as_string()
    command.downgrade(config, "4f59326c2e8a")
    command.upgrade(config, "head")

    assert not ats.candidate_scoring.list_for_vacancy(job_id)
    assert not ats.job_matching.list_for_vacancy(job_id)
    pipeline = PipelineService(
        ats.db, ats.documents, ats.pipeline.data_dir,
        matching_enabled=True, scoring_enabled=True,
    )
    assert pipeline.process_matching_next()  # Queues the stale match.
    assert pipeline.process_matching_next()  # Reuses the existing CV profile.
    assert pipeline.process_scoring_next()

    current = ats.candidate_scoring.list_for_vacancy(job_id)
    assert len(current) == 1
    assert current[0].documented_weight == 0
    assert current[0].id != old_score.id
    assert current[0].match_result_id != old_match.id
    assert ats.candidate_scoring.score_document(doc_id).id == current[0].id
    assert not pipeline.process_matching_next()
    assert not pipeline.process_scoring_next()
    with ats.db.transaction() as session:
        assert session.get(JobMatchResult, old_match.id).method_version == "legacy"
        assert session.get(CandidateScoreSnapshot, old_score.id).documented_weight == 100
