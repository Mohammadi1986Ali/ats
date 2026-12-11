import json
from datetime import timedelta
from hashlib import sha256
from html import escape

import streamlit as st

from job_hire_ai.ai.provider import ProviderError
from job_hire_ai.ai_ui import _literal
from job_hire_ai.dashboard_view import stage_details
from job_hire_ai.services.criteria_service import criterion_input, description_hash


@st.fragment(run_every=timedelta(seconds=4))
def pipeline_monitor(ats):
    st.subheader("Pipeline Monitor")
    vacancies = {job.id: job.title for job in ats.vacancies.list()}
    job_id = st.selectbox(
        "Job", [None, *vacancies], format_func=lambda value: vacancies.get(value, "All jobs"),
        key="pipeline_monitor_job",
    )
    _, items = ats.pipeline.overview(job_id)
    if not items:
        st.info("Pipeline activity will appear after you upload CVs.")
        return
    rows = {
        (item["CV"], stage["Stage"]): {"Job": item["Job"], "CV": item["Filename"], **stage}
        for item in items
        for stage in stage_details(item)
    }
    identities = tuple(rows)
    # Row positions may change after a live refresh. Store the selected CV and
    # stage, and reset the visual selection only when the row layout changes.
    layout = sha256(repr(identities).encode()).hexdigest()[:16]
    table_key = f"pipeline_monitor_table_{job_id}_{layout}"
    selected = st.session_state.get("pipeline_monitor_stage")
    selected_index = identities.index(selected) if selected in rows else None
    st.caption("Select a row to read its full details below the table.")
    st.dataframe(
        [{**row, "Details": "Available" if row["Details"] else ""} for row in rows.values()],
        hide_index=True,
        width="stretch",
        height=min(350, (len(rows) + 1) * 35 + 3),
        key=table_key,
        selection_mode="single-row",
        selection_default={
            "selection": {
                "rows": [selected_index] if selected_index is not None else [],
                "columns": [],
                "cells": [],
            },
        },
        on_select=lambda: _select_pipeline_row(table_key, identities),
    )
    if selected in rows:
        _show_pipeline_details(rows[selected])


def _select_pipeline_row(table_key, identities):
    positions = st.session_state[table_key]["selection"]["rows"]
    st.session_state.pipeline_monitor_stage = identities[positions[0]] if positions else None


def _show_pipeline_details(row):
    with st.container(border=True, key="ats_pipeline_stage_details"):
        st.markdown(f"**{_literal(row['CV'])} · {_literal(row['Stage'])}**")
        attempts = row["Attempts"] if row["Attempts"] is not None else "Not recorded"
        st.caption(
            f"{_literal(row['Job'])} · {row['Status']} · Attempts: {attempts}"
        )
        if row["Details"]:
            st.html(
                '<div style="white-space:pre-wrap;overflow-wrap:anywhere">'
                f'{escape(row["Details"])}</div>'
            )
        else:
            st.caption("No extra details for this stage.")


def model_connection(ats):
    st.subheader("Model connection")
    st.caption(f"Active model: {ats.ollama_settings.model}")
    st.write("Check whether the app can reach Ollama and use the selected model.")
    if st.button("Check Ollama connection", key="check_ollama_connection"):
        status = ats.provider.check()
        (st.success if status.available else st.warning)(status.message)
    if st.button("Test Model"):
        try:
            latency = ats.provider.test_model()
        except ProviderError as exc:
            st.error(str(exc))
        else:
            st.success(f"Ollama returned valid structured output in {latency:,} ms.")


def troubleshooting_logs(ats):
    st.subheader("Logs")
    jobs_by_id = {job.id: job for job in ats.vacancies.list()}
    if not jobs_by_id:
        st.info("Job logs will appear after you add a job.")
        return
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
    st.caption("Recent job description extraction runs")
    runs = ats.job_analysis.runs(job_id)
    if runs:
        st.dataframe([
            {"Run": run.id, "Started (UTC)": run.started_at, "Status": run.status,
             "Error": run.error_summary, "Model": run.model_name, "Prompt": run.prompt_version}
            for run in runs
        ], hide_index=True, width="stretch")
    else:
        st.info("No extraction runs recorded for this job yet.")
    panel = st.expander(
        "Scoring history", key="scoring_history_open", on_change="rerun",
    )
    if panel.open:
        with panel:
            _scoring_history(ats, jobs_by_id[job_id])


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
    st.badge(state, color="green" if state == "In use" else "gray")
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
        st.dataframe([
            {"Requirement": row.name, "Priority": row.requirement_type.title(),
             "Weight (%)": row.weight}
            for row in configuration.criteria
        ], hide_index=True, width="stretch")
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
    st.title("Troubleshooting")
    connection, monitor, logs = st.tabs(
        ["Model connection", "Pipeline Monitor", "Logs"],
        key="troubleshooting_tab", on_change="rerun",
    )
    if connection.open:
        with connection:
            model_connection(ats)
    if monitor.open:
        with monitor:
            pipeline_monitor(ats)
    if logs.open:
        with logs:
            troubleshooting_logs(ats)
