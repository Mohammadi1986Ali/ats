"""Job dashboard with live progress and an evidence breakdown for each CV."""

from html import escape

import pandas as pd
import streamlit as st

from job_hire_ai.dashboard_view import (
    EVIDENCE_LABELS,
    candidate_results,
    filter_results,
    result_counts,
    stage_details,
)

CLASSIFICATION_COLORS = {
    "Good": "green", "Medium": "blue", "Weak": "orange", "Needs review": "violet",
}
RESULT_FILTERS = (
    "All CVs", "Scored", "Good", "Medium", "Weak", "Needs review",
    "Queued", "Running", "Waiting", "Failed",
)
WORKSPACE_STYLE = """
<style>
.st-key-ats_toolbar, .st-key-ats_result_detail {
    background: color-mix(in srgb, #197b72 6%, var(--background-color, white));
}
.st-key-ats_toolbar button[data-testid="stBaseButton-primary"] {
    background: #136d64;
    border-color: #136d64;
    color: white;
}
.st-key-ats_toolbar button[data-testid="stBaseButton-primary"]:hover {
    background: #0e554e;
    border-color: #0e554e;
}
.ats-evidence-quote {
    border-inline-start: 3px solid #197b72;
    padding: .3rem .8rem;
    margin: .5rem 0;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
}
</style>
"""


def open_job_page(page, job_id=None):
    st.session_state.navigation = page
    if job_id is not None:
        st.session_state.workspace_job_id = job_id
        if page == "Job Management":
            st.session_state.job_status_filter = "All"


def dashboard(ats):
    st.html(WORKSPACE_STYLE)
    st.title("Dashboard")
    st.caption("Application progress and verified evidence for each job.")
    vacancies = {job.id: job for job in ats.vacancies.list()}
    if not vacancies:
        st.info("Create a job and add its description to start reviewing CVs.")
        st.button("Create a job", type="primary", on_click=open_job_page, args=("Job Management",))
        return

    job_ids = list(vacancies)
    previous = st.session_state.get("workspace_job_id")
    with st.container(border=True, key="ats_toolbar"):
        job_column, actions = st.columns([3, 2], vertical_alignment="bottom")
        job_id = job_column.selectbox(
            "Job position", job_ids, index=job_ids.index(previous) if previous in vacancies else 0,
            format_func=lambda key: (
                f"{vacancies[key].title} · {vacancies[key].department or f'Job {key}'}"
                + (" · Archived" if vacancies[key].status == "Archived" else "")
            ),
            key="dashboard_job_selector",
        )
        job = vacancies[job_id]
        st.session_state.workspace_job_id = job_id
        manage, upload = actions.columns(2)
        manage.button(
            "Manage job", key=f"configure_{job_id}", width="stretch",
            on_click=open_job_page, args=("Job Management", job_id),
        )
        upload.button(
            "Upload CVs" if job.status == "Active" else "View CVs", type="primary",
            key=f"upload_{job_id}", width="stretch",
            on_click=open_job_page, args=("Candidate Management", job_id),
        )
    _live_results(ats, job)


@st.fragment(run_every="4s")
def _live_results(ats, job):
    _, items = ats.pipeline.overview(job.id)
    scores = ats.candidate_scoring.list_for_vacancy(job.id)
    criteria_ready = ats.job_matching.ready(job.id)
    results, score_by_document = candidate_results(job, items, scores, criteria_ready)
    counts = result_counts(results)
    with st.container(border=True):
        for column, (label, count) in zip(st.columns(4), counts.items(), strict=True):
            column.metric(label, count)
        if counts["CVs uploaded"]:
            st.progress(
                counts["Scored"] / counts["CVs uploaded"],
                text=f'{counts["Scored"]} of {counts["CVs uploaded"]} CVs scored',
            )
    if not criteria_ready:
        st.warning(
            "Approve the current JD requirements and weights in Manage job to enable scoring."
        )
    if not results:
        st.info("Uploaded CVs will appear here as soon as they enter the queue.")
        return

    st.subheader("Candidate results")
    search, filter_column = st.columns([2, 1])
    query = search.text_input(
        "Search CVs", placeholder="Filename, CV ID or application ID", key=f"result_query_{job.id}",
    )
    selection = filter_column.selectbox("Show", RESULT_FILTERS, key=f"result_filter_{job.id}")
    filtered = filter_results(results, query, selection)
    if not filtered:
        st.info("No CVs match these filters.")
        return

    table, detail = st.columns([6, 5], gap="large")
    with table:
        st.dataframe(
            pd.DataFrame(filtered), hide_index=True, width="stretch", height=370,
            column_order=["Filename", "Status", "Score", "Classification"],
            column_config={
                "Filename": st.column_config.TextColumn("CV", width="medium"),
                "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100),
            },
        )
        if len(filtered) != len(results):
            st.caption(f"Showing {len(filtered)} of {len(results)} CVs")
    with detail, st.container(border=True, key="ats_result_detail"):
        options = {row["CV ID"]: row for row in filtered}
        default = next((i for i, row in enumerate(filtered) if row["Score"] is not None), 0)
        document_id = st.selectbox(
            "Inspect a CV", list(options), index=default,
            format_func=lambda key: f'{options[key]["Filename"]} · CV {key}',
            key=f"result_cv_{job.id}",
        )
        item = next(row for row in items if row["CV"] == document_id)
        _result_detail(ats, job, options[document_id], item, score_by_document.get(document_id))


def _result_detail(ats, job, row, item, score):
    stages = stage_details(item)
    if row["Status"] in {"Failed", "Waiting", "Running", "Queued"}:
        st.caption(f'{row["Status"]} · {row["Stage"]}')
        for stage in stages:
            if stage["Details"] and stage["Status"] in {"Failed", "Queued", "Waiting"}:
                if stage["Status"] == "Failed":
                    st.error(stage["Details"])
                else:
                    st.info(stage["Details"])
    if score is not None:
        score_column, label_column = st.columns(2, vertical_alignment="center")
        score_column.metric("Evidence score", f"{score.documented_weight}/100")
        classification = row["Classification"]
        label_column.markdown(f":{CLASSIFICATION_COLORS[classification]}[**{classification}**]")
        if classification == "Needs review":
            st.caption(f"{score.review_weight} unresolved points could change the classification.")
        st.caption(
            f"Good {job.good_threshold}–100 · Medium {job.medium_threshold}–"
            f"{job.good_threshold - 1} · Weak 0–{job.medium_threshold - 1}"
        )
        config = ats.criteria.get(score.configuration_id)
        names = {criterion.id: criterion.description for criterion in config.criteria}
        st.markdown("**Why this score**")
        st.caption(f"JD version {config.version} · Each verified requirement earns its weight.")
        for finding in score.criterion_breakdown:
            _requirement(finding, names.get(finding["criterion_id"]))
    with st.expander("Processing details"):
        st.dataframe(pd.DataFrame(stages), hide_index=True, width="stretch")


def _requirement(finding, description):
    points = finding["documented_points"]
    weight = finding["weight"]
    status = EVIDENCE_LABELS.get(finding["evidence_status"], "Unresolved")
    with st.expander(f'{finding["name"]} · {points}/{weight} pts · {status}'):
        if description:
            st.write(description)
        for quote in finding["evidence"]:
            st.html(
                '<blockquote class="ats-evidence-quote">'
                f'{escape(quote["source_excerpt"])}</blockquote>'
            )
            if quote.get("page_number"):
                st.caption(f'CV page {quote["page_number"]}')
            elif quote.get("source_reference"):
                st.caption(quote["source_reference"])
        if not finding["evidence"]:
            st.caption("No verified source passage contributed points.")
