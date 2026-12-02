"""Dashboard state and score projections use only persisted results for the selected job."""

from types import SimpleNamespace

from job_hire_ai.dashboard_view import (
    candidate_results,
    filter_results,
    processing_state,
    result_counts,
    stage_details,
)


def item(job_id, document_id, **stages):
    return {
        "Job ID": job_id, "CV": document_id, "Application": document_id + 100,
        "Filename": f"candidate_{document_id}.pdf", **stages,
    }


def test_job_results_use_latest_matching_scope_and_keep_zero_scores():
    job = SimpleNamespace(id=1, good_threshold=75, medium_threshold=45)
    uploaded = [item(1, 1, SCORING="COMPLETED", HR_REVIEW="WAITING"),
                item(1, 2, TEXT_EXTRACTION="PENDING"), item(2, 3, SCORING="COMPLETED")]
    scores = [SimpleNamespace(document_id=1, vacancy_id=1, documented_weight=0, review_weight=0),
              SimpleNamespace(document_id=1, vacancy_id=1, documented_weight=100, review_weight=0),
              SimpleNamespace(document_id=3, vacancy_id=2, documented_weight=100, review_weight=0)]
    results, snapshots = candidate_results(job, uploaded, scores, criteria_ready=True)
    assert list(snapshots) == [1]
    assert [(row["CV ID"], row["Score"], row["Classification"]) for row in results] == [
        (1, 0, "Weak"), (2, None, None),
    ]
    assert result_counts(results) == {"CVs uploaded": 2, "Scored": 1, "In pipeline": 1, "Failed": 0}
    assert filter_results(results, " candidate_1 ", "Weak") == results[:1]
    assert filter_results(results, "101", "Scored") == results[:1]
    assert filter_results(results, "candidate_1", "Queued") == []


def test_dashboard_explains_waits_and_failures_without_counting_hr_review():
    pending = item(1, 1, TEXT_EXTRACTION="COMPLETED", MATCHING="WAITING", SCORING="WAITING")
    assert processing_state(pending, False, False) == ("Waiting", "JD requirements need approval")
    failed = item(
        1, 2, EMBEDDING="FAILED", EMBEDDING_error="Ollama unavailable", EMBEDDING_attempts=3,
    )
    assert processing_state(failed, False, True) == ("Failed", "Indexing CV")
    details = stage_details(failed)
    assert details[1] == {
        "Stage": "Indexing CV", "Status": "Failed", "Attempts": 3, "Details": "Ollama unavailable",
    }
    assert len(details) == 6
    stale = item(1, 3, SCORING="COMPLETED", HR_REVIEW="WAITING")
    assert processing_state(stale, False, True) == ("Waiting", "Current score pending")
    assert processing_state(stale, True, True) == ("Scored", "Score ready")
