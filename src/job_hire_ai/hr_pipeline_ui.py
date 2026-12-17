"""Read-only live CV progress for the recruiting workspace."""

from collections import Counter, defaultdict
from html import escape

import streamlit as st

from job_hire_ai.dashboard_ui import open_job_page
from job_hire_ai.dashboard_view import AUTOMATIC_STAGES, STAGE_LABELS, candidate_results

PAGE_SIZE = 15
STAGE_COLUMNS = (
    ("PENDING", "Queued"), ("RUNNING", "Running"), ("COMPLETED", "Done"),
    ("FAILED", "Failed"), ("WAITING", "Waiting"),
)
STATUS_COLORS = {
    "Queued": "gray", "Running": "blue", "Scored": "green", "Needs review": "amber",
    "Needs criteria": "amber", "Waiting": "gray", "Failed": "alert",
}


def stage_totals(items):
    for stage in AUTOMATIC_STAGES:
        counts = Counter(item.get(stage) for item in items)
        # An absent stage is not the same as a recorded wait.
        unrecorded = len(items) - sum(counts[raw] for raw, _ in STAGE_COLUMNS)
        yield (STAGE_LABELS[stage], *(counts[raw] for raw, _ in STAGE_COLUMNS), unrecorded)


def cv_progress_rows(ats, jobs, items):
    by_job = defaultdict(list)
    for item in items:
        by_job[item["Job ID"]].append(item)
    populated_jobs = [job for job in jobs if by_job[job.id]]
    ready = ats.criteria.current_approved_job_ids(populated_jobs)
    scores = ats.candidate_scoring.list_for_vacancies(by_job)
    reviewed = ats.hr_scores.current_for_evidence_scores(scores)
    by_score_job = defaultdict(list)
    for score in scores:
        by_score_job[score.vacancy_id].append(score)
    rows = []
    for job in populated_jobs:
        results, _ = candidate_results(
            job, by_job[job.id], by_score_job[job.id], job.id in ready, reviewed=reviewed,
        )
        for result in results:
            stage, status = result["Stage"], result["Status"]
            if status == "Waiting" and stage == "JD requirements need approval":
                stage, status = "Approve job criteria to score", "Needs criteria"
            elif status == "Scored" and result["Classification"] == "Needs review":
                stage, status = "Score ready; check evidence", "Needs review"
            rows.append((result["CV ID"], result["Filename"], job.title, stage, status))
    return sorted(rows, reverse=True)


def _badge(status):
    return f'<span class="ats-job-status ats-{STATUS_COLORS[status]}">{escape(status)}</span>'


def _table(label, headings, rows, *, numeric=False, badges=False):
    headers = "".join(f'<th scope="col">{escape(heading)}</th>' for heading in headings)
    body = []
    for row in rows:
        cells = [f'<th scope="row">{escape(str(row[0]))}</th>']
        for index, value in enumerate(row[1:], 1):
            content = _badge(value) if badges and index == len(row) - 1 else escape(str(value))
            cells.append(f"<td>{content}</td>")
        body.append(f"<tr>{''.join(cells)}</tr>")
    kind = " ats-hr-pipeline-counts" if numeric else ""
    st.html(
        '<div class="ats-hr-pipeline-wrap" role="region" tabindex="0" '
        f'aria-label="{escape(label)}">'
        f'<table aria-label="{escape(label)}" class="ats-hr-pipeline-table{kind}">'
        f"<thead><tr>{headers}</tr></thead><tbody>{''.join(body)}</tbody></table></div>"
    )


def _set_page(page):
    st.session_state.hr_pipeline_page = page


def _review_criteria(job_id):
    open_job_page("Dashboard", job_id)
    st.session_state[f"ats_job_tabs_{job_id}"] = "JD Requirements"


def cv_pipeline(ats):
    st.title("CV Pipeline")
    jobs = {job.id: job for job in ats.vacancies.list()}
    with st.container(width=320):
        selected = st.selectbox(
            "Job", [None, *jobs],
            format_func=lambda value: jobs[value].title if value else "All jobs",
            key="hr_pipeline_job", on_change=_set_page, args=(1,),
        )
    _live_progress(ats, selected)


@st.fragment(run_every="4s")
def _live_progress(ats, selected):
    jobs = [
        job for job in ats.vacancies.list() if selected is None or job.id == selected
    ]
    _, items = ats.pipeline.overview(selected)
    if not items:
        st.info("CV processing will appear here after you upload CVs.")
        return

    rows = cv_progress_rows(ats, jobs, items)
    counts = Counter(row[-1] for row in rows)
    scored = counts["Scored"] + counts["Needs review"]
    suffix = "".join(
        f" · {counts[label]} {caption}"
        for label, caption in (
            ("Failed", "failed"), ("Needs criteria", "waiting for job criteria"),
            ("Needs review", "scored CVs need evidence review"),
        )
        if counts[label]
    )
    st.markdown(f"**{scored} of {len(items)} CVs scored**{suffix}")
    if selected and counts["Needs criteria"] and st.button(
        "Review criteria", key="hr_pipeline_review_criteria",
    ):
        _review_criteria(selected)
        st.rerun()

    _show_cv_progress(rows)
    with st.expander("Pipeline stages", expanded=False, key="hr_pipeline_stage_totals"):
        _show_stage_totals(items)


def _show_stage_totals(items):
    totals = list(stage_totals(items))
    show_unrecorded = any(row[-1] for row in totals)
    headings = ("Stage", *(label for _, label in STAGE_COLUMNS))
    if show_unrecorded:
        headings += ("Not recorded",)
    _table(
        "Pipeline stages", headings, totals if show_unrecorded else [r[:-1] for r in totals],
        numeric=True,
    )
    st.caption("Queued: ready to start. Waiting: an earlier step or approval is still needed.")


def _show_cv_progress(rows):
    filters, search = st.columns([1, 2])
    state = filters.selectbox(
        "Status", ["All statuses", *STATUS_COLORS], key="hr_pipeline_status",
        on_change=_set_page, args=(1,),
    )
    query = search.text_input(
        "Search by CV name", key="hr_pipeline_query", on_change=_set_page, args=(1,),
    ).strip().casefold()
    visible = [
        row[1:] for row in rows if query in row[1].casefold()
        and (state in {"All statuses", row[-1]} or state == "Scored" and row[-1] == "Needs review")
    ]
    if not visible:
        st.info("No CVs match these filters.")
        return

    pages = (len(visible) + PAGE_SIZE - 1) // PAGE_SIZE
    page = min(st.session_state.get("hr_pipeline_page", 1), pages)
    first = (page - 1) * PAGE_SIZE
    last = min(first + PAGE_SIZE, len(visible))
    _table("CV progress", ("CV", "Job", "Current step", "Status"), visible[first:last], badges=True)
    with st.container(horizontal=True, vertical_alignment="center"):
        if pages > 1:
            st.button("Previous", key="hr_pipeline_previous", disabled=page == 1,
                      on_click=_set_page, args=(page - 1,))
        st.caption(f"Showing {first + 1}–{last} of {len(visible)} CVs")
        if pages > 1:
            st.button("Next", key="hr_pipeline_next", disabled=page == pages,
                      on_click=_set_page, args=(page + 1,))
