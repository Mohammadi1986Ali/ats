"""All-jobs overview and live job details for the local ATS."""

import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from html import escape

import pandas as pd
import streamlit as st

from job_hire_ai.cv_summary import cv_diagnostic_notes, cv_summary_html, cv_summary_warnings
from job_hire_ai.dashboard_view import (
    EVIDENCE_LABELS,
    candidate_results,
    filter_results,
    stage_details,
)
from job_hire_ai.errors import ATSError
from job_hire_ai.services.criteria_service import description_hash

CHART_BLUE = "#378add"
CHART_AMBER = "#ef9f27"
CHART_LIGHT_AMBER = "#f7d99d"
CHART_MINT = "#65ad9b"
CHART_GRAY = "#858a8d"

CLASSIFICATIONS = {
    "Good": ("green", CHART_MINT),
    "Medium": ("amber", CHART_LIGHT_AMBER),
    "Weak": ("gray", CHART_GRAY),
    "Needs review": ("alert", CHART_AMBER),
}
STATUSES = {
    "Active": ("green", "Active"),
    "Archived": ("gray", "Archived"),
    "Scored": ("green", "Completed"),
    "Running": ("blue", "Processing"),
    "Queued": ("amber", "Queued"),
    "Waiting": ("amber", "Waiting"),
    "Failed": ("alert", "Failed"),
}
RESULT_FILTERS = (
    "All CVs", "Scored", *CLASSIFICATIONS, "Queued", "Running", "Waiting", "Failed",
)
PAGE_SIZE = 5
JOBS_PER_PAGE = 10
REVIEW_PAGE_SIZE = 8


def open_job_page(page, job_id=None, *, create=False):
    st.session_state.navigation = page
    if page == "Dashboard":
        st.session_state.dashboard_job_id = job_id
        if job_id is not None:
            st.session_state.dashboard_scroll_to_top = True
    if page == "Jobs":
        st.session_state.show_create_vacancy = create
        st.session_state.jobs_detail_id = job_id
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

    with st.container(key="ats_job_detail_header"):
        st.button(
            "Dashboard", icon=":material/arrow_back:", key="dashboard_back", type="tertiary",
            on_click=open_job_page, args=("Dashboard",),
        )
        heading, actions = st.columns([3, 2], vertical_alignment="center")
        with heading:
            st.title(_literal_markdown(job.title))
            st.html(
                _status(job.status) + '<span class="ats-job-meta">'
                f'JOB-{job.id:03d} · Created {job.created_at:%b %d, %Y}</span>'
            )
        edit, upload = actions.columns(2)
        edit.button(
            "Edit Job", icon=":material/edit:", key=f"configure_{job.id}", width="stretch",
            on_click=open_job_page, args=("Jobs", job.id),
        )
        upload.button(
            "Upload CVs" if job.status == "Active" else "View CVs",
            icon=":material/upload_file:",
            type="primary", key=f"upload_{job.id}", width="stretch",
            on_click=open_job_page, args=("Applicants", job.id),
        )
    _job_details(ats, job)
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
        heading, actions = st.columns([5, 2], vertical_alignment="center")
        heading.title("Dashboard")
        refresh, add = actions.columns(2, gap="small")
        refresh.button(
            "Refresh", icon=":material/refresh:", key="dashboard_refresh", width="stretch",
        )
        add.button(
            "New job", icon=":material/add:", type="primary", width="stretch",
            on_click=open_job_page, args=("Jobs",), kwargs={"create": True},
        )

    _, items = ats.pipeline.overview()
    by_job = defaultdict(list)
    for item in items:
        by_job[item["Job ID"]].append(item)

    summaries = {}
    review_rows = []
    dates = []
    for job in jobs:
        current = by_job[job.id]
        scores = ats.candidate_scoring.list_for_vacancy(job.id) if current else []
        results, snapshots = candidate_results(
            job, current, scores, criteria_ready=True,
            reviewed=ats.hr_scores.current_for_evidence_scores(scores),
        )
        summaries[job.id] = _summary(results)
        review_rows.extend(
            (job, row) for row in results
            if row["Status"] == "Scored" and row["Classification"] == "Needs review"
        )
        dates.extend(snapshots[row["CV ID"]].created_at for row in results
                     if row["Status"] == "Scored")

    total = sum(s["total"] for s in summaries.values())
    scored = sum(s["scored"] for s in summaries.values())
    failed = sum(s["failed"] for s in summaries.values())
    classifications = sum((s["classes"] for s in summaries.values()), Counter())
    with st.container(border=True, key="ats_dashboard_metrics"):
        metrics = (
            ("Total Jobs", len(jobs)),
            ("Total CVs", total),
            ("Fully Scored CVs", scored),
            ("Processing", total - scored - failed),
            ("Failed", failed),
        )
        for column, (label, value) in zip(st.columns(len(metrics)), metrics, strict=True):
            column.metric(label, value)

    st.subheader("Jobs")
    with st.container(key="ats_dashboard_filters"):
        tabs, search = st.columns([2, 3], vertical_alignment="center")
        status = tabs.segmented_control(
            "Job status", ["All jobs", "Active", "Archived"], default="All jobs",
            label_visibility="collapsed", key="dashboard_job_status",
            on_change=_set_state, args=("dashboard_job_page", 1),
        )
        query = search.text_input(
            "Search by job title", placeholder="Search by job title", icon=":material/search:",
            label_visibility="collapsed", key="dashboard_job_search",
            on_change=_set_state, args=("dashboard_job_page", 1),
        ).strip().casefold()
    matching = [
        job for job in jobs
        if status in {None, "All jobs", job.status} and query in job.title.casefold()
    ]
    if not jobs:
        st.info("Create a job and add its description to start reviewing CVs.")
    elif matching:
        _jobs_table(matching, summaries)
    else:
        st.info("No jobs match your filters.")

    if total:
        analytics = st.expander(
            "Scoring analytics", icon=":material/monitoring:",
            key="dashboard_analytics", on_change="rerun",
        )
        if analytics.open:
            with analytics:
                _analytics(scored, total, classifications, dates, review_rows=review_rows)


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


def _status(status):
    return _pill(STATUSES[status][1], STATUSES[status][0])


def _progress(scored, total):
    percentage = round(100 * scored / total) if total else 0
    st.html(
        f'<div class="ats-progress-label">{scored} / {total} ({percentage}%)</div>'
        + _bar(percentage, "CV scoring progress")
    )


def _bar(percentage, label):
    return (
        f'<div class="ats-bar" role="progressbar" aria-label="{label}" aria-valuemin="0" '
        f'aria-valuemax="100" aria-valuenow="{percentage}">'
        f'<span style="width:{percentage}%"></span></div>'
    )


def _classification_chart(counts, *, actionable=False):
    total = sum(counts.values())
    start = 0
    stops = []
    legend = []
    for label, (_, hex_color) in CLASSIFICATIONS.items():
        count = counts[label]
        share = count / total * 100 if total else 0
        if share:
            stops.append(f"{hex_color} {start:.5f}% {start + share:.5f}%")
        start += share
        if actionable and label == "Needs review":
            continue
        legend.append(
            f'<li><span><i class="ats-dot" style="--ats-dot:{hex_color}"></i>{label}</span>'
            f'<strong>{count} <small>({share:.0f}%)</small></strong></li>'
        )
    ring = f'conic-gradient({", ".join(stops)})' if stops else "var(--ats-track)"
    st.html(
        '<div class="ats-chart">'
        f'<div class="ats-donut" style="background:{ring}" aria-hidden="true">'
        f'<div><strong>{total}</strong><small>scored CVs</small></div></div>'
        f'<ul aria-label="Classification of {total} scored CVs">{"".join(legend)}</ul></div>'
    )


def _trend(dates):
    today = datetime.now(UTC).astimezone().date()
    counts = Counter(
        (stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp).astimezone().date()
        for stamp in dates
    )
    days = [today - timedelta(days=offset) for offset in range(6, -1, -1)]
    labels = [day.strftime("%b %d") for day in days]
    data = pd.DataFrame({"Day": labels,
                         "CVs scored": [counts[day] for day in days]})
    ceiling = max(1, max(counts[day] for day in days))
    st.vega_lite_chart(
        data,
        spec={
            "height": 124,
            "encoding": {
                "x": {"field": "Day", "type": "ordinal", "sort": labels,
                      "axis": {"title": None, "labelAngle": 0}},
                "y": {"field": "CVs scored", "type": "quantitative",
                      "scale": {"domainMin": 0, "domainMax": ceiling},
                      "axis": {"title": None, "tickMinStep": 1}},
                "tooltip": [{"field": "Day", "type": "ordinal"},
                            {"field": "CVs scored", "type": "quantitative"}],
            },
            "layer": [
                {"mark": {"type": "area", "color": CHART_BLUE, "opacity": 0.18}},
                {"mark": {"type": "line", "color": CHART_BLUE,
                          "point": {"filled": True, "size": 44}}},
            ],
        },
        width="stretch",
    )


def _analytics(scored, total, classifications, dates, *, review_rows=None):
    results, activity = st.columns([1, 1.4])
    with results, st.container(border=True, key="ats_detail_classes"):
        st.html('<h4 class="ats-section-heading">CV classifications</h4>')
        _classification_chart(classifications, actionable=bool(review_rows))
        if review_rows:
            count = len(review_rows)
            share = 100 * count / scored if scored else 0
            st.button(
                f"Needs review ({count}) · {share:.0f}%", icon=":material/rule:",
                key="dashboard_review_queue_toggle", on_click=_toggle_review_queue,
                help="Show or hide the CVs whose score classification could change after review.",
            )
        st.caption("Scoring progress")
        _progress(scored, total)
    with activity, st.container(border=True, key="ats_overall_trend"):
        st.html('<h4 class="ats-section-heading">CVs scored in the last 7 days</h4>')
        _trend(dates)

    if review_rows is not None and st.session_state.get("dashboard_review_queue_open"):
        _review_queue(review_rows)


def _toggle_review_queue():
    key = "dashboard_review_queue_open"
    st.session_state[key] = not st.session_state.get(key, False)


def _open_review_candidate(job_id, document_id):
    open_job_page("Dashboard", job_id)
    st.session_state.pop("dashboard_scroll_to_top", None)
    st.session_state["dashboard_review_target"] = (job_id, document_id)


def _review_queue(rows):
    with st.container(border=True, key="ats_review_queue"):
        st.subheader("CVs that need review")
        if not rows:
            st.caption("No scored CVs currently need review.")
            return
        st.caption("Open a CV to see which job requirements still need evidence checked.")
        page_key = "dashboard_review_queue_page"
        page_count = (len(rows) + REVIEW_PAGE_SIZE - 1) // REVIEW_PAGE_SIZE
        page = min(st.session_state.get(page_key, 1), page_count)
        start = (page - 1) * REVIEW_PAGE_SIZE
        for job, row in rows[start:start + REVIEW_PAGE_SIZE]:
            with st.container(border=True, key=f'ats_review_row_{row["CV ID"]}'):
                info, action = st.columns([4, 1.5], vertical_alignment="center")
                requirements = " · ".join(
                    f"{escape(name)} ({escape(str(weight))}%)"
                    for name, weight in row["Unresolved requirements"]
                )
                info.html(
                    f'<h4 class="ats-review-filename">{escape(row["Filename"])}</h4>'
                    f'<p class="ats-review-job">{escape(job.title)}</p>'
                    f'<p class="ats-review-requirements"><strong>Check:</strong> '
                    f'{requirements or "See Match Details for unresolved evidence."}</p>'
                )
                action.button(
                    "View match details", key=f'open_review_cv_{row["CV ID"]}',
                    on_click=_open_review_candidate, args=(job.id, row["CV ID"]), width="stretch",
                )
        if page_count > 1:
            previous, counter, following = st.columns(3, vertical_alignment="center")
            previous.button(
                "Previous", key="dashboard_review_prev", disabled=page == 1,
                on_click=_set_state, args=(page_key, page - 1),
            )
            counter.caption(f"Page {page} of {page_count}")
            following.button(
                "Next", key="dashboard_review_next", disabled=page == page_count,
                on_click=_set_state, args=(page_key, page + 1),
            )


def _candidate_sort_key(row):
    score = row["Score"]
    return (score is None, -(score or 0), row["CV ID"])


def _select_review_target(job_id, results, candidates_label):
    target = st.session_state.pop("dashboard_review_target", None)
    if not target or target[0] != job_id:
        return False
    document_id = target[1]
    index = next(
        (i for i, row in enumerate(sorted(results, key=_candidate_sort_key))
         if row["CV ID"] == document_id),
        None,
    )
    if index is None:
        st.info("That CV is no longer available for this job.")
        return False
    st.session_state[f"ats_job_tabs_{job_id}"] = candidates_label
    st.session_state[f"result_query_{job_id}"] = ""
    st.session_state[f"result_filter_{job_id}"] = "All CVs"
    st.session_state[f"result_page_{job_id}"] = index // PAGE_SIZE + 1
    st.session_state[f"result_document_{job_id}"] = document_id
    st.session_state[f"ats_cv_tabs_{document_id}"] = "Match Details"
    return True


def _jobs_table(jobs, summaries):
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
                st.html(
                    '<div class="ats-job-grid ats-job-data">'
                    f'<div><div class="job-directory-title">{escape(job.title)}</div>'
                    f'<div class="job-directory-meta">Job {job.id}{escape(department)}</div></div>'
                    f'<span data-label="Status">{_status(job.status)}</span>'
                    f'<strong data-label="CVs">{total:,}</strong>'
                    f'<div data-label="Scoring"><span>{scored:,} of {total:,}</span>'
                    f'{_bar(percent, "CV scoring progress")}</div></div>'
                )
                with st.container(key=f"ats_job_actions_{job.id}"):
                    edit, view = st.columns([1, 1.35], gap="small")
                    edit.button(
                        "Edit", help=f"Edit {job.title}", key=f"configure_{job.id}",
                        on_click=open_job_page, args=("Jobs", job.id), type="tertiary",
                        width="stretch",
                    )
                    view.button(
                        "View", help=f"View {job.title}", key=f"open_job_{job.id}",
                        on_click=open_job_page, args=("Dashboard", job.id), width="stretch",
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
def _job_details(ats, job):
    _, items = ats.pipeline.overview(job.id)
    scores = ats.candidate_scoring.list_for_vacancy(job.id)
    configs = ats.criteria.history(job.id)
    current_hash = description_hash(job.description)
    approved = next((c for c in configs if c.status == "APPROVED"
                     and c.job_description_hash == current_hash), None)
    draft = next((c for c in configs if c.status == "DRAFT"
                  and c.job_description_hash == current_hash), None)
    results, snapshots = candidate_results(
        job, items, scores, approved is not None,
        reviewed=ats.hr_scores.current_for_evidence_scores(scores),
    )
    summary = _summary(results)
    criteria = (approved or draft).criteria if approved or draft else []
    with st.container(border=True, key="ats_detail_progress"):
        _pipeline_chart(items, results)

    candidates_label = f"Candidates ({len(results)})"
    opened_review = _select_review_target(job.id, results, candidates_label)
    candidates, jd, analytics, pipeline = st.tabs(
        [candidates_label, "JD Requirements", "Analytics", "Pipeline Logs"],
        key=f"ats_job_tabs_{job.id}", on_change="rerun",
    )
    if candidates.open:
        with candidates:
            _candidates(ats, job, results, items, snapshots)
        if opened_review:
            st.html(
                """<script>requestAnimationFrame(() => requestAnimationFrame(() => {
                    document.querySelector('.st-key-ats_result_detail')
                        ?.scrollIntoView({block: 'start'});
                }));</script>""",
                unsafe_allow_javascript=True,
            )
    if jd.open:
        with jd, st.container(border=True):
            st.markdown("#### Job requirements")
            state = "Approved" if approved else "Draft" if draft else "Awaiting analysis"
            st.caption(
                f'{state} · {len(criteria)} requirements · '
                f'{sum(c.weight or 0 for c in criteria)}% total weight'
            )
            if not approved:
                st.info("Approve requirements in Edit Job to enable scoring.")
            if criteria:
                _dataframe([
                    {"Requirement": c.name, "Weight": c.weight, "Type": c.requirement_type.title(),
                     "Description": c.description}
                    for c in sorted(criteria, key=lambda criterion: criterion.display_order)
                ])
            st.text(job.description)
    if analytics.open:
        with analytics, st.container(border=True):
            _analytics(
                summary["scored"], summary["total"], summary["classes"],
                [snapshots[row["CV ID"]].created_at for row in results
                 if row["Status"] == "Scored"],
            )
    if pipeline.open:
        with pipeline:
            if items:
                _dataframe([{"CV": item["Filename"], **stage}
                            for item in items for stage in stage_details(item)])
            else:
                st.info("Pipeline activity will appear after you upload CVs.")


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
    legend, segments = [], []
    offset = 0
    for label, color in palette:
        count = counts[label]
        if count:
            left, right = 100 * offset / total, 100 * (offset + count) / total
            segments.append(f"{color} {left:.5f}% {right:.5f}%")
            offset += count
        share = count / total * 100 if total else 0
        legend.append(
            f'<li><span><i class="ats-dot" style="--ats-dot:{color}"></i>{label}</span>'
            f'<strong>{count} <small>({share:.0f}%)</small></strong></li>'
        )
    summary = f'{counts["Scored"]} of {total} CVs scored' if total else "No CVs uploaded yet"
    content = ""
    if total:
        gradient = f'conic-gradient({", ".join(segments)})'
        content = (
            f'<div class="ats-pipeline-pie" style="background:{gradient}" aria-hidden="true">'
            '</div>'
            f'<ul aria-label="CV processing breakdown">{"".join(legend)}</ul>'
        )
    st.html(
        '<section class="ats-pipeline-chart" aria-label="CV processing by stage">'
        '<div class="ats-pipeline-overview"><h3>CV processing</h3>'
        f'<p>{summary}</p></div>{content}</section>'
    )


def _candidates(ats, job, results, items, snapshots):
    if not results:
        st.info("Uploaded CVs will appear here as soon as they enter the queue.")
        return
    with st.container(key="ats_cv_workspace"):
        _candidate_workspace(ats, job, results, items, snapshots)


def _candidate_workspace(ats, job, results, items, snapshots):
    with st.container(border=True, key="ats_candidate_table"):
        heading, search, filters = st.columns(
            [1.15, 1.6, 1], gap="small", vertical_alignment="center",
        )
        heading.html('<h4 class="ats-section-heading">Candidate CVs</h4>')
        query = search.text_input(
            "Search candidates", placeholder="Search CVs…",
            label_visibility="collapsed", key=f"result_query_{job.id}",
            on_change=_set_state, args=(f"result_page_{job.id}", 1),
        )
        selection = filters.selectbox(
            "Candidate filter", RESULT_FILTERS, label_visibility="collapsed",
            key=f"result_filter_{job.id}",
            format_func=lambda value: STATUSES[value][1] if value in STATUSES else value,
            on_change=_set_state, args=(f"result_page_{job.id}", 1),
        )
        filtered = filter_results(results, query, selection)
        if not filtered:
            st.info("No CVs match these filters.")
            return
        filtered.sort(key=_candidate_sort_key)
        page_count = (len(filtered) + PAGE_SIZE - 1) // PAGE_SIZE
        page_key = f"result_page_{job.id}"
        page = min(st.session_state.get(page_key, 1), page_count)
        start = (page - 1) * PAGE_SIZE
        visible = filtered[start:start + PAGE_SIZE]
        by_id = {row["CV ID"]: row for row in visible}
        selection_key = f"result_document_{job.id}"
        radio_key = f"ats_cv_radio_{job.id}"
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
                key=f"previous_{job.id}", on_click=_set_state, args=(page_key, page - 1),
            )
            number.caption(f"{page} / {page_count}")
            following.button(
                "", icon=":material/chevron_right:", help="Next page", disabled=page == page_count,
                key=f"next_{job.id}", on_click=_set_state, args=(page_key, page + 1),
            )
    with st.container(border=True, key="ats_result_detail"):
        document_id = active["CV ID"]
        item = next(item for item in items if item["CV"] == document_id)
        _result_detail(ats, active, item, snapshots.get(document_id))


def _candidate_caption(row):
    score = row["Score"]
    source = " · HR reviewed" if row["HR review"] is not None else ""
    caption = f"{score} / 100{source}" if score is not None else "Not scored"
    return " · ".join(filter(None, (caption, row["Classification"], STATUSES[row["Status"]][1])))


def _remember_candidate(selection_key, radio_key):
    st.session_state[selection_key] = st.session_state[radio_key]


def _set_state(key, value):
    st.session_state[key] = value


def _dataframe(rows, **kwargs):
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", **kwargs)


def _result_detail(ats, row, item, score):
    document_id = row["CV ID"]
    st.html(f'<h3 class="ats-cv-title">{escape(row["Filename"])}</h3>')
    score_label = f"{row['Score']} / 100" if score is not None else "—"
    review = row["HR review"]
    score_title = "HR-reviewed score" if review is not None else "Automated score"
    classification = row["Classification"]
    badge = _pill(classification, CLASSIFICATIONS[classification][0]) if classification else "—"
    st.html(
        '<dl class="ats-cv-stats">'
        f'<div><dt>{score_title}</dt><dd><strong>{score_label}</strong></dd></div>'
        f'<div><dt>Classification</dt><dd>{badge}</dd></div>'
        f'<div><dt>Status</dt><dd>{_status(row["Status"])}</dd></div></dl>'
    )
    match, extracted, original = st.tabs(
        ["Match Details", "CV Summary", "Original CV"],
        key=f"ats_cv_tabs_{document_id}", on_change="rerun",
    )
    if match.open:
        with match:
            if row["Status"] != "Scored":
                st.caption(row["Stage"])
                for stage in stage_details(item):
                    if stage["Details"] and stage["Status"] == "Failed":
                        st.error(stage["Details"])
            if score is None:
                st.info("Match details will appear after scoring.")
            elif review is None:
                _matches(ats, score)
            else:
                _reviewed_matches(review)
                with st.expander("Original automated evidence (before HR review)"):
                    _matches(ats, score)
    if extracted.open:
        with extracted:
            profiles = ats.profiles.list(document_id=document_id)
            if profiles:
                profile = profiles[0]
                payload = ats.profiles.effective(profile)
                warnings = cv_summary_warnings(payload, profile.warnings or ())
                st.html(cv_summary_html(payload, warnings))
                technical = st.expander(
                    "Technical details", key=f"ats_cv_technical_{document_id}", on_change="rerun",
                )
                if technical.open:
                    with technical:
                        notes = "".join(
                            f"<li>{escape(note)}</li>" for note in cv_diagnostic_notes(warnings)
                        )
                        st.html(f"<h4>What to check</h4><ul>{notes}</ul>")
                        if st.toggle("Show raw diagnostics", key=f"ats_cv_raw_{document_id}"):
                            if warnings:
                                raw = "".join(f"<li>{escape(warning)}</li>" for warning in warnings)
                                st.html(f"<h4>Extraction diagnostics</h4><ul>{raw}</ul>")
                            st.caption("Raw CV profile")
                            st.json(payload, expanded=1)
            else:
                st.info("No extracted profile is available yet.")
    if original.open:
        with original:
            _original_cv(ats, document_id)


def _reviewed_matches(review):
    st.caption(
        f'{review["review_weight"]} unresolved points after HR review. '
        "Original quotes below are the pre-review record, not the reviewed result."
    )
    blocks = []
    for finding in review["breakdown"]:
        status, weight = finding["HR status"], finding["weight"]
        blocks.append(_requirement_block(finding["criterion"], weight, (
            _evidence_row("Match", escape(EVIDENCE_LABELS.get(status, "Unresolved"))),
            _evidence_row("Points", escape(f'{weight if status == "EVIDENCED" else 0}/{weight}')),
            _evidence_row("Review", escape(finding["reason"])),
            _evidence_row("Quotes excluded", escape(str(finding["excluded_sources"]))),
        )))
    st.html(f'<div class="ats-evidence-list ats-reviewed-evidence">{"".join(blocks)}</div>')


def _evidence_row(label, content):
    return f'<div class="ats-evidence-row"><dt>{label}</dt><dd>{content}</dd></div>'


def _requirement_block(name, weight, rows):
    return (
        '<article class="ats-requirement">'
        f'<h4>{escape(name)} <span>({escape(str(weight))}%)</span></h4>'
        f'<dl>{"".join(rows)}</dl></article>'
    )


def _preview_quote_indices(quotes):
    # All quotes are already verified matches. Prefer self-contained excerpts
    # over short mentions or long blocks, without changing the saved evidence.
    excerpts = [" ".join(quote["source_excerpt"].casefold().split()) for quote in quotes]
    ranked = sorted(
        range(len(quotes)),
        key=lambda index: not 8 <= len(excerpts[index].split()) <= 45,
    )
    first = ranked[0]
    second = next(
        (
            index for index in ranked[1:]
            if excerpts[index] not in excerpts[first] and excerpts[first] not in excerpts[index]
        ),
        ranked[1],
    )
    return {first, second}


def _quote_list(quotes):
    if not quotes:
        return "—"
    rows = []
    for quote in quotes:
        reference = (
            f'CV page {quote["page_number"]}' if quote.get("page_number")
            else quote.get("source_reference")
        )
        source = f'<small>{escape(reference)}</small>' if reference else ""
        rows.append(f'<li><p>{escape(quote["source_excerpt"])}</p>{source}</li>')

    def list_html(items):
        return f'<ul class="ats-quote-list">{"".join(items)}</ul>'

    if len(rows) <= 2:
        return list_html(rows)
    preview = _preview_quote_indices(quotes)
    visible = list_html(row for index, row in enumerate(rows) if index in preview)
    additional = list_html(row for index, row in enumerate(rows) if index not in preview)
    count = len(rows) - len(preview)
    noun = "excerpt" if count == 1 else "excerpts"
    return (
        f'{visible}<details class="ats-more-evidence"><summary>'
        f'<span class="ats-evidence-closed">Show {count} more {noun}</span>'
        f'<span class="ats-evidence-open">Hide {count} {noun}</span>'
        f'</summary>{additional}</details>'
    )


def _matches(ats, score):
    config = ats.criteria.get(score.configuration_id)
    if score.review_weight:
        st.caption(f"{score.review_weight} unresolved points · JD version {config.version}")
    blocks = []
    for finding in score.criterion_breakdown:
        status = EVIDENCE_LABELS.get(finding["evidence_status"], "Unresolved")
        points = f'{finding["documented_points"]}/{finding["weight"]}'
        blocks.append(_requirement_block(finding["name"], finding["weight"], (
            _evidence_row("Match", escape(status)),
            _evidence_row("Points", escape(points)),
            _evidence_row("Evidence from CV", _quote_list(finding["evidence"])),
        )))
    if blocks:
        st.html(f'<div class="ats-evidence-list ats-original-evidence">{"".join(blocks)}</div>')


def _original_cv(ats, document_id):
    from job_hire_ai.ui import preview_cv

    try:
        filename, data, kind = ats.documents.download(document_id)
        preview_cv(data, kind, document_id, filename=filename)
    except (ATSError, OSError) as exc:
        st.error(f"Could not open the original CV. {exc}")
