"""Source-grounded CV review; scores document evidence, not hiring decisions."""
from collections import Counter
from html import escape

import pandas as pd
import streamlit as st

from job_hire_ai.cv_summary import cv_summary_html, cv_summary_warnings
from job_hire_ai.errors import ATSError
from job_hire_ai.services.candidate_scoring_service import as_assessment
from job_hire_ai.services.llama_scoring_service import evidence_classification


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
        review = score.review_weight if score is not None else (
            outcome.review_weight if completed else None
        )
        result.append({
            "CV ID": doc_id,
            "Application": item["Application"],
            "Filename": item["Filename"],
            "Evidence score": points,
            "Classification": evidence_classification(points, review, good, medium),
            "Review needed (%)": review,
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


def candidate_review(ats, job, *, vacancies=None):
    scope = job.id if job else "all"
    _, all_items = ats.pipeline.overview(job.id if job else None)
    if not all_items:
        st.info("No uploaded CVs for this job.")
        return
    search_box, cv_box = st.columns([1, 2], vertical_alignment="center")
    search = search_box.text_input(
        "Search CVs", key=f"hr_review_search_{scope}", placeholder="Search by filename or job…",
    ).strip().casefold()
    options = {
        row["CV"]: row for row in all_items
        if search in f'{row["Filename"]} {row["Job"]}'.casefold()
    }
    if not options:
        st.info("No matching CVs.")
        return
    key = f"hr_review_cv_{scope}"
    if st.session_state.get(key) not in options:
        st.session_state[key] = next(iter(options))
    labels = {
        doc_id: row["Filename"] + (f' · {row["Job"]}' if scope == "all" else "")
        for doc_id, row in options.items()
    }
    collisions = Counter(labels.values())
    numbered = Counter()
    for doc_id, label in labels.items():
        if collisions[label] > 1:
            numbered[label] += 1
            labels[doc_id] = f"{label} · File {numbered[label]}"
    selected = cv_box.selectbox(
        "CV to review", list(options), key=key, format_func=labels.__getitem__,
    )
    if job is None:
        job = (vacancies or {}).get(options[selected]["Job ID"])
        if job is None:
            st.info("This job is no longer available.")
            return
    snapshot = next((
        score for score in ats.candidate_scoring.list_for_vacancy(job.id)
        if score.document_id == selected
    ), None)
    outcome = as_assessment(snapshot) if snapshot else ats.llama_scoring.current(selected)
    reviews = ats.hr_scores.current_for_evidence_scores([snapshot]) if snapshot else {}
    item, = review_summary(
        [options[selected]], {selected: outcome}, {selected: snapshot},
        job.good_threshold, job.medium_threshold,
    )
    if reviewed := reviews.get(selected):
        points, pending = reviewed["score"], reviewed["review_weight"]
        item.update({
            "Evidence score": points, "Review needed (%)": pending,
            "Classification": evidence_classification(
                points, pending, job.good_threshold, job.medium_threshold,
            ),
        })
    with st.container(border=True, key="ats_hr_cv_overview"):
        with st.container(key="ats_hr_cv_header"):
            heading, download = st.columns([4, 1], vertical_alignment="center")
            heading.html(
                '<header class="ats-application-heading">'
                f'<h3>{escape(item["Filename"])}</h3>'
                f'<p>Job: {escape(job.title)}</p></header>'
            )
            with download:
                try:
                    filename, data, kind = ats.documents.download(selected)
                    mime = (
                        "application/pdf" if kind == "pdf"
                        else "application/vnd.openxmlformats-officedocument."
                        "wordprocessingml.document"
                    )
                    st.download_button(
                        "Download CV", data=data, file_name=filename, on_click="ignore",
                        mime=mime, key=f"hr_review_download_{selected}",
                    )
                except ATSError as exc:
                    st.warning(f"Original CV unavailable: {exc}")
        score = item["Evidence score"]
        if score is None:
            if job.id not in ats.criteria.current_approved_job_ids([job]):
                st.warning("Scoring is paused until this job’s criteria are approved.")
            elif item["Pipeline scoring"] == "FAILED":
                st.warning("Scoring failed for this CV. Check CV Pipeline for its status.")
            else:
                st.caption("Not scored yet. Evidence will appear once scoring is complete.")
        else:
            with st.container(key="ats_hr_cv_stats"):
                c1, c2, c3 = st.columns(3)
                c1.metric("CV score", f"{score}/100")
                c2.metric("Points to review", f'{item["Review needed (%)"]} of 100',
                          help="Points tied to requirements that still need a review.")
                c3.metric("Classification", item["Classification"])
            st.caption("HR-reviewed score" if selected in reviews else "Automated score")
    profiles = ats.profiles.list(document_id=selected)
    if profiles:
        profile = profiles[0]
        with st.expander("CV Summary"):
            payload = ats.profiles.effective(profile)
            warnings = cv_summary_warnings(payload, profile.warnings or ())
            st.html(cv_summary_html(payload, warnings))
        current_assessment = outcome
        if (
            current_assessment is None or current_assessment.status != "COMPLETED"
            or not current_assessment.breakdown
            or current_assessment.profile_id != profile.id
        ):
            if item["Evidence score"] is not None:
                st.info("Evidence review is not available for this score.")
        else:
            st.markdown("#### Review scoring evidence")
            findings = current_assessment.breakdown
            for finding in findings:
                status = str(finding["status"]).replace("_", " ").title()
                label = f"{finding['criterion']} · {finding['weight']}% · {status}"
                with st.expander(label):
                    citations = list(dict.fromkeys(
                        (
                            quote.get("source_reference"),
                            quote.get("page_number"),
                            quote.get("source_excerpt"),
                        ) for quote in finding.get("evidence") or []
                    ))
                    if not citations:
                        st.info(
                            "No CV quote was found for this requirement. "
                            "This is not evidence that the candidate lacks the skill."
                        )
                    else:
                        quote_table = st.dataframe(
                            pd.DataFrame([
                                {
                                    "CV source quotation": excerpt,
                                    "Page": page,
                                }
                                for reference, page, excerpt in citations
                            ]),
                            hide_index=True, width="stretch",
                            height=min(300, 38 * (len(citations) + 1) + 6),
                            selection_mode="single-row", on_select="rerun",
                            key=f"jd_quote_table_{selected}_{profile.id}_{finding['criterion_id']}",
                            column_config={
                                "CV source quotation": st.column_config.TextColumn(width="large"),
                                "Page": st.column_config.NumberColumn(width="small"),
                            },
                        )
                        chosen_rows = quote_table.selection.rows
                        if not chosen_rows:
                            st.info("Select a quote to review it.")
                        else:
                            reference, page, excerpt = citations[chosen_rows[0]]
                            quote = {
                                "source_reference": reference,
                                "page_number": page,
                                "source_excerpt": excerpt,
                            }
                            st.markdown("**Original CV quotation**")
                            st.write(excerpt)
                            st.caption(
                                f"Page {page}" if page else "Page not recorded"
                            )
                            try:
                                events = ats.jd_reviews.history(
                                    selected, finding["criterion_id"], quote
                                )
                            except ATSError as exc:
                                st.error(str(exc))
                            else:
                                if events:
                                    latest = events[-1]
                                    st.info(
                                        f"Latest HR assessment: "
                                        f"{(latest.corrected_value or {}).get('decision')} · "
                                        f"{latest.reviewer} · {latest.note}"
                                    )
                                with st.form(
                                    f"jd_review_{selected}_{finding['criterion_id']}_{chosen_rows[0]}"
                                ):
                                    decision = st.radio(
                                        "HR assessment", ["APPROVE", "REJECT", "CORRECT"],
                                        format_func=str.title, horizontal=True,
                                    )
                                    corrected = st.text_area(
                                        "Corrected quotation (only for Correct)",
                                        help="The corrected text must occur in the same CV block.",
                                    )
                                    reviewer = st.text_input("Reviewer *")
                                    reason = st.text_area("Reason *")
                                    saved = st.form_submit_button(
                                        "Save JD evidence review", type="primary"
                                    )
                                if saved:
                                    try:
                                        ats.jd_reviews.record(
                                            selected, finding["criterion_id"], quote,
                                            decision, reviewer, reason,
                                            corrected_excerpt=corrected,
                                            expected_last_event_id=(
                                                events[-1].id if events else None
                                            ),
                                        )
                                        st.success("JD-specific evidence review saved.")
                                        st.rerun()
                                    except ATSError as exc:
                                        st.error(str(exc))
                                with st.expander(f"JD evidence review history ({len(events)})"):
                                    for event in reversed(events):
                                        st.write(
                                            f"{event.created_at} · {event.reviewer} · "
                                            f"{(event.corrected_value or {}).get('decision')}"
                                        )
                                        st.caption(event.note)
    else:
        st.info("Candidate profile is not available yet.")

    score_history = []
    if outcome is not None and outcome.status == "COMPLETED":
        st.markdown("#### Update the reviewed score")
        st.caption("Uses saved evidence reviews. The original automated score stays on record.")
        try:
            score_history = ats.hr_scores.history(selected)
        except ATSError as exc:
            st.warning(str(exc))
        if score_history:
            most_recent = score_history[0]
            result = most_recent.corrected_value or {}
            before = most_recent.original_value or {}
            with st.container(key="ats_hr_reviewed_stats"):
                left, right, pending = st.columns(3)
                left.metric("Original evidence score", f"{before.get('score', 0)}/100")
                right.metric("HR-reviewed score", f"{result.get('score', 0)}/100")
                pending.metric("Still needs review", f"{result.get('review_weight', 0)}%")
            st.caption(
                f"Updated by {most_recent.reviewer} · {most_recent.created_at:%d %b %Y}"
            )
            if not ats.hr_scores.is_current(selected, most_recent):
                st.warning(
                    "This HR score is out of date. New evidence reviews or "
                    "AI rescoring happened afterward. Recalculate before use."
                )
            else:
                st.caption("Current for the latest saved HR evidence reviews.")
            if result.get("breakdown"):
                st.dataframe(
                    pd.DataFrame(result["breakdown"]),
                    hide_index=True, width="stretch",
                    column_config={
                        "criterion": st.column_config.TextColumn("JD requirement"),
                        "AI status": st.column_config.TextColumn(width="small"),
                        "HR status": st.column_config.TextColumn(width="small"),
                        "weight": st.column_config.NumberColumn("Weight (%)", width="small"),
                    },
                )
            with st.expander(f"Previous HR score calculations ({len(score_history)})"):
                for snapshot in score_history:
                    value = snapshot.corrected_value or {}
                    st.write(
                        f"{snapshot.created_at} · {snapshot.reviewer} · "
                        f"Score {value.get('score', '?')}/100 · "
                        f"Review {value.get('review_weight', '?')}%"
                    )
                    st.caption(snapshot.note)
        else:
            st.info("No HR-reviewed score has been recorded for this CV.")
        with st.form(f"hr_recalculate_{selected}"):
            reviewer = st.text_input("Reviewer name *", key=f"hr_score_reviewer_{selected}")
            reason = st.text_area(
                "Reason for recalculation *", key=f"hr_score_note_{selected}"
            )
            submitted = st.form_submit_button(
                "Recalculate using HR evidence reviews", type="primary"
            )
        if submitted:
            try:
                ats.hr_scores.calculate(selected, reviewer, reason)
                st.success("HR-reviewed score calculation saved.")
                st.rerun()
            except ATSError as exc:
                st.error(str(exc))
