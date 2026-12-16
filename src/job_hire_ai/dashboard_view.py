"""Project persisted pipeline stages and current evidence scores into the dashboard."""

from collections import Counter

from job_hire_ai.services.llama_scoring_service import evidence_classification
from job_hire_ai.services.pipeline_service import PIPELINE_STAGES

STAGE_LABELS = {
    "TEXT_EXTRACTION": "Reading CV",
    "EMBEDDING": "Indexing CV",
    "PROFILE_EXTRACTION": "Extracting profile",
    "EVIDENCE_VALIDATION": "Verifying evidence",
    "MATCHING": "Matching JD requirements",
    "SCORING": "Calculating score",
}
STAGE_STATUS = {
    "PENDING": "Queued", "RUNNING": "Running", "COMPLETED": "Complete",
    "FAILED": "Failed", "WAITING": "Waiting",
}
AUTOMATIC_STAGES = tuple(stage for stage in PIPELINE_STAGES if stage in STAGE_LABELS)
EVIDENCE_LABELS = {
    "EVIDENCED": "Verified evidence",
    "NOT_EVIDENCED": "No evidence found",
    "REVIEW_REQUIRED": "Needs review",
}


def cv_processing_label(state):
    return {"Queued": "Processing", "Running": "Processing", "Scored": "Complete"}.get(
        state, state,
    )


def processing_state(item, has_score, criteria_ready):
    for raw_status in ("FAILED", "RUNNING", "PENDING"):
        for stage in AUTOMATIC_STAGES:
            if item.get(stage) == raw_status:
                return STAGE_STATUS[raw_status], STAGE_LABELS[stage]
    if has_score:
        return "Scored", "Score ready"
    for stage in AUTOMATIC_STAGES:
        if item.get(stage) == "WAITING":
            if stage in {"MATCHING", "SCORING"} and not criteria_ready:
                return "Waiting", "JD requirements need approval"
            return "Waiting", STAGE_LABELS[stage]
    return "Waiting", "Current score pending" if criteria_ready else "JD requirements need approval"


def candidate_results(job, items, scores, criteria_ready, reviewed=None):
    reviewed = reviewed or {}
    by_document = {}
    # The service returns newest scores first within each document.
    for score in scores:
        if score.vacancy_id == job.id:
            by_document.setdefault(score.document_id, score)
    results = []
    for item in items:
        if item["Job ID"] != job.id:
            continue
        score = by_document.get(item["CV"])
        state, stage = processing_state(item, score is not None, criteria_ready)
        review = reviewed.get(item["CV"]) if score else None
        if review is not None:
            effective_score = review["score"]
            unresolved = review["review_weight"]
            findings = review["breakdown"]
            name_key, status_key = "criterion", "HR status"
        elif score is not None:
            effective_score = score.documented_weight
            unresolved = score.review_weight
            findings = getattr(score, "criterion_breakdown", ())
            name_key, status_key = "name", "evidence_status"
        else:
            effective_score, unresolved, findings = None, 0, ()
            name_key, status_key = "name", "evidence_status"
        verified = [r[name_key] for r in findings if r[status_key] == "EVIDENCED"]
        needs_review = [
            (r[name_key], r["weight"]) for r in findings if r[status_key] == "REVIEW_REQUIRED"
        ]
        results.append({
            "CV ID": item["CV"],
            "Filename": item["Filename"],
            "Candidate name": item.get("Candidate name") or "",
            "Application": item["Application"],
            "Status": state,
            "Stage": stage,
            "Score": effective_score,
            "HR review": review,
            "Verified requirements": " ".join(verified),
            "Unresolved requirements": needs_review,
            "Classification": evidence_classification(
                effective_score, unresolved, job.good_threshold, job.medium_threshold,
            ) if effective_score is not None else None,
        })
    return results, by_document


def result_counts(results):
    statuses = Counter(row["Status"] for row in results)
    return {
        "CVs uploaded": len(results),
        "Scored": sum(row["Score"] is not None for row in results),
        "In pipeline": statuses["Queued"] + statuses["Running"] + statuses["Waiting"],
        "Failed": statuses["Failed"],
    }


def filter_results(results, query, selection):
    query = query.strip().casefold()
    return [
        row for row in results
        if (selection == "All CVs" or selection in {
            row["Status"], cv_processing_label(row["Status"]), row["Classification"],
        })
        and any(query in str(row.get(field, "")).casefold() for field in (
            "Filename", "CV ID", "Application", "Candidate name", "Verified requirements",
        ))
    ]


def stage_details(item):
    return [
        {
            "Stage": STAGE_LABELS[stage],
            "Status": STAGE_STATUS.get(item.get(stage), "Unavailable"),
            "Attempts": item.get(f"{stage}_attempts"),
            "Details": item.get(f"{stage}_error") or "",
        }
        for stage in AUTOMATIC_STAGES
    ]
