from types import SimpleNamespace

from job_hire_ai.hr_pipeline_ui import cv_progress_rows, stage_totals


def test_stage_totals_distinguish_waiting_from_missing():
    rows = list(stage_totals([
        {"TEXT_EXTRACTION": "PENDING", "EMBEDDING": "WAITING"},
        {"TEXT_EXTRACTION": "RUNNING", "EMBEDDING": "WAITING"},
        {"TEXT_EXTRACTION": "COMPLETED"},
        {"TEXT_EXTRACTION": "FAILED"},
    ]))
    assert rows[0] == ("Reading CV", 1, 1, 1, 1, 0, 0)
    assert rows[1] == ("Indexing CV", 0, 0, 0, 0, 2, 2)
    assert all(sum(row[1:]) == 4 for row in rows)



def test_cv_progress_treats_zero_and_unresolved_scores_as_scored():
    job = SimpleNamespace(id=1, title="Java Developer")
    score = SimpleNamespace(vacancy_id=1, document_id=5, documented_weight=0, review_weight=100)
    ats = SimpleNamespace(
        criteria=SimpleNamespace(current_approved_job_ids=lambda jobs: {1}),
        candidate_scoring=SimpleNamespace(list_for_vacancies=lambda jobs: [score]),
    )
    items = [{"Job ID": 1, "CV": 5, "Filename": "CV.pdf", "SCORING": "COMPLETED"}]
    assert cv_progress_rows(ats, [job], items) == [
        (5, "CV.pdf", "Java Developer", "Score ready", "Scored"),
    ]
