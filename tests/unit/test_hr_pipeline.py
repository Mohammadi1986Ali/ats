from job_hire_ai.hr_pipeline_ui import stage_totals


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
