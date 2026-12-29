"""Read-only live CV progress for the recruiting workspace."""

from collections import Counter, defaultdict
from html import escape

import streamlit as st

from job_hire_ai.dashboard_ui import open_job_page
from job_hire_ai.dashboard_view import AUTOMATIC_STAGES, STAGE_LABELS, processing_state

PAGE_SIZE = 15
STAGE_COLUMNS = (
    ("PENDING", "Queued"), ("RUNNING", "Running"), ("COMPLETED", "Done"),
    ("FAILED", "Failed"), ("WAITING", "Waiting"),
)
STATUS_COLORS = {
    "Queued": "gray", "Running": "blue", "Scored": "green",
    "Needs criteria": "amber", "Waiting": "gray", "Failed": "alert",
}


# CSS masks keep the icons sharp and avoid relying on installed emoji fonts.
def _status_icon(state, label=None):
    accessible = f' role="img" aria-label="{escape(label)}"' if label else ' aria-hidden="true"'
    return f'<span class="ats-pipeline-symbol ats-pipeline-{state}"{accessible}></span>'


def _stage_state(queued, running, done, failed, waiting, missing):
    if done and not (queued or running or failed or waiting or missing):
        return "complete", "Complete"
    if failed:
        return "failed", "Has failed CVs"
    if running or queued:
        return "processing", "Processing"
    if waiting:
        return "waiting", "Waiting"
    return "unrecorded", "Not recorded"


def _stage_cells(row):
    title, queued, running, done, failed, waiting, *remaining = row
    missing = remaining[0] if remaining else 0
    total = queued + running + done + failed + waiting + missing
    state, label = _stage_state(queued, running, done, failed, waiting, missing)
    percent = 100 * done / total if total else 0
    cells = [f'<th scope="row"><span class="ats-pipeline-stage">'
             f'{_status_icon(state, label)}<span>{escape(title)}</span></span></th>']
    for index, value in enumerate(row[1:], 1):
        if index == 3:
            completion = (
                f'<span class="ats-pipeline-completion ats-pipeline-{state}">'
                f'<span class="ats-pipeline-completion-track" aria-hidden="true">'
                f'<span style="width:{percent:.2f}%"></span></span>'
                f'<span>{done:,} / {total:,}</span></span>'
            )
            cells.append(f'<td>{completion}</td>')
        else:
            tone = ("zero" if not value else {1: "processing", 2: "processing", 4: "failed",
                                              5: "waiting", 6: "unrecorded"}[index])
            cells.append(f'<td><span class="ats-pipeline-number ats-pipeline-{tone}">'
                         f'{value:,}</span></td>')
    return [cells[0], cells[3], *cells[1:3], *cells[4:]]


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
    scored_cvs = {
        (score.vacancy_id, score.document_id)
        for score in ats.candidate_scoring.list_for_vacancies(by_job)
    }
    rows = []
    for job in populated_jobs:
        for item in by_job[job.id]:
            cv_id = item["CV"]
            status, stage = processing_state(item, (job.id, cv_id) in scored_cvs, job.id in ready)
            if status == "Waiting" and stage == "JD requirements need approval":
                stage, status = "Approve job criteria to score", "Needs criteria"
            rows.append((cv_id, item["Filename"], job.title, stage, status))
    return sorted(rows, reverse=True)


def _badge(status):
    state = {"Scored": "complete", "Running": "processing", "Queued": "waiting",
             "Waiting": "waiting", "Needs criteria": "waiting", "Failed": "failed"}[status]
    return (f'<span class="ats-job-status ats-pipeline-badge ats-{STATUS_COLORS[status]}">'
            f'{_status_icon(state)}{escape(status)}</span>')


def _table(label, headings, rows, *, numeric=False, badges=False):
    headers = "".join(f'<th scope="col">{escape(heading)}</th>' for heading in headings)
    body = []
    for row in rows:
        if numeric:
            cells = _stage_cells(row)
        else:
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
    scored = counts["Scored"]
    suffix = "".join(
        f" · {counts[label]} {caption}"
        for label, caption in (
            ("Failed", "failed"), ("Needs criteria", "waiting for job criteria"),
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
    with st.expander("Pipeline stages", expanded=True, key="hr_pipeline_stage_totals"):
        _show_stage_totals(items)


def _show_stage_totals(items):
    totals = list(stage_totals(items))
    show_unrecorded = any(row[-1] for row in totals)
    headings = ("Stage", "Completed", "Queued", "Running", "Failed", "Waiting")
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
        and state in {"All statuses", row[-1]}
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
