"""Source-grounded CV review; scores document evidence, not hiring decisions."""
from collections import defaultdict
from html import escape

import streamlit as st

from job_hire_ai.dashboard_ui import _candidate_workspace
from job_hire_ai.dashboard_view import EVIDENCE_LABELS, candidate_results
from job_hire_ai.services.llama_scoring_service import score_band


def review_summary(rows, outcomes, snapshots, good, medium):
    """Build a CV-specific overview without inventing scores or review decisions."""
    result = []
    for item in rows:
        doc_id = item["CV"]
        outcome = outcomes.get(doc_id)
        score = snapshots.get(doc_id)
        completed = outcome is not None and outcome.status == "COMPLETED"
        points = score.documented_weight if score is not None else (
            outcome.score if completed else None
        )
        result.append({
            "CV ID": doc_id,
            "Application": item["Application"],
            "Filename": item["Filename"],
            "Evidence score": points,
            "Classification": score_band(points, good, medium),
            "Scoring source": "Llama + evidence" if completed else (
                "Literal evidence" if score is not None else "Not scored"
            ),
            "Llama status": outcome.status if outcome is not None else "Not evaluated",
            "Pipeline scoring": item.get("SCORING", "WAITING"),
        })
    return result


def criterion_details(breakdown):
    """Display source excerpts as separate rows, with clear criterion provenance."""
    results = []
    for finding in breakdown or []:
        excerpts = finding.get("evidence") or []
        if not excerpts:
            results.append({
                "Criterion": finding.get("criterion") or finding.get("name"),
                "Weight": finding.get("weight"),
                "Status": finding.get("status"),
                "Reason": finding.get("reason", ""),
                "Source": None,
                "Page": None,
                "Verified excerpt": None,
            })
        for evidence in excerpts:
            results.append({
                "Criterion": finding.get("criterion") or finding.get("name"),
                "Weight": finding.get("weight"),
                "Status": finding.get("status"),
                "Reason": finding.get("reason", ""),
                "Source": evidence.get("source_reference"),
                "Page": evidence.get("page_number"),
                "Verified excerpt": evidence.get("source_excerpt"),
            })
    return results


def evidence_choice_label(evidence):
    """Use human-friendly labels and disclose uncertain or missing provenance."""
    section = evidence.field_path.split(".")[0].replace("_", " ").title()
    location = (
        f"page {evidence.page_number}" if evidence.page_number
        else "page unknown"
    )
    excerpt = " ".join((evidence.source_excerpt or "").split())
    preview = excerpt[:90] + ("…" if len(excerpt) > 90 else "")
    status = (
        "Verified CV quote" if evidence.verification_status == "VERIFIED"
        else "Unverified — do not approve"
    )
    return f"{status} · {section} · {preview} · {location}"


def evidence_record_label(evidence, profile_data):
    """Resolve opaque claim paths to human-readable extracted qualification names."""
    parts = evidence.field_path.split(".")
    section = parts[0].replace("_", " ").title()
    if len(parts) < 2 or not parts[1].isdigit():
        return section
    records = profile_data.get(parts[0]) or []
    index = int(parts[1])
    if index >= len(records) or not isinstance(records[index], dict):
        return f"{section} #{index + 1}"
    record = records[index]
    for field in ("name", "original_wording", "job_title", "employer", "degree",
                  "project_name", "language", "information", "institution"):
        value = record.get(field)
        if isinstance(value, str) and value.strip():
            return f"{section}: {value.strip()[:80]}"
    return f"{section} #{index + 1}"


def evidence_groups(evidence, profile_data):
    """Show identical source text only once, retaining every underlying review ID."""
    groups = {}
    for item in evidence:
        normalized = " ".join((item.source_excerpt or "").split()).casefold()
        # Same quotation can be repeated for multiple extracted skills and
        # PDF blocks on one page. Preserve each distinct evidence ID in the group.
        key = (normalized, item.page_number, item.verification_status)
        groups.setdefault(key, []).append(item)
    result = []
    for group in groups.values():
        group.sort(key=lambda e: (e.field_path, e.id))
        labels = list(dict.fromkeys(evidence_record_label(e, profile_data) for e in group))
        result.append((group, labels))
    return sorted(
        result,
        key=lambda pair: (
            pair[0][0].verification_status != "VERIFIED",
            pair[0][0].page_number or 999999,
            pair[0][0].source_reference or "",
            pair[0][0].source_excerpt.casefold(),
        ),
    )


SECTION_HEADINGS = {
    "experience", "employment", "employment history", "work experience",
    "professional experience", "technical skills", "skills", "education",
    "projects", "certifications", "languages", "language skills",
    "qualifications", "summary", "profile",
}


def is_section_heading(excerpt):
    """Identify obvious section labels without discarding their source records."""
    return " ".join((excerpt or "").split()).strip(":").casefold() in SECTION_HEADINGS


def grouped_evidence_label(grouped):
    items, labels = grouped
    representative = items[0]
    excerpt = " ".join(representative.source_excerpt.split())
    preview = excerpt[:100] + ("…" if len(excerpt) > 100 else "")
    state = "Verified" if representative.verification_status == "VERIFIED" else "Unverified"
    page = f"p. {representative.page_number}" if representative.page_number else "page unknown"
    topic = labels[0] if len(labels) == 1 else f"{len(labels)} linked qualifications"
    return f"{topic} · {preview} · {page} · {state}"


def requirement_evidence(finding, stored_evidence):
    """Join persisted JD matching citations to exact original CV evidence IDs.

    Never infer matches based only on a skill token or similar wording.
    """
    citations = finding.get("evidence") or []
    matched = []
    for item in stored_evidence:
        if item.verification_status != "VERIFIED":
            continue
        if any(
            quote.get("source_reference") == item.source_reference
            and quote.get("source_excerpt") == item.source_excerpt
            and quote.get("page_number") == item.page_number
            for quote in citations
        ):
            matched.append(item)
    return matched


def _scoring_evidence(document_id, findings):
    st.html('<h3 class="ats-jobs-toolbar-title">Scoring evidence</h3>')
    for finding in findings:
        criterion_id = finding["criterion_id"]
        status = EVIDENCE_LABELS.get(finding["status"], "Unresolved")
        label = f"{finding['criterion']} · {finding['weight']}% weight · {status}"
        with st.expander(label, key=f"ats_scoring_evidence_{document_id}_{criterion_id}"):
            citations = dict.fromkeys(
                (quote.get("source_reference"), quote.get("page_number"), quote["source_excerpt"])
                for quote in finding.get("evidence") or [] if quote.get("source_excerpt")
            )
            if not citations:
                st.caption("No matching quote was found in the CV.")
            for index, (_, page, excerpt) in enumerate(citations):
                key = f"ats_scoring_quote_{document_id}_{criterion_id}_{index}"
                with st.container(border=True, gap="xxsmall", key=key):
                    caption = f"Page {page}" if page else "CV excerpt"
                    st.html(
                        '<figure class="ats-scoring-quote">'
                        f'<figcaption>{escape(caption)}</figcaption>'
                        f'<blockquote>{escape(excerpt)}</blockquote></figure>'
                    )


def candidate_review(ats, job, *, vacancies=None):
    """Use exactly the same score and CV viewer as the job's Candidates tab."""
    scope = f"review_{job.id if job else 'all'}"
    _, all_items = ats.pipeline.overview(job.id if job else None)
    if not all_items:
        st.info("No uploaded CVs for this job." if job else "No uploaded CVs yet.")
        return
    job_map = {job.id: job} if job else (vacancies or {v.id: v for v in ats.vacancies.list()})
    by_job = defaultdict(list)
    for item in all_items:
        by_job[item["Job ID"]].append(item)
    current_jobs = [job_map[job_id] for job_id in by_job if job_id in job_map]
    ready = ats.criteria.current_approved_job_ids(current_jobs)
    scores = ats.candidate_scoring.list_for_vacancies(by_job)
    reviewed = ats.hr_scores.current_for_evidence_scores(scores)
    by_score_job = defaultdict(list)
    for score in scores:
        by_score_job[score.vacancy_id].append(score)
    results, snapshots = [], {}
    for vacancy in current_jobs:
        rows, saved = candidate_results(
            vacancy, by_job[vacancy.id], by_score_job[vacancy.id], vacancy.id in ready,
            reviewed=reviewed,
        )
        for row in rows:
            row["Job"] = vacancy.title
        results.extend(rows)
        snapshots.update(saved)
    with st.container(key="ats_review_workspace", gap="small"):
        _candidate_workspace(ats, job, results, all_items, snapshots, scope=scope)
