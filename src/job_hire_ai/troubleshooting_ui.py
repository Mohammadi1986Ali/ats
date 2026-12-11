from datetime import timedelta

import streamlit as st

from job_hire_ai.ai.provider import ProviderError
from job_hire_ai.dashboard_view import stage_details
from job_hire_ai.services.criteria_service import criterion_input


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
    st.dataframe(
        [
            {"Job": item["Job"], "CV": item["Filename"], **stage}
            for item in items
            for stage in stage_details(item)
        ],
        hide_index=True,
        width="stretch",
    )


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
    history = {configuration.version: configuration for configuration in ats.criteria.history(
        job_id,
    )}
    if history:
        with st.expander("Raw scoring records"):
            version = st.selectbox("Criteria version", list(history), key=f"log_version_{job_id}")
            configuration = history[version]
            st.caption("Job description fingerprint")
            st.code(configuration.job_description_hash, language=None)
            st.dataframe([
                {
                    **criterion_input(row).model_dump(mode="json"),
                    "origin": row.created_by,
                    "evidence_status": row.evidence_status,
                }
                for row in configuration.criteria
            ], hide_index=True, width="stretch")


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
