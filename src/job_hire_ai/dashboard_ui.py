"""All-jobs overview and live job details for the local ATS."""

import re
from collections import Counter, defaultdict
from html import escape

import pandas as pd
import streamlit as st

from job_hire_ai.ai_ui import render_ai_requirements
from job_hire_ai.cv_summary import cv_summary_html, cv_summary_warnings
from job_hire_ai.cv_upload_ui import open_cv_upload
from job_hire_ai.dashboard_charts import (
    cv_status_chart,
    donut_ring,
    inline_chart,
    scoring_days,
    scoring_period_details,
    scoring_trend,
)
from job_hire_ai.dashboard_view import (
    EVIDENCE_LABELS,
    candidate_results,
    cv_processing_label,
    filter_results,
)
from job_hire_ai.errors import ATSError
from job_hire_ai.job_search_ui import job_title_search
from job_hire_ai.services.criteria_service import description_hash
from job_hire_ai.troubleshooting_ui import open_pipeline_monitor

CHART_BLUE = "#378add"
CHART_AMBER = "#ef9f27"
CHART_LIGHT_AMBER = "#f7d99d"
CHART_MINT = "#65ad9b"
CHART_GRAY = "#858a8d"

CLASSIFICATIONS = {
    "Good": ("green", CHART_MINT),
    "Medium": ("amber", CHART_LIGHT_AMBER),
    "Weak": ("gray", CHART_GRAY),
}
STATUSES = {
    "Active": ("green", "Active"),
    "Archived": ("gray", "Archived"),
    "Scored": ("green", cv_processing_label("Scored")),
    "Running": ("blue", cv_processing_label("Running")),
    "Queued": ("blue", cv_processing_label("Queued")),
    "Waiting": ("amber", "Waiting"),
    "Failed": ("alert", "Failed"),
}
RESULT_FILTERS = (
    "All CVs", "Scored", *CLASSIFICATIONS, "Processing", "Waiting", "Failed",
)
PAGE_SIZE = 5
JOBS_PER_PAGE = 10


def open_job_page(page, job_id=None, *, create=False, edit=False):
    st.session_state.navigation = page
    if page == "Dashboard":
        st.session_state.dashboard_job_id = job_id
        if job_id is not None:
            st.session_state.dashboard_scroll_to_top = True
    if page == "Jobs":
        if job_id is not None:
            st.session_state.dashboard_scroll_to_top = True
        if create:
            st.session_state.pop("new_form_state", None)
        if edit and job_id is not None:
            st.session_state.pop(f"edit_{job_id}_form_state", None)
        st.session_state.show_create_vacancy = create
        st.session_state.jobs_detail_id = job_id
        st.session_state.jobs_editing = edit
    if page == "Applicants" and job_id is not None:
        st.session_state.applicant_job_target = job_id
        st.session_state.candidate_workspace_tab = "Applications"
    if job_id is not None:
        st.session_state.workspace_job_id = job_id


def dashboard(ats):
    with st.container(key="ats_dashboard"):
        _dashboard_page(ats)


def _dashboard_page(ats):
    jobs = ats.vacancies.list()
    selected_id = st.session_state.get("dashboard_job_id")
    job = next((job for job in jobs if job.id == selected_id), None)
    if job is None:
        st.session_state.pop("dashboard_job_id", None)
        _overview(ats, jobs)
        return

    render_job_details(ats, job, source="Dashboard")


def open_job_editor(job_id, source):
    open_job_page("Jobs", job_id, edit=True)
    st.session_state.job_edit_return_page = source
    st.session_state.dashboard_scroll_to_top = True


def render_job_details(ats, job, *, source):
    with st.container(key="ats_job_detail_header"):
        st.button(
            "Dashboard" if source == "Dashboard" else "All jobs",
            icon=":material/arrow_back:", key="dashboard_back" if source == "Dashboard"
            else "jobs_back", type="tertiary",
            on_click=open_job_page, args=(source,),
        )
        with st.container(key="ats_job_detail_title", gap="xxsmall"):
            st.title(_literal_markdown(job.title), anchor=False)
            st.html(
                '<div class="ats-job-detail-meta">'
                + job_status_badge(job.status)
                + '<span class="ats-job-meta">'
                f'Job {job.id} · Created {job.created_at:%b %d, %Y}</span></div>'
            )
    if st.session_state.pop(f"job_updated_{job.id}", False):
        st.success("Job updated.")
    with st.container(key="ats_job_workspace"):
        _job_details(ats, job, source=source)
    if st.session_state.pop(f"open_job_upload_{job.id}", False):
        open_cv_upload(ats, job)
    _scroll_job_to_top()


def _scroll_job_to_top():
    if st.session_state.pop("dashboard_scroll_to_top", False):
        # The overview and job detail share a Streamlit page. Reset its scroll
        # on navigation, not on candidate selection or live pipeline refreshes.
        st.html(
            """<script>requestAnimationFrame(() => requestAnimationFrame(() => {
                document.querySelector('[data-testid="stMain"]')?.scrollTo(0, 0);
                window.scrollTo(0, 0);
            }));</script>""",
            unsafe_allow_javascript=True,
        )


def _overview(ats, jobs):
    with st.container(key="ats_dashboard_header"):
        st.title("Dashboard")

    _, items = ats.pipeline.overview()
    by_job = defaultdict(list)
    for item in items:
        by_job[item["Job ID"]].append(item)

    scores = ats.candidate_scoring.list_for_vacancies(job.id for job in jobs if by_job[job.id])
    reviewed = ats.hr_scores.current_for_evidence_scores(scores)
    scores_by_job = defaultdict(list)
    for score in scores:
        scores_by_job[score.vacancy_id].append(score)

    criteria_ready = ats.criteria.current_approved_job_ids(jobs)
    summaries = {}
    dates = []
    for job in jobs:
        results, snapshots = candidate_results(
            job, by_job[job.id], scores_by_job[job.id],
            criteria_ready=job.id in criteria_ready, reviewed=reviewed,
        )
        summaries[job.id] = _summary(results)
        dates.extend(snapshots[row["CV ID"]].created_at for row in results
                     if row["Status"] == "Scored")

    total = sum(s["total"] for s in summaries.values())
    scored = sum(s["scored"] for s in summaries.values())
    failed = sum(s["failed"] for s in summaries.values())
    classifications = sum((s["classes"] for s in summaries.values()), Counter())

    with st.container(
        key="ats_dashboard_summary", horizontal=True, vertical_alignment="center", gap="small",
    ):
        with st.container(border=True, key="ats_dashboard_metrics"):
            jobs_card, cv_chart = st.columns([1, 3], gap="medium", vertical_alignment="center")
            jobs_card.metric("Total Jobs", len(jobs), icon=":material/work_outline:")
            cv_chart.html(
                cv_status_chart(scored, total - scored - failed, failed),
                unsafe_allow_javascript=True,
            )
        with st.container(
            key="ats_dashboard_actions", horizontal=True, horizontal_alignment="center",
            vertical_alignment="center", gap="small",
        ):
            st.button("Refresh", icon=":material/refresh:", key="dashboard_refresh")
            st.button(
                "New Job", icon=":material/add:", type="primary",
                on_click=open_job_page, args=("Jobs",), kwargs={"create": True},
            )

    with st.container(
        key="ats_dashboard_filters", horizontal=True, vertical_alignment="center", gap="small",
    ):
        st.html('<h3 class="ats-jobs-toolbar-title">Jobs</h3>', width="content")
        status = st.segmented_control(
            "Job status", ["All jobs", "Active", "Archived"], default="All jobs",
            label_visibility="collapsed", key="dashboard_job_status",
            on_change=_set_state, args=("dashboard_job_page", 1),
        )
        with st.container(key="ats_dashboard_search"):
            query = job_title_search(
                "dashboard_job_search", on_change=lambda: _set_state("dashboard_job_page", 1),
            )
    matching = [
        job for job in jobs
        if status in {None, "All jobs", job.status} and query in job.title.casefold()
    ]
    if not jobs:
        st.info("Create a job and add its description to start reviewing CVs.")
    elif matching:
        _jobs_table(matching, summaries, criteria_ready)
    else:
        st.info("No jobs match your filters.")

    if total:
        analytics = st.expander(
            "Scoring analytics", expanded=True, icon=":material/monitoring:",
            key="dashboard_analytics", on_change="rerun",
        )
        if analytics.open:
            with analytics:
                _analytics(scored, total, classifications, dates)


def _summary(results):
    scored = [row for row in results if row["Status"] == "Scored"]
    return {
        "total": len(results),
        "scored": len(scored),
        "failed": sum(row["Status"] == "Failed" for row in results),
        "classes": Counter(row["Classification"] for row in scored),
    }


def _pill(label, color):
    return f'<span class="ats-pill ats-{color}">{escape(str(label))}</span>'


def _literal_markdown(text):
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|<>$~:])", r"\\\1", text)


def job_status_badge(status):
    color, label = STATUSES[status]
    return f'<span class="ats-job-status ats-{color}">{escape(label)}</span>'


def job_listing_badge(status, scoring_ready):
    if status == "Active" and not scoring_ready:
        badge = '<span class="ats-job-status ats-amber">Needs criteria</span>'
    else:
        badge = job_status_badge(status)
    return f'<span class="ats-job-listing-status">{badge}</span>'


def _status(status):
    return _pill(STATUSES[status][1], STATUSES[status][0])


def _bar(percentage, label):
    return (
        f'<div class="ats-bar" role="progressbar" aria-label="{label}" aria-valuemin="0" '
        f'aria-valuemax="100" aria-valuenow="{percentage}">'
        f'<span style="width:{percentage}%"></span></div>'
    )


def _classification_chart(counts):
    total = sum(counts.values())
    palette = [(label, CLASSIFICATIONS[label][1]) for label in ("Weak", "Medium", "Good")]
    legend = []
    for label, color in palette:
        count = counts[label]
        share = count / total if total else 0
        legend.append(
            f'<li><span><i class="ats-dot" style="--ats-dot:{color}"></i>{label}</span>'
            f'<strong>{count} <small>({share:.0%})</small></strong></li>'
        )
    st.html(
        '<div class="ats-chart">'
        + inline_chart(
            donut_ring(counts, palette), "ats-classification-ring", ring_tooltip=True,
        )
        + f'<ul aria-label="Classification of {total} scored CVs">{"".join(legend)}</ul></div>',
        unsafe_allow_javascript=True,
    )


def _analytics(scored, total, classifications, dates):
    results, activity = st.columns([1, 1.4])
    with results, st.container(border=True, key="ats_detail_classes"):
        st.html(
            '<h4 class="ats-section-heading">CV classifications</h4>'
            f'<p class="ats-chart-total">{scored} scored</p>'
        )
        _classification_chart(classifications)
    with activity, st.container(border=True, key="ats_overall_trend"):
        st.html('<h4 class="ats-section-heading">CVs scored in the last 7 days</h4>')
        days = scoring_days(dates)
        st.html(
            inline_chart(scoring_trend(days), "ats-scoring-trend") + scoring_period_details(days),
            unsafe_allow_javascript=True,
        )
        st.html(
            '<div class="ats-analytics-progress">'
            f'<span>Scoring progress</span><strong>{scored} of {total}</strong></div>'
            + _bar(round(100 * scored / total) if total else 0, "CV scoring progress")
        )

def _candidate_sort_key(row):
    score = row["Score"]
    return (score is None, -(score or 0), row["CV ID"])


def _jobs_table(jobs, summaries, criteria_ready):
    page_key = "dashboard_job_page"
    page_count = (len(jobs) + JOBS_PER_PAGE - 1) // JOBS_PER_PAGE
    page = min(st.session_state.get(page_key, 1), page_count)
    start = (page - 1) * JOBS_PER_PAGE
    visible = jobs[start:start + JOBS_PER_PAGE]
    with st.container(key="ats_jobs_panel", border=True):
        st.html(
            '<div class="ats-job-grid ats-table-heading">'
            '<span>Job title</span><span>Status</span><span>CVs</span>'
            '<span>Scoring</span><span>Actions</span></div>'
        )
        for job in visible:
            with st.container(key=f"ats_job_row_{job.id}"):
                summary = summaries[job.id]
                scored, total = summary["scored"], summary["total"]
                percent = round(100 * scored / total) if total else 0
                department = f" · {job.department}" if job.department else ""
                badge = job_listing_badge(job.status, job.id in criteria_ready)
                st.html(
                    '<div class="ats-job-grid ats-job-data">'
                    f'<div><div class="job-directory-title">{escape(job.title)}</div>'
                    f'<div class="job-directory-meta">Job {job.id}{escape(department)}</div></div>'
                    f'<span data-label="Status">{badge}</span>'
                    f'<strong data-label="CVs">{total:,}</strong>'
                    f'<div data-label="Scoring"><span>{scored:,} of {total:,}</span>'
                    f'{_bar(percent, "CV scoring progress")}</div></div>'
                )
                with st.container(
                    key=f"ats_job_actions_{job.id}", horizontal=True, gap="xxsmall",
                    vertical_alignment="center", wrap=False,
                ):
                    st.button(
                        "Edit", help=f"Edit {job.title}", key=f"configure_{job.id}",
                        on_click=open_job_editor, args=(job.id, "Dashboard"), type="tertiary",
                    )
                    st.button(
                        "View", help=f"View {job.title}", key=f"open_job_{job.id}",
                        on_click=open_job_page, args=("Dashboard", job.id), type="tertiary",
                    )
    with st.container(key="ats_jobs_footer"):
        count, controls = st.columns([4, 2], vertical_alignment="center")
        count.caption(f"Showing {start + 1}–{start + len(visible)} of {len(jobs)} jobs")
        if page_count > 1:
            previous, number, following = controls.columns(3, vertical_alignment="center")
            previous.button(
                "", icon=":material/chevron_left:", help="Previous jobs page", disabled=page == 1,
                key="dashboard_jobs_previous", on_click=_set_state, args=(page_key, page - 1),
            )
            number.caption(f"{page} / {page_count}")
            following.button(
                "", icon=":material/chevron_right:", help="Next jobs page",
                disabled=page == page_count, key="dashboard_jobs_next",
                on_click=_set_state, args=(page_key, page + 1),
                )


@st.fragment(run_every="4s")
def _job_details(ats, job, *, source):
    _, items = ats.pipeline.overview(job.id)
    scores = ats.candidate_scoring.list_for_vacancy(job.id)
    configs = ats.criteria.history(job.id)
    current_hash = description_hash(job.description)
    approved = next((c for c in configs if c.status == "APPROVED"
                     and c.job_description_hash == current_hash), None)
    results, snapshots = candidate_results(
        job, items, scores, approved is not None,
        reviewed=ats.hr_scores.current_for_evidence_scores(scores),
    )
    summary = _summary(results)
    candidates_label = f"Candidates ({len(results)})"
    tabs_key = f"ats_job_tabs_{job.id}"
    with st.container(
        key="ats_job_detail_summary", horizontal=True, vertical_alignment="center", gap="small",
    ):
        with st.container(border=True, key="ats_detail_progress"):
            _pipeline_chart(items, results)
        with st.container(
            key="ats_job_detail_actions", horizontal=True, gap="small",
            horizontal_alignment="right", vertical_alignment="center", width="content",
        ):
            if st.button("Edit Job", icon=":material/edit:", key=f"configure_{job.id}"):
                open_job_editor(job.id, source)
                st.rerun()
            if job.status == "Active":
                if st.button(
                    "Upload CVs", icon=":material/upload_file:", type="primary",
                    key=f"upload_{job.id}",
                ):
                    # Open the dialog outside the periodically refreshed fragment.
                    st.session_state[f"open_job_upload_{job.id}"] = True
                    st.rerun()
            elif st.button(
                "View CVs", icon=":material/folder_open:", type="primary",
                key=f"upload_{job.id}",
            ):
                open_job_page("Applicants", job.id)
                st.rerun()
    if approved is None and st.session_state.get(tabs_key) != "JD Requirements":
        with st.container(key="ats_scoring_alert"):
            message, action = st.columns([4, 1], vertical_alignment="center")
            message.html(
                '<div class="ats-scoring-alert-message" role="alert">'
                '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
                '<path d="M12 3 2 21h20L12 3ZM12 9v5m0 3h.01"/></svg>'
                '<div><strong>Scoring is paused.</strong>'
                '<div>Approve the scoring criteria to start scoring CVs.</div></div></div>'
            )
            if action.button("Review criteria", key=f"review_job_criteria_{job.id}"):
                st.session_state[tabs_key] = "JD Requirements"
                st.rerun()
    candidates, jd, analytics, settings = st.tabs(
        [candidates_label, "JD Requirements", "Analytics", "Job Settings"],
        key=f"ats_job_tabs_{job.id}", on_change="rerun",
    )
    if candidates.open:
        with candidates:
            _candidates(ats, job, results, items, snapshots)
    if jd.open:
        with jd, st.container(border=True, key="ats_detail_requirements"):
            render_ai_requirements(ats, job)
            with st.expander("Job description"):
                description = escape(job.description)
                st.html(f'<p class="ats-job-description">{description}</p>')
    if analytics.open:
        with analytics:
            _analytics(
                summary["scored"], summary["total"], summary["classes"],
                [snapshots[row["CV ID"]].created_at for row in results
                 if row["Status"] == "Scored"],
            )
    if settings.open:
        with settings:
            from job_hire_ai.ui import _job_settings

            _job_settings(ats, job, source=source)


def _pipeline_chart(items, results):
    # A pie needs disjoint slices. Count each CV at its furthest completed stage.
    scored = {row["CV ID"] for row in results if row["Status"] == "Scored"}
    total = len(items)
    counts = Counter()
    for item in items:
        if item["CV"] in scored:
            counts["Scored"] += 1
        elif item.get("MATCHING") == "COMPLETED":
            counts["Matched, not scored"] += 1
        elif item.get("PROFILE_EXTRACTION") == "COMPLETED":
            counts["Extracted, not matched"] += 1
        else:
            counts["Not extracted"] += 1

    palette = (
        ("Not extracted", CHART_GRAY),
        ("Extracted, not matched", CHART_LIGHT_AMBER),
        ("Matched, not scored", CHART_AMBER),
        ("Scored", CHART_BLUE),
    )
    legend = []
    for label, color in palette:
        count = counts[label]
        share = count / total if total else 0
        legend.append(
            f'<li><span><i class="ats-dot" style="--ats-dot:{color}"></i>{label}</span>'
            f'<strong>{count} <small>({share:.0%})</small></strong></li>'
        )
    summary = f'{counts["Scored"]} of {total} CVs scored'
    content = ""
    if total:
        ring = donut_ring(counts, palette, aria_label=f"CV processing: {summary}")
        content = (
            inline_chart(ring, "ats-processing-ring", ring_tooltip=True)
            + f'<ul aria-label="CV processing breakdown">{"".join(legend)}</ul>'
        )
    else:
        summary = "No CVs uploaded yet"
    st.html(
        '<section class="ats-pipeline-chart" aria-label="CV processing by stage">'
        '<div class="ats-pipeline-overview"><h3>CV processing</h3>'
        f'<p>{summary}</p></div>{content}</section>',
        unsafe_allow_javascript=True,
    )


def _candidates(ats, job, results, items, snapshots):
    if not results:
        st.info("Uploaded CVs will appear here as soon as they enter the queue.")
        return
    with st.container(key="ats_cv_workspace"):
        _candidate_workspace(ats, job, results, items, snapshots)


def _candidate_workspace(ats, job, results, items, snapshots, *, scope=None):
    scope = scope if scope is not None else job.id
    with st.container(border=True, key="ats_candidate_table"):
        heading, search, filters = st.columns(
            [1.15, 1.6, 1], gap="small", vertical_alignment="center",
        )
        heading.html('<h4 class="ats-section-heading">Candidate CVs</h4>')
        query = search.text_input(
            "Search candidates",
            placeholder="Search CVs or jobs…" if job is None else "Search CVs…",
            label_visibility="collapsed", key=f"result_query_{scope}",
            on_change=_set_state, args=(f"result_page_{scope}", 1),
        )
        selection = filters.selectbox(
            "Candidate filter", RESULT_FILTERS, label_visibility="collapsed",
            key=f"result_filter_{scope}",
            format_func=lambda value: STATUSES[value][1] if value in STATUSES else value,
            on_change=_set_state, args=(f"result_page_{scope}", 1),
        )
        filtered = filter_results(results, query, selection)
        if not filtered:
            st.info("No CVs match these filters.")
            return
        filtered.sort(key=_candidate_sort_key)
        page_count = (len(filtered) + PAGE_SIZE - 1) // PAGE_SIZE
        page_key = f"result_page_{scope}"
        page = min(st.session_state.get(page_key, 1), page_count)
        start = (page - 1) * PAGE_SIZE
        visible = filtered[start:start + PAGE_SIZE]
        by_id = {row["CV ID"]: row for row in visible}
        selection_key = f"result_document_{scope}"
        radio_key = f"ats_cv_radio_{scope}"
        selected_id = st.session_state.get(selection_key)
        if selected_id not in by_id:
            selected_id = visible[0]["CV ID"]
        if st.session_state.get(radio_key) != selected_id:
            st.session_state[radio_key] = selected_id

        filenames = Counter(row["Filename"] for row in results)

        def option_label(document_id):
            filename = by_id[document_id]["Filename"]
            if filenames[filename] > 1:
                return f"{_literal_markdown(filename)} · CV {document_id}"
            return _literal_markdown(filename)

        active_id = st.radio(
            "Select a CV",
            list(by_id),
            format_func=option_label,
            captions=[_candidate_caption(row) for row in visible],
            horizontal=True,
            width="stretch",
            key=radio_key,
            label_visibility="collapsed",
            on_change=_remember_candidate,
            args=(selection_key, radio_key),
        )
        active = by_id[active_id]
        count, controls = st.columns([2, 1], vertical_alignment="center")
        count.caption(f"Showing {start + 1}–{start + len(visible)} of {len(filtered)} candidates")
        if page_count > 1:
            previous, number, following = controls.columns([1, 1, 1])
            previous.button(
                "", icon=":material/chevron_left:", help="Previous page", disabled=page == 1,
                key=f"previous_{scope}", on_click=_set_state, args=(page_key, page - 1),
            )
            number.caption(f"{page} / {page_count}")
            following.button(
                "", icon=":material/chevron_right:", help="Next page", disabled=page == page_count,
                key=f"next_{scope}", on_click=_set_state, args=(page_key, page + 1),
            )
    with st.container(border=True, key="ats_result_detail"):
        document_id = active["CV ID"]
        item = next(item for item in items if item["CV"] == document_id)
        _result_detail(ats, active, item, snapshots.get(document_id))


def _candidate_caption(row):
    score = row["Score"]
    source = " · HR reviewed" if row["HR review"] is not None else ""
    caption = f"{score} / 100{source}" if score is not None else "Not scored"
    return " · ".join(filter(None, (row.get("Job"), caption, row["Classification"],
                                    STATUSES[row["Status"]][1])))


def _remember_candidate(selection_key, radio_key):
    st.session_state[selection_key] = st.session_state[radio_key]


def _set_state(key, value):
    st.session_state[key] = value


def _dataframe(rows, **kwargs):
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", **kwargs)


def _result_detail(ats, row, item, score):
    document_id = row["CV ID"]
    if row.get("Job"):
        st.html('<header class="ats-application-heading">'
                f'<h3 class="ats-cv-title">{escape(row["Filename"])}</h3>'
                f'<p>Job: {escape(row["Job"])}</p></header>')
    else:
        st.html(f'<h3 class="ats-cv-title">{escape(row["Filename"])}</h3>')
    score_label = f"{row['Score']} / 100" if row["Score"] is not None else "Not scored"
    review = row["HR review"]
    source = "Reviewed by HR" if review is not None else "Calculated by ATS"
    score_source = f"<small>{source}</small>" if row["Score"] is not None else ""
    classification = row["Classification"]
    badge = _pill(classification, CLASSIFICATIONS[classification][0]) if classification else "—"
    st.html(
        '<dl class="ats-cv-stats">'
        '<div class="ats-cv-score"><dt>CV score</dt>'
        f'<dd><strong>{score_label}</strong>{score_source}</dd></div>'
        f'<div><dt>Classification</dt><dd>{badge}</dd></div>'
        f'<div><dt>Status</dt><dd>{_status(row["Status"])}</dd></div></dl>'
    )
    if row["Status"] == "Failed" and st.button(
        "View details", key=f"candidate_pipeline_{document_id}", icon=":material/arrow_forward:",
        help="Open Pipeline Monitor for this CV",
    ):
        open_pipeline_monitor(item["Job ID"], document_id)
    match, extracted, original = st.tabs(
        ["Match Details", "CV Summary", "Original CV"],
        key=f"ats_cv_tabs_{document_id}", on_change="rerun",
    )
    if match.open:
        with match:
            if score is None:
                with st.container(key="ats_empty_match", gap="small"):
                    if not row.get("Criteria ready", True):
                        st.caption("Scoring is paused until this job’s criteria are approved.")
                    if row["Status"] != "Scored":
                        st.caption(row["Stage"])
                    st.info("Match details will appear after scoring.")
            else:
                if row["Status"] != "Scored":
                    st.caption(row["Stage"])
                source_blocks = _evidence_source_blocks(ats, score)
                if review is None:
                    _matches(score, source_blocks)
                else:
                    _reviewed_matches(review, document_id)
                    with st.expander("Original automated evidence (before HR review)"):
                        _matches(score, source_blocks)
    if extracted.open:
        with extracted:
            profiles = ats.profiles.list(document_id=document_id)
            if profiles:
                profile = profiles[0]
                payload = ats.profiles.effective(profile)
                warnings = cv_summary_warnings(payload, profile.warnings or ())
                st.html(cv_summary_html(payload, warnings))
            else:
                st.info("No extracted profile is available yet.")
    if original.open:
        with original:
            _original_cv(ats, document_id)


MATCH_FILTERS = {
    "All": None, "Unverified": "REVIEW_REQUIRED",
    "No evidence": "NOT_EVIDENCED", "Verified": "EVIDENCED",
}


def _match_findings(findings, *, status_field, selected="All"):
    """Show actual unverified evidence first, then absent evidence and verified matches."""
    status = MATCH_FILTERS.get(selected)
    order = {"REVIEW_REQUIRED": 0, "NOT_EVIDENCED": 1, "EVIDENCED": 3}
    return sorted(
        (row for row in findings if status is None or row[status_field] == status),
        key=lambda row: order.get(row[status_field], 2),
    )


def _select_match_findings(findings, status_field, key):
    counts = Counter(row[status_field] for row in findings)
    with st.container(key=f"ats_match_filters_{key}", gap="xxsmall"):
        selected = st.segmented_control(
            "Filter criteria by evidence", list(MATCH_FILTERS), default="All",
            format_func=lambda label: (
                f"{label} ({len(findings) if label == 'All' else counts[MATCH_FILTERS[label]]})"
            ),
            label_visibility="collapsed", key=key,
        )
    visible = _match_findings(findings, status_field=status_field, selected=selected)
    if findings and not visible:
        st.caption("No criteria with this status.")
    return visible


def _reviewed_matches(review, document_id):
    st.caption("Original quotes below show the evidence before HR review.")
    blocks = []
    for finding in _select_match_findings(
        review["breakdown"], "HR status", f"ats_reviewed_match_filter_{document_id}",
    ):
        status, weight = finding["HR status"], finding["weight"]
        blocks.append(_requirement_block(
            finding["criterion"], weight, status, weight if status == "EVIDENCED" else 0,
            details=(
                _evidence_row("Review", escape(finding["reason"])),
                _evidence_row("Quotes excluded", escape(str(finding["excluded_sources"]))),
            ),
        ))
    st.html(f'<div class="ats-evidence-list ats-reviewed-evidence">{"".join(blocks)}</div>')


def _evidence_row(label, content):
    return f'<div class="ats-evidence-row"><dt>{label}</dt><dd>{content}</dd></div>'


def _requirement_block(name, weight, status, earned, *, details):
    match = EVIDENCE_LABELS.get(status, "Unresolved")
    tone = {"EVIDENCED": "green", "REVIEW_REQUIRED": "amber"}.get(status, "gray")
    maximum = escape(str(weight))
    emphasis = " ats-requirement-unverified" if status == "REVIEW_REQUIRED" else ""
    return (
        f'<article class="ats-requirement{emphasis}">'
        '<header class="ats-requirement-header">'
        f'<h4>{escape(name)}</h4><dl class="ats-requirement-metrics">'
        f'<div><dt>Weight</dt><dd>{maximum}%</dd></div>'
        f'<div><dt>Match</dt><dd>{_pill(match, tone)}</dd></div>'
        f'<div><dt>Points earned</dt><dd>{escape(str(earned))} / {maximum}</dd></div>'
        '</dl></header>'
        f'<dl class="ats-requirement-details">{"".join(details)}</dl></article>'
    )


def _evidence_source_blocks(ats, score):
    # Use the source of the scored profile, not a separately extracted or newer CV.
    try:
        source = ats.profiles.source(score.profile_id)
    except ATSError:
        return {}
    return {segment.reference: segment.text for segment in source.segments}


def _cutoff_excerpt(text):
    # A comma or a dangling connector usually marks a line that was cut off,
    # not a complete quote. Do not invent a continuation.
    return text.endswith((",", ";", ":")) or bool(re.search(
        r"\b(?:and|or|with|for|to|in|of|the|a|an|with a (?:strong|solid))$", text, re.I,
    ))


_EXCERPT_BULLET = re.compile(r"^(?:[•·▪◦*]|[-–—]\s|\d+[.)]\s)")


def _starts_mid_excerpt(text):
    # Lowercase continuations (not bullet points or mixed-case technology names).
    return len(text.split()) >= 3 and bool(re.match(r"^[a-z][a-z-]+\b", text))


def _excerpt_boundaries(text, source_text=None):
    """Display omitted-context markers only; never change the recorded quotation."""
    leading, trailing = _starts_mid_excerpt(text), _cutoff_excerpt(text)
    if not source_text:
        return leading, trailing
    # Match the exact words even when the PDF extractor inserted line breaks.
    matches = list(re.finditer(r"\s+".join(map(re.escape, text.split())), source_text))
    if len(matches) != 1:
        return leading, trailing
    start, end = matches[0].span()
    before, after = source_text[:start], source_text[end:]
    previous, following = before.rstrip(), after.lstrip()
    if previous and not _EXCERPT_BULLET.match(text):
        same_line = "\n" not in before[len(previous):]
        if not previous.endswith((".", "!", "?", ":", ";")) and (same_line or leading):
            leading = True
    if following and not text.endswith((".", "!", "?", "…")):
        same_line = "\n" not in after[:len(after) - len(following)]
        if not _EXCERPT_BULLET.match(following) and (
            same_line or _starts_mid_excerpt(following) or following[0].islower()
        ):
            trailing = True
    return leading, trailing


def _preview_quote_indices(excerpts, boundaries=None):
    def rank(index):
        text = excerpts[index]
        words = len(text.split())
        return (
            any(boundaries[index]) if boundaries is not None else (
                _cutoff_excerpt(text) or _starts_mid_excerpt(text)
            ),
            not 6 <= words <= 45,
            not text.endswith((".", "!", "?")) and ":" not in text,
        )

    ranked = sorted(range(len(excerpts)), key=rank)
    preview, normalized = [], []
    for index in ranked:
        folded = excerpts[index].casefold()
        if any(folded in other or other in folded for other in normalized):
            continue
        preview.append(index)
        normalized.append(folded)
        if len(preview) == 2:
            break
    return preview


def _quote_list(quotes, source_blocks=None):
    excerpts, boundaries, rows = [], [], []
    source_blocks = source_blocks or {}
    for quote in quotes:
        # Reflow extracted line breaks without replacing words in the source.
        text = " ".join(quote["source_excerpt"].split())
        if not text:
            continue
        excerpts.append(text)
        leading, trailing = _excerpt_boundaries(
            text, source_blocks.get(quote.get("source_reference")),
        )
        boundaries.append((leading, trailing))
        shown = escape(text.rstrip(",;:") if trailing else text)
        if leading and not text.startswith(("…", "...")):
            shown = f'<span aria-label="preceding context omitted">…</span> {shown}'
        if trailing and not text.endswith(("…", "...")):
            shown += '<span aria-label="excerpt continues">…</span>'
        reference = (
            f'CV page {quote["page_number"]}' if quote.get("page_number")
            else quote.get("source_reference") or "Original CV"
        )
        rows.append(
            f'<li><blockquote>{shown}</blockquote><small>{escape(reference)}</small></li>'
        )

    def list_html(items):
        return f'<ul class="ats-quote-list">{"".join(items)}</ul>'

    if not rows:
        return '<p class="ats-no-evidence">No CV excerpt available.</p>'
    if len(rows) == 1:
        return list_html(rows)
    preview = _preview_quote_indices(excerpts, boundaries)
    visible = list_html(rows[index] for index in preview)
    count = len(rows) - len(preview)
    if not count:
        return visible
    additional = list_html(row for index, row in enumerate(rows) if index not in preview)
    noun = "excerpt" if count == 1 else "excerpts"
    return (
        f'{visible}<details class="ats-more-evidence"><summary>'
        f'<span class="ats-evidence-closed">Show {count} more {noun}</span>'
        f'<span class="ats-evidence-open">Hide {count} {noun}</span>'
        f'</summary>{additional}</details>'
    )


def _matches(score, source_blocks=None):
    blocks = [
        _requirement_block(
            finding["name"], finding["weight"], finding["evidence_status"],
            finding["documented_points"],
            details=(
                '<div class="ats-evidence-row ats-quote-evidence">'
                '<dt class="ats-source-label">Source excerpts</dt>'
                f'<dd>{_quote_list(finding["evidence"], source_blocks)}</dd></div>',
            ),
        )
        for finding in _select_match_findings(
            score.criterion_breakdown, "evidence_status", f"ats_match_filter_{score.document_id}",
        )
    ]
    if blocks:
        st.html(f'<div class="ats-evidence-list ats-original-evidence">{"".join(blocks)}</div>')


def _original_cv(ats, document_id):
    from job_hire_ai.ui import preview_cv

    try:
        filename, data, kind = ats.documents.download(document_id)
        preview_cv(data, kind, document_id, filename=filename)
    except (ATSError, OSError) as exc:
        st.error(f"Could not open the original CV. {exc}")
