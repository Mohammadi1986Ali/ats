import logging
import os
import subprocess
from datetime import timedelta
from importlib.metadata import version
from pathlib import Path

import streamlit as st
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.exc import SQLAlchemyError

from job_hire_ai.ai.provider import ProviderError
from job_hire_ai.ai.settings import MODEL_PROFILES, save_model_profile, selected_model_profile
from job_hire_ai.cv_ui import cv_analysis_page
from job_hire_ai.dashboard_ui import dashboard, open_job_page
from job_hire_ai.dashboard_view import stage_details
from job_hire_ai.errors import ATSError
from job_hire_ai.hr_review_ui import candidate_review
from job_hire_ai.runtime import Runtime
from job_hire_ai.settings import ROOT, Settings
from job_hire_ai.ui import candidates, jobs

st.set_page_config(page_title="Job Hire AI", page_icon="📁", layout="wide")
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")


@st.cache_data(ttl=60)
def active_code_revision():
    """Show the actual local checkout so an old ATS instance is obvious."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short=8", "HEAD"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=3,
        )
        return result.stdout.strip()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return "unknown"


@st.cache_resource
def runtime(app_version, model_profile):
    return Runtime(Settings())


app_revision = active_code_revision()
settings = Settings()
model_profile = selected_model_profile(settings.directory)
ats = runtime((version("job-hire-ai"), app_revision), model_profile)
try:
    with ats.db.engine.connect() as connection:
        revision = MigrationContext.configure(connection).get_current_revision()
    config = Config(str(ROOT / "alembic.ini"))
    if revision != ScriptDirectory.from_config(config).get_current_head():
        st.error("Initialize/update the database: uv run alembic upgrade head")
        st.stop()
except SQLAlchemyError:
    st.error("The local database could not be opened. Check your data directory permissions.")
    st.stop()

@st.cache_resource
def start_pipeline_worker(app_version):
    """Start once per Streamlit server, not once per browser session or refresh."""
    ats.pipeline.ensure_worker()
    return True


try:
    if os.getenv("ATS_WORKER_STARTED") != "1":
        start_pipeline_worker((version("job-hire-ai"), app_revision))
except ATSError as exc:
    st.warning(str(exc))



def applicant_workspace(ats):
    st.title("Applicants")
    applications, review, analysis = st.tabs(
        ["Applications", "HR Candidate Review", "CV Analysis"],
        key="candidate_workspace_tab", on_change="rerun",
    )
    if applications.open:
        with applications:
            candidates(ats)
    if review.open:
        with review:
            candidate_review(ats)
    if analysis.open:
        with analysis:
            cv_analysis_page(ats)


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


def models(ats):
    st.subheader("Models")
    status = ats.provider.check()
    st.badge(
        "Available" if status.available else "Model unavailable" if status.connected else "Offline",
        color="green" if status.available else "orange" if status.connected else "gray",
    )
    st.caption(status.message)
    profiles = list(MODEL_PROFILES)
    default = next(
        (name for name, tag in MODEL_PROFILES.items() if tag == ats.ollama_settings.model), None
    )
    choice = st.selectbox(
        "Model profile", profiles, index=profiles.index(default) if default else None,
        format_func=lambda name: f"{name} · {MODEL_PROFILES[name]}",
    )
    st.caption(f"Active model: {ats.ollama_settings.model}")
    if st.button("Apply model profile", disabled=choice is None or choice == default):
        try:
            save_model_profile(ats.storage.directory.parent, choice)
        except OSError:
            st.error("Could not save the model profile. Check data directory permissions.")
        else:
            st.rerun()
    if st.button("Test Model"):
        try:
            latency = ats.provider.test_model()
        except ProviderError as exc:
            st.error(str(exc))
        else:
            st.success(f"Ollama returned valid structured output in {latency:,} ms.")


def local_settings(ats):
    st.subheader("Local installation")
    st.text(f"Data directory: {ats.storage.directory.parent}")
    st.text(f"Database engine: {ats.db.engine.dialect.name}")
    st.text(f"Maximum CV file size: {ats.storage.max_bytes // 1024**2} MB")
    st.text(f"Running local code: {app_revision}")
    st.caption("Local prototype · no authentication. Use on a trusted computer.")


def dashboard_workspace(ats):
    dashboard(ats)
    if st.session_state.get("dashboard_job_id") is not None:
        return
    tools = st.expander(
        "Dashboard tools", icon=":material/settings:", key="dashboard_tools", on_change="rerun",
    )
    if tools.open:
        monitor, model, settings = tools.tabs(
            ["Pipeline Monitor", "Models", "Settings"],
            key="dashboard_tools_tab", on_change="rerun",
        )
        if monitor.open:
            with monitor:
                pipeline_monitor(ats)
        if model.open:
            with model:
                models(ats)
        if settings.open:
            with settings:
                local_settings(ats)


pages = {
    "Dashboard": (dashboard_workspace, "dashboard"),
    "Jobs": (jobs, "work_outline"),
    "Applicants": (applicant_workspace, "group"),
}
page = st.session_state.get("navigation")
if page not in pages:
    page = "Dashboard"

st.html(Path(__file__).parent / "src" / "job_hire_ai" / "dashboard.css")
st.sidebar.html(
    '<div class="ats-brand"><span class="ats-brand-mark" aria-hidden="true">J</span>'
    '<span>Job Hire AI</span></div>'
)
with st.sidebar.container(key="ats_navigation"):
    for label, (_, icon) in pages.items():
        st.button(
            label, icon=f":material/{icon}:", width="stretch",
            key=f"nav_{label.lower().replace(' ', '_')}",
            type="primary" if label == page else "tertiary",
            on_click=open_job_page, args=(label,),
        )

if message := st.session_state.pop("notice", None):
    st.success(message)
try:
    render, _ = pages[page]
    render(ats)
except SQLAlchemyError:
    st.error("The database operation failed. Refresh and retry; check local database availability.")
except OSError:
    st.error("File storage is unavailable. Check free space and local directory permissions.")
except ATSError as exc:
    st.error(str(exc))
