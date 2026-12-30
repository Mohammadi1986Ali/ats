import json
from datetime import timedelta
from html import escape
from pathlib import Path

import streamlit as st

from job_hire_ai.ai.provider import ProviderError
from job_hire_ai.ai_ui import _literal
from job_hire_ai.cv_summary import cv_diagnostic_notes, cv_summary_warnings
from job_hire_ai.dashboard_view import stage_details
from job_hire_ai.services.criteria_service import criterion_input, description_hash

MONITOR_PAGE_SIZE = 15
MONITOR_COLUMNS = [3, 2, 1.3, 1.05, 1.6]
MONITOR_STATUS_COLORS = {
    "Complete": "green", "Running": "blue", "Queued": "gray",
    "Waiting": "amber", "Failed": "alert",
}


def open_pipeline_monitor(job_id, document_id):
    st.session_state.navigation = "Troubleshooting"
    st.session_state.troubleshooting_tab = "Pipeline Monitor"
    st.session_state.pipeline_monitor_target = (job_id, document_id)
    st.rerun()


@st.fragment(run_every=timedelta(seconds=4))
def pipeline_monitor(ats):
    vacancies = {job.id: job.title for job in ats.vacancies.list()}
    st.session_state.setdefault("pipeline_monitor_only_messages", True)
    with st.container(key="ats_trouble_monitor_controls"):
        job_column, filter_column = st.columns([2, 1], vertical_alignment="bottom")
        job_id = job_column.selectbox(
            "Job", [None, *vacancies], format_func=lambda value: vacancies.get(value, "All jobs"),
            key="pipeline_monitor_job", on_change=_clear_monitor_cv, placeholder="All jobs",
        )
        only_messages = filter_column.checkbox(
            "Only rows with details", key="pipeline_monitor_only_messages",
            on_change=_monitor_page, args=(1,),
        )
        _, items = ats.pipeline.overview(job_id)
        target = st.session_state.get("pipeline_monitor_cv")
        if target is not None:
            items = [item for item in items if item["CV"] == target]
            if items:
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.caption(f"Showing stages for {_literal(items[0]['Filename'])}")
                    if st.button("Show all CVs", key="pipeline_clear_cv"):
                        _clear_monitor_cv()
                        st.rerun()
            if not items:
                st.info("This CV is no longer available in the pipeline.")
                return
        if not items:
            st.info("Pipeline activity will appear after you upload CVs.")
            return
    rows = [
        ((item["CV"], index), {"Job": item["Job"], "CV": item["Filename"], **stage})
        for item in items
        for index, stage in enumerate(stage_details(item))
        if not only_messages or stage["Details"]
    ]
    if not rows:
        st.info("No stage messages. Uncheck the filter to see every stage.")
        return
    total_pages = (len(rows) + MONITOR_PAGE_SIZE - 1) // MONITOR_PAGE_SIZE
    page = min(st.session_state.get("pipeline_monitor_page", 1), total_pages)
    start = (page - 1) * MONITOR_PAGE_SIZE
    with st.container(border=True, key="ats_pipeline_monitor_table"):
        with st.container(key="ats_pipeline_monitor_header"):
            for column, label in zip(
                st.columns(MONITOR_COLUMNS),
                ("CV / Job", "Stage", "Status", "Attempts", "Details"), strict=True,
            ):
                column.markdown(f"**{label}**")
        for (cv_id, index), row in rows[start:start + MONITOR_PAGE_SIZE]:
            with st.container(key=f"ats_pipeline_monitor_row_{cv_id}_{index}"):
                cv, stage, status, attempts, action = st.columns(
                    MONITOR_COLUMNS, vertical_alignment="center",
                )
                cv.html(
                    f'<div class="ats-monitor-primary">{escape(row["CV"])}</div>'
                    f'<div class="ats-monitor-meta">{escape(row["Job"])}</div>'
                )
                stage.markdown(row["Stage"])
                state = row["Status"]
                color = MONITOR_STATUS_COLORS.get(state, "gray")
                status.html(f'<span class="ats-job-status ats-{color}">{escape(state)}</span>')
                count = row["Attempts"]
                label = "attempt" if count == 1 else "attempts"
                attempts.html(
                    f'<span class="ats-monitor-attempts">{count}'
                    f'<span class="ats-monitor-attempts-label"> {label}</span></span>'
                    if count is not None
                    else '<span class="ats-monitor-attempts" aria-label="Not recorded">—</span>'
                )
                if row["Details"] and action.button(
                    "View details", key=f"pipeline_view_details_{cv_id}_{index}",
                    type="tertiary", help=f"View details: {row['Stage']} for {row['CV']}",
                ):
                    st.session_state.pipeline_monitor_dialog = row
                    st.rerun()
    end = min(start + MONITOR_PAGE_SIZE, len(rows))
    with st.container(
        key="ats_monitor_pagination", horizontal=True,
        horizontal_alignment="distribute", vertical_alignment="center",
    ):
        st.caption(f"Showing {start + 1}–{end} of {len(rows)} stages", width="content")
        if total_pages > 1:
            with st.container(horizontal=True, vertical_alignment="center", width="content",
                              wrap=False):
                st.button("Previous", key="pipeline_previous_page", disabled=page == 1,
                          on_click=_monitor_page, args=(page - 1,))
                st.caption(f"{page} of {total_pages}", width="content", wrap=False)
                st.button("Next", key="pipeline_next_page", disabled=page == total_pages,
                          on_click=_monitor_page, args=(page + 1,))


def _monitor_page(page):
    st.session_state.pipeline_monitor_page = page


def _clear_monitor_cv():
    st.session_state.pop("pipeline_monitor_cv", None)
    _monitor_page(1)


@st.dialog("Stage details")
def _show_pipeline_details(row):
    st.markdown(f"**{_literal(row['CV'])} · {_literal(row['Stage'])}**")
    attempts = row["Attempts"] if row["Attempts"] is not None else "Not recorded"
    st.caption(f"{_literal(row['Job'])} · {row['Status']} · Attempts: {attempts}")
    st.html(
        '<div style="white-space:pre-wrap;overflow-wrap:anywhere">'
        f'{escape(row["Details"])}</div>'
    )


def model_connection(ats):
    with st.container(key="ats_trouble_card_connection"):
        st.subheader("Ollama connection")
        st.html(
            '<div class="ats-trouble-model"><span>Active model</span>'
            '<span class="ats-job-status ats-gray">'
            f'{escape(ats.ollama_settings.model)}</span></div>'
        )
        with st.container(horizontal=True, vertical_alignment="center"):
            check = st.button("Check Ollama connection", key="check_ollama_connection",
                              type="primary", icon=":material/sync:")
            test = st.button("Test Model", icon=":material/science:")
        if check:
            status = ats.provider.check()
            (st.success if status.available else st.warning)(status.message)
        if test:
            try:
                latency = ats.provider.test_model()
            except ProviderError as exc:
                st.error(str(exc))
            else:
                st.success(f"Ollama returned valid structured output in {latency:,} ms.")


def troubleshooting_logs(ats):
    jobs_by_id = {job.id: job for job in ats.vacancies.list()}
    if not jobs_by_id:
        st.info("Job logs will appear after you add a job.")
        return
    with st.container(key="ats_trouble_log_filter"):
        key = "troubleshooting_log_job"
        selected = st.session_state.get(key, st.session_state.get("workspace_job_id"))
        if selected not in jobs_by_id:
            selected = next(iter(jobs_by_id))
        if st.session_state.get(key) != selected:
            st.session_state[key] = selected
        job_id = st.selectbox(
            "Job", list(jobs_by_id), index=None, key=key,
            format_func=lambda value: f"{jobs_by_id[value].title} · Job {value}",
        )
    if job_id is None:
        return
    with st.container(key="ats_log_extraction"):
        st.subheader("Job description extraction")
        runs = ats.job_analysis.runs(job_id)
        if runs:
            _extraction_runs(runs)
        else:
            st.info("No extraction runs recorded for this job yet.")
    panel = st.expander(
        "Scoring history", key="scoring_history_open", on_change="rerun",
    )
    if panel.open:
        with panel:
            _scoring_history(ats, jobs_by_id[job_id])

    cv_panel = st.expander(
        "CV extraction diagnostics", key="cv_extraction_diagnostics_open", on_change="rerun",
    )
    if cv_panel.open:
        with cv_panel:
            _cv_extraction_diagnostics(ats, job_id)


LOG_COLUMNS = [1.5, 1, 3.2, .65]
LOG_STATES = {"RUNNING": ("Running", "blue"), "SUCCEEDED": ("Complete", "green"),
              "FAILED": ("Failed", "alert")}


def _extraction_runs(runs):
    with st.container(border=True, key="ats_log_run_table"):
        with st.container(key="ats_log_run_header"):
            for col, label in zip(st.columns(LOG_COLUMNS),
                                  ("Started (UTC)", "Status", "Message", "Details"), strict=True):
                col.markdown(label)
        for run in runs:
            with st.container(key=f"ats_log_run_row_{run.id}"):
                date, status, message, action = st.columns(LOG_COLUMNS, vertical_alignment="center")
                label, color = LOG_STATES.get(run.status, (run.status, "gray"))
                date.html(f'<div class="ats-log-cell">{run.started_at:%d %b %Y, %H:%M}</div>')
                status.html(f'<span class="ats-job-status ats-{color}">{escape(label)}</span>')
                detail = run.error_summary or {
                    "SUCCEEDED": "Extraction completed", "RUNNING": "Extraction in progress",
                    "FAILED": "Extraction failed. No error message recorded.",
                }.get(run.status, "No message recorded.")
                message.html(f'<div class="ats-log-cell ats-log-message">{escape(detail)}</div>')
                if action.button("View details", key=f"log_view_details_{run.id}", type="tertiary",
                                 help="View extraction run details"):
                    _show_log_run(run, label, detail)
    st.caption(f"Showing {len(runs)} recent extraction runs")


@st.dialog("Extraction details")
def _show_log_run(run, state, detail):
    st.caption(f"{run.started_at:%d %b %Y, %H:%M} UTC · {state}")
    st.html(f'<div class="ats-log-cell" style="white-space:pre-wrap">{escape(detail)}</div>')
    st.caption(f"Model: {_literal(run.model_name)} · Prompt: {_literal(run.prompt_version)}")
    duration = f"{run.duration_ms} ms" if run.duration_ms is not None else "Not recorded"
    st.caption(f"Run {run.id} · Duration: {duration}")


def _cv_extraction_diagnostics(ats, job_id):
    _, items = ats.pipeline.overview(job_id)
    cvs = {item["CV"]: item["Filename"] for item in items}
    if not cvs:
        st.info("No CVs have been uploaded for this job.")
        return
    document_id = st.selectbox(
        "CV", list(cvs), index=None, key=f"diagnostic_cv_{job_id}",
        format_func=lambda value: f"{cvs[value]} · CV {value}",
    )
    if document_id is None:
        return
    profiles = ats.profiles.list(document_id=document_id)
    if not profiles:
        st.info("No extraction record is available for this CV yet.")
        return
    profile = profiles[0]
    if len(profiles) > 1:
        history = {p.extraction_version: p for p in profiles}
        version = st.selectbox(
            "Extraction version", list(history), key=f"diagnostic_version_{document_id}",
            format_func=lambda value: f"Version {value}" + (
                " (latest)" if value == profiles[0].extraction_version else ""
            ),
        )
        profile = history[version]
    payload = ats.profiles.effective(profile)
    warnings = cv_summary_warnings(payload, profile.warnings or ())
    color = "amber" if warnings else "green"
    status = "Extraction notes" if warnings else "No warnings"
    notes = "".join(f"<p>{escape(note)}</p>" for note in cv_diagnostic_notes(warnings))
    st.html(f'<div class="ats-log-notes"><span class="ats-job-status ats-{color}">'
            f'{status}</span>{notes}</div>')
    if warnings and st.toggle("Show diagnostic messages", key=f"diagnostic_cv_raw_{document_id}"):
        st.text("\n".join(warnings))


def _version_status(configuration, current_hash):
    if configuration.status == "DRAFT":
        return "Draft (not in use)"
    if configuration.status == "APPROVED" and configuration.job_description_hash == current_hash:
        return "In use"
    return "Past version"


def _criterion_changes(before, after):
    changes = []
    if before.requirement_type != after.requirement_type:
        changes.append(f"{before.requirement_type.title()} → {after.requirement_type.title()}")
    if before.weight != after.weight:
        old_weight = "not set" if before.weight is None else f"{before.weight}%"
        new_weight = "not set" if after.weight is None else f"{after.weight}%"
        changes.append(f"weight {old_weight} → {new_weight}")
    if before.source_excerpt != after.source_excerpt:
        changes.append("quote changed")
    if before.description != after.description or before.category != after.category:
        changes.append("details changed")
    return changes


def _version_changes(configuration, previous):
    if previous is None:
        return []
    old = {row.name.casefold(): row for row in previous.criteria}
    new = {row.name.casefold(): row for row in configuration.criteria}
    changes = []
    if configuration.job_description_hash != previous.job_description_hash:
        changes.append("Job description changed.")
    for key, row in new.items():
        if key not in old:
            changes.append(f"{row.name}: added as {row.requirement_type.lower()}.")
        elif edits := _criterion_changes(old[key], row):
            changes.append(f"{row.name}: {', '.join(edits)}.")
    for key, row in old.items():
        if key not in new:
            changes.append(f"{row.name}: removed.")
    return changes


def _scoring_history(ats, job):
    history = {version.version: version for version in ats.criteria.history(job.id)}
    if not history:
        st.caption("No saved scoring versions for this job yet.")
        return
    current_hash = description_hash(job.description)
    version = st.selectbox(
        "Scoring version", list(history),
        format_func=lambda value: (
            f"Version {value} · {_version_status(history[value], current_hash)}"
        ),
        key=f"log_version_{job.id}",
    )
    configuration = history[version]
    state = _version_status(configuration, current_hash)
    color = "green" if state == "In use" else "gray"
    st.html(f'<span class="ats-job-status ats-{color}">{escape(state)}</span>')
    name = configuration.approved_by
    reviewer = {
        "SYSTEM_DEFAULT_NOT_HR": "System defaults (not reviewed)",
        "USER_ENTERED_JD_WEIGHTS": "Manually entered weights",
    }.get(name, f"Approved by {name}" if name else "Reviewer not recorded")
    if configuration.approved_at:
        date = configuration.approved_at.strftime("%d %b %Y, %H:%M UTC")
        st.caption(f"Activated {date} · {_literal(reviewer)}")
    else:
        date = configuration.created_at.strftime("%d %b %Y, %H:%M UTC")
        st.caption(f"Created {date} · Not approved")

    previous = next(
        (saved for number, saved in history.items() if number < version and saved.approved_at),
        None,
    )
    if previous:
        st.markdown(f"**Changes from version {previous.version}**")
        if changes := _version_changes(configuration, previous):
            st.markdown("\n".join(f"- {_literal(change)}" for change in changes))
        else:
            st.caption("No changes to the job description or scoring criteria.")
    else:
        st.caption("No earlier approved version to compare.")
    if configuration.criteria:
        rows = "".join(
            f'<tr><td>{escape(row.name)}</td><td>{escape(row.requirement_type.title())}</td>'
            f'<td>{row.weight if row.weight is not None else "—"}</td></tr>'
            for row in configuration.criteria
        )
        st.html('<div class="ats-log-history-table"><table><thead><tr><th>Requirement</th>'
                '<th>Priority</th><th>Weight (%)</th></tr></thead>'
                f'<tbody>{rows}</tbody></table></div>')
    else:
        st.caption("No criteria in this version.")

    with st.expander("Job description at the time"):
        st.text(configuration.job_description_snapshot)
    st.download_button(
        "Download technical details",
        data=_scoring_details_json(configuration),
        file_name=f"job-{job.id}-scoring-v{version}.json",
        mime="application/json",
        icon=":material/download:",
        help="Technical records for this scoring version only. No CVs are included.",
        on_click="ignore",
        key=f"download_scoring_details_{job.id}_{version}",
    )


def _scoring_details_json(configuration):
    return json.dumps({
        "job_id": configuration.vacancy_id,
        "scoring_version": configuration.version,
        "status": configuration.status,
        "job_description_fingerprint": configuration.job_description_hash,
        "criteria": [
            {
                **criterion_input(row).model_dump(mode="json"),
                "origin": row.created_by,
                "evidence_status": row.evidence_status,
            }
            for row in configuration.criteria
        ],
    }, indent=2, ensure_ascii=False).encode("utf-8")


def troubleshooting_workspace(ats):
    if target := st.session_state.pop("pipeline_monitor_target", None):
        st.session_state.pipeline_monitor_job, st.session_state.pipeline_monitor_cv = target
        st.session_state.pipeline_monitor_only_messages = False
        _monitor_page(1)
    st.html(Path(__file__).with_name("troubleshooting_theme.css"))
    with st.container(key="ats_trouble_workspace"):
        _troubleshooting_tabs(ats, target)


def _troubleshooting_tabs(ats, target):
    st.title("Troubleshooting")
    if st.session_state.get("troubleshooting_tab") == "CV Analysis":
        st.session_state.troubleshooting_tab = "Logs"
    connection, monitor, logs = st.tabs(
        ["Model connection", "Pipeline Monitor", "Logs"],
        key="troubleshooting_tab", on_change="rerun",
    )
    if connection.open:
        with connection:
            model_connection(ats)
    if monitor.open:
        with monitor, st.container(key="ats_pipeline_monitor_workspace"):
            pipeline_monitor(ats)
        if row := st.session_state.pop("pipeline_monitor_dialog", None):
            _show_pipeline_details(row)
    if logs.open:
        with logs:
            troubleshooting_logs(ats)
    if target:
        st.html(
            """<script>requestAnimationFrame(() => requestAnimationFrame(() => {
                document.querySelector('[data-testid="stMain"]')?.scrollTo(0, 0);
                window.scrollTo(0, 0);
            }));</script>""",
            unsafe_allow_javascript=True,
        )
