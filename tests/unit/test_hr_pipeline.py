from types import SimpleNamespace

from job_hire_ai.hr_pipeline_ui import _stage_cells, cv_progress_rows, stage_totals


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


def test_stage_progress_only_marks_fully_completed_stages_with_check():
    done = "".join(_stage_cells(("Reading CV", 0, 0, 15, 0, 0)))
    waiting = "".join(_stage_cells(("Calculating score", 0, 0, 10, 0, 5)))
    missing = "".join(_stage_cells(("Indexing CV", 0, 0, 14, 0, 0, 1)))
    assert 'aria-label="Complete"' in done and "15 / 15" in done
    assert 'aria-label="Waiting"' in waiting and "10 / 15" in waiting
    assert 'aria-label="Not recorded"' in missing and "14 / 15" in missing
    assert 'aria-label="Complete"' not in waiting + missing
