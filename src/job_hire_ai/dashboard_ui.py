"""All-jobs overview and live job details for the local ATS."""

import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path

import pandas as pd
import streamlit as st

from job_hire_ai.dashboard_view import (
    EVIDENCE_LABELS,
    candidate_results,
    filter_results,
    stage_details,
)
from job_hire_ai.errors import ATSError
from job_hire_ai.services.criteria_service import description_hash

CLASSIFICATIONS = {
    "Good": ("green", "#15bf3b"),
    "Medium": ("amber", "#ffba13"),
    "Weak": ("red", "#fc4042"),
    "Needs review": ("violet", "#a79abe"),
}
STATUSES = {
    "Active": ("green", "Active"),
    "Archived": ("gray", "Archived"),
    "Scored": ("green", "Completed"),
    "Running": ("blue", "Processing"),
    "Queued": ("blue", "Queued"),
    "Waiting": ("amber", "Waiting"),
    "Failed": ("red", "Failed"),
}
RESULT_FILTERS = (
    "All CVs", "Scored", *CLASSIFICATIONS, "Queued", "Running", "Waiting", "Failed",
)
PAGE_SIZE = 5


def open_job_page(page, job_id=None, *, create=False):
    st.session_state.navigation = page
    if page == "Dashboard":
        st.session_state.dashboard_job_id = job_id
    if page == "Jobs":
        st.session_state.show_create_vacancy = create
    if job_id is not None:
        st.session_state.workspace_job_id = job_id
        if page == "Jobs":
            st.session_state.job_status_filter = "All"


def dashboard(ats):
    st.html(Path(__file__).with_name("dashboard.css"))
    jobs = ats.vacancies.list()
    selected_id = st.session_state.get("dashboard_job_id")
    job = next((job for job in jobs if job.id == selected_id), None)
    if job is None:
        st.session_state.pop("dashboard_job_id", None)
        _overview(ats, jobs)
        return

    st.button(
        "All jobs", icon=":material/work_outline:", key="dashboard_back",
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
        icon=":material/upload_file:", type="primary", key=f"upload_{job.id}", width="stretch",
        on_click=open_job_page, args=("Candidates", job.id),
    )
    _job_details(ats, job)


def _overview(ats, jobs):
    heading, model, refresh = st.columns([5, 1.7, 1], vertical_alignment="center")
    with heading:
        st.title("Dashboard – Overview")
        st.caption("All jobs, candidates, and processing status")
    status = ats.provider.check()
    color = "green" if status.available else "amber" if status.connected else "gray"
    model_label = status.model if status.available else "Model unavailable"
    if not status.connected:
        model_label = "Offline"
    model.html(
        f'<div class="ats-model" title="{escape(status.message)}">'
        f'<span class="ats-dot ats-{color}"></span> Local AI (Ollama)'
        f'<small>{escape(model_label)}</small>'
        '</div>'
    )
    refresh.button("Refresh", icon=":material/refresh:", key="dashboard_refresh", width="stretch")

    _, items = ats.pipeline.overview()
    by_job = defaultdict(list)
    for item in items:
        by_job[item["Job ID"]].append(item)

    summaries = {}
    dates = []
    for job in jobs:
        current = by_job[job.id]
        scores = ats.candidate_scoring.list_for_vacancy(job.id) if current else []
        results, snapshots = candidate_results(job, current, scores, criteria_ready=True)
        summaries[job.id] = _summary(results)
        dates.extend(snapshots[row["CV ID"]].created_at for row in results
                     if row["Status"] == "Scored")

    total = sum(s["total"] for s in summaries.values())
    scored = sum(s["scored"] for s in summaries.values())
    failed = sum(s["failed"] for s in summaries.values())
    classifications = sum((s["classes"] for s in summaries.values()), Counter())
    metrics = (
        ("Total Jobs", len(jobs), "blue", "work_outline"),
        ("Total CVs", total, "violet", "description"),
        ("Fully Scored CVs", scored, "green", "check_circle"),
        ("Processing", total - scored - failed, "amber", "pending"),
        ("Failed", failed, "red", "warning"),
    )
    for column, (label, value, color, icon) in zip(st.columns(5), metrics, strict=True):
        with column, st.container(key=f"ats_metric_{color}", border=True):
            st.metric(f":material/{icon}:  {label}", value)

    progress, classes, trend = st.columns([1, 1.08, 1.1])
    with progress, st.container(border=True, key="ats_overall_progress"):
        st.markdown("#### Overall Processing Progress")
        _progress(scored, total)
    with classes, st.container(border=True, key="ats_overall_classes"):
        st.markdown("#### Candidate Classification (All Jobs)")
        _classification_chart(classifications)
    with trend, st.container(border=True, key="ats_overall_trend"):
        st.markdown("#### Processing Trend (Last 7 Days)")
        _trend(dates)

    with st.container(border=True, key="ats_jobs_panel"):
        title, search, add = st.columns([3, 2, 1], vertical_alignment="center")
        title.markdown(f"### :material/work_outline: Jobs ({len(jobs)})")
        query = search.text_input(
            "Search job by title", placeholder="Search job by title…",
            label_visibility="collapsed", key="dashboard_job_search",
        ).strip().casefold()
        add.button(
            "Add Job", icon=":material/add:", type="primary", width="stretch",
            on_click=open_job_page, args=("Jobs",), kwargs={"create": True},
        )
        if not jobs:
            st.info("Create a job and add its description to start reviewing CVs.")
        elif matching := [job for job in jobs if query in job.title.casefold()]:
            _jobs_table(matching, summaries)
        else:
            st.info("No jobs match your search.")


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


def _classification_chart(counts):
    total = sum(counts.values())
    start = 0
    stops = []
    legend = []
    for label, (color, hex_color) in CLASSIFICATIONS.items():
        count = counts[label]
        share = count / total * 100 if total else 0
        if share:
            stops.append(f"{hex_color} {start:.5f}% {start + share:.5f}%")
        start += share
        legend.append(
            f'<li><span><i class="ats-dot ats-{color}"></i>{label}</span>'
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
                {"mark": {"type": "area", "color": "#82baff", "opacity": 0.32}},
                {"mark": {"type": "line", "color": "#065fff",
                          "point": {"filled": True, "size": 44}}},
            ],
        },
        width="stretch",
    )


def _jobs_table(jobs, summaries):
    with st.container(key="ats_job_rows"):
        name, values, actions = st.columns([2.5, 6.7, 0.65], vertical_alignment="center")
        name.html('<div class="ats-table-heading">Job (Role)</div>')
        values.html(
            '<div class="ats-job-grid ats-table-heading">'
            + "".join(f"<span>{label}</span>" for label in (
                "Status", "Total CVs", "Scoring Progress", "Good", "Medium", "Weak", "Review",
                "Last Updated",
            ))
            + "</div>"
        )
        actions.html('<div class="ats-table-heading">Actions</div>')
        for job in jobs:
            with st.container(key=f"ats_job_row_{job.id}"):
                name, values, actions = st.columns([2.5, 6.7, 0.65], vertical_alignment="center")
                name.button(
                    _literal_markdown(job.title), key=f"open_job_{job.id}", width="stretch",
                    on_click=open_job_page, args=("Dashboard", job.id),
                )
                summary = summaries[job.id]
                scored, total = summary["scored"], summary["total"]
                percent = round(100 * scored / total) if total else 0
                badges = "".join(
                    f'<span data-label="{label}">{_pill(summary["classes"][label], color)}</span>'
                    for label, (color, _) in CLASSIFICATIONS.items()
                )
                updated = job.updated_at
                updated = (updated.replace(tzinfo=UTC) if updated.tzinfo is None else updated)
                updated = updated.astimezone()
                values.html(
                    '<div class="ats-job-grid">'
                    f'<span data-label="Status">{_status(job.status)}</span>'
                    f'<strong data-label="Total CVs">{total}</strong>'
                    f'<div data-label="Scoring progress">{percent}% ({scored}/{total})'
                    f'{_bar(percent, "CV scoring progress")}</div>{badges}'
                    f'<time data-label="Last updated">{updated:%b %d, %Y %H:%M}</time></div>'
                )
                actions.button(
                    "", icon=":material/edit:", help=f"Edit {job.title}",
                    key=f"configure_{job.id}", on_click=open_job_page,
                    args=("Jobs", job.id),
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
    results, snapshots = candidate_results(job, items, scores, approved is not None)
    summary = _summary(results)
    criteria = (approved or draft).criteria if approved or draft else []
    progress, results_column, requirements = st.columns([1.3, 1.1, 1])
    with progress, st.container(border=True, key="ats_detail_progress"):
        st.markdown("#### CV Processing Progress")
        _progress(summary["scored"], summary["total"])
        stages = (
            ("Extract", sum(item.get("PROFILE_EXTRACTION") == "COMPLETED" for item in items)),
            ("Match", sum(item.get("MATCHING") == "COMPLETED" for item in items)),
            ("Score", summary["scored"]),
        )
        for column, (label, count) in zip(st.columns(3), stages, strict=True):
            done = count > 0 and count == len(items)
            stage_class, check = (" ats-stage-done", "✓ ") if done else ("", "")
            column.html(
                f'<div class="ats-stage{stage_class}"><strong>{check}{label}</strong>'
                f'<small>{count} / {len(items)}</small></div>'
            )
    with results_column, st.container(border=True, key="ats_detail_classes"):
        st.markdown("#### CV Results")
        _classification_chart(summary["classes"])
    with requirements, st.container(border=True, key="ats_detail_requirements"):
        st.markdown("#### Job Requirements (JD)")
        st.html(
            '<dl class="ats-requirements">'
            f'<div><dt>Requirements</dt><dd>{len(criteria)}</dd></div>'
            f'<div><dt>Total weight</dt><dd>{sum(c.weight or 0 for c in criteria)}%</dd></div>'
            '<div><dt>Status</dt><dd>'
            f'{"Approved" if approved else "Draft" if draft else "Awaiting analysis"}</dd></div>'
            '</dl>'
        )
        if criteria:
            top = sorted(criteria, key=lambda criterion: criterion.weight or 0, reverse=True)[:5]
            st.html(f'<p class="ats-top-skills"><strong>Top requirements</strong> '
                    f'{escape(", ".join(c.name for c in top))}</p>')
        if not approved:
            st.caption("Approve requirements in Edit Job to enable scoring.")

    candidates, jd, analytics, pipeline = st.tabs(
        [f"Candidates ({len(results)})", "JD Requirements", "Analytics", "Pipeline Logs"],
        key=f"ats_job_tabs_{job.id}", on_change="rerun",
    )
    if candidates.open:
        with candidates:
            _candidates(ats, job, results, items, snapshots)
    if jd.open:
        with jd:
            if criteria:
                _dataframe([
                    {"Requirement": c.name, "Weight": c.weight, "Type": c.requirement_type.title(),
                     "Description": c.description}
                    for c in sorted(criteria, key=lambda criterion: criterion.display_order)
                ])
            st.text(job.description)
    if analytics.open:
        with analytics, st.container(border=True):
            st.markdown("#### CVs scored per day")
            _trend([snapshots[row["CV ID"]].created_at for row in results
                    if row["Status"] == "Scored"])
    if pipeline.open:
        with pipeline:
            if items:
                _dataframe([{"CV": item["Filename"], **stage}
                            for item in items for stage in stage_details(item)])
            else:
                st.info("Pipeline activity will appear after you upload CVs.")


def _candidates(ats, job, results, items, snapshots):
    if not results:
        st.info("Uploaded CVs will appear here as soon as they enter the queue.")
        return
    table, detail = st.columns([1, 1.32])
    with table, st.container(border=True, key="ats_candidate_table"):
        search, filters = st.columns([2, 1])
        query = search.text_input(
            "Search candidates", placeholder="Search candidate, skill, or file…",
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
        filtered.sort(key=lambda row: (row["Score"] is None, -(row["Score"] or 0), row["CV ID"]))
        page_count = (len(filtered) + PAGE_SIZE - 1) // PAGE_SIZE
        page_key = f"result_page_{job.id}"
        page = min(st.session_state.get(page_key, 1), page_count)
        start = (page - 1) * PAGE_SIZE
        visible = filtered[start:start + PAGE_SIZE]
        selection_key = f"result_document_{job.id}"
        selected_id = st.session_state.get(selection_key)
        active = next((row for row in visible if row["CV ID"] == selected_id), visible[0])
        st.html('<div class="ats-candidate-head"><span>Candidate (CV)</span><span>Score</span>'
                '<span>Classification</span><span>Status</span></div>')
        for row in visible:
            document_id = row["CV ID"]
            state = "selected" if row is active else "candidate"
            with st.container(key=f"ats_{state}_row_{document_id}"):
                name, data = st.columns([2.1, 3], vertical_alignment="center")
                name.button(
                    _literal_markdown(row["Filename"]), key=f"inspect_cv_{document_id}",
                    width="stretch",
                    on_click=_set_state, args=(selection_key, document_id),
                    icon=":material/check_box:" if row is active
                    else ":material/check_box_outline_blank:",
                    help=row["Candidate name"] or row["Filename"],
                )
                classification = row["Classification"]
                color = CLASSIFICATIONS[classification][0] if classification else "gray"
                score = _pill(row["Score"], color) if row["Score"] is not None else "—"
                badge = _pill(classification, color) if classification else "—"
                data.html(
                    f'<div class="ats-candidate-data"><span data-label="Score">{score}</span>'
                    f'<span data-label="Classification">{badge}</span>'
                    f'<span data-label="Status">{_status(row["Status"])}</span></div>'
                )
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
    with detail, st.container(border=True, key="ats_result_detail"):
        document_id = active["CV ID"]
        item = next(item for item in items if item["CV"] == document_id)
        _result_detail(ats, active, item, snapshots.get(document_id))


def _set_state(key, value):
    st.session_state[key] = value


def _dataframe(rows, **kwargs):
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", **kwargs)


def _result_detail(ats, row, item, score):
    document_id = row["CV ID"]
    title, stats = st.columns([3, 4], vertical_alignment="center")
    title.html(f'<h3 class="ats-cv-title">{escape(row["Filename"])}</h3>')
    score_label = f"{row['Score']} / 100" if score is not None else "—"
    classification = row["Classification"]
    badge = _pill(classification, CLASSIFICATIONS[classification][0]) if classification else "—"
    stats.html(
        '<dl class="ats-cv-stats">'
        f'<div><dt>Score</dt><dd><strong>{score_label}</strong></dd></div>'
        f'<div><dt>Classification</dt><dd>{badge}</dd></div>'
        f'<div><dt>Status</dt><dd>{_status(row["Status"])}</dd></div></dl>'
    )
    match, extracted, original = st.tabs(
        ["Match Details", "Extracted Info", "Original CV"],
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
            else:
                _matches(ats, score)
    if extracted.open:
        with extracted:
            profiles = ats.profiles.list(document_id=document_id)
            if profiles:
                st.json(ats.profiles.effective(profiles[0]), expanded=1)
            else:
                st.info("No extracted profile is available yet.")
    if original.open:
        with original:
            _original_cv(ats, document_id)


def _matches(ats, score):
    config = ats.criteria.get(score.configuration_id)
    if score.review_weight:
        st.caption(f"{score.review_weight} unresolved points · JD version {config.version}")
    descriptions = {criterion.id: criterion.description for criterion in config.criteria}
    rows = []
    for finding in score.criterion_breakdown:
        evidence = []
        for quote in finding["evidence"]:
            reference = (f'CV page {quote["page_number"]}' if quote.get("page_number")
                         else quote.get("source_reference"))
            evidence.append(f'{quote["source_excerpt"]} ({reference})' if reference
                            else quote["source_excerpt"])
        rows.append({
            "JD Requirement (Weight)": (
                f'{_literal_markdown(finding["name"])} ({finding["weight"]}%)'
            ),
            "Match": EVIDENCE_LABELS.get(finding["evidence_status"], "Unresolved"),
            "Points": f'{finding["documented_points"]}/{finding["weight"]}',
            "Evidence (from CV)": "\n\n".join(map(_literal_markdown, evidence)) or "—",
            "Requirement description": _literal_markdown(
                descriptions.get(finding["criterion_id"], "")
            ),
        })
    if rows:
        st.table(rows, border="horizontal", hide_index=True, hide_header=False)


def _original_cv(ats, document_id):
    from job_hire_ai.ui import preview_cv

    try:
        filename, data, kind = ats.documents.download(document_id)
        mime = ("application/pdf" if kind == "pdf"
                else "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        st.download_button("Download original CV", data, filename, mime=mime, on_click="ignore")
        preview_cv(data, kind, document_id)
    except (ATSError, OSError) as exc:
        st.error(f"Could not open the original CV. {exc}")
