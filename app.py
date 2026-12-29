import logging
import os
import subprocess
from html import escape
from importlib.metadata import version
from pathlib import Path

import streamlit as st
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.exc import SQLAlchemyError

from job_hire_ai.ai.settings import MODEL_PROFILES, save_model_profile, selected_model_profile
from job_hire_ai.dashboard_ui import dashboard, open_job_page
from job_hire_ai.errors import ATSError
from job_hire_ai.hr_pipeline_ui import cv_pipeline
from job_hire_ai.hr_review_ui import candidate_review
from job_hire_ai.runtime import Runtime
from job_hire_ai.settings import ROOT, Settings
from job_hire_ai.troubleshooting_ui import troubleshooting_workspace
from job_hire_ai.ui import candidates, jobs, select_applicant_job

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
    with st.container(key="ats_applicants_heading"):
        st.title("Applicants")
    vacancies, job = select_applicant_job(ats)
    if not vacancies:
        return
    scope = job.id if job else "all"
    # Keep filters and selections when the other tab is active.
    for prefix in ("applicant_search", "applicant_status", "result_query_review",
                   "result_filter_review", "ats_cv_radio_review"):
        key = f"{prefix}_{scope}"
        if key in st.session_state:
            st.session_state[key] = st.session_state[key]
    current = st.session_state.get("candidate_workspace_tab")
    if current not in {None, "Applications", "Review CVs"}:
        st.session_state.candidate_workspace_tab = "Applications"
    applications, review = st.tabs(
        ["Applications", "Review CVs"],
        key="candidate_workspace_tab", on_change="rerun",
    )
    if applications.open:
        with applications:
            candidates(ats, job, vacancies=vacancies)
    if review.open:
        with review:
            candidate_review(ats, job, vacancies=vacancies)


def models(ats):
    profiles = list(MODEL_PROFILES)
    default = next(
        (name for name, tag in MODEL_PROFILES.items() if tag == ats.ollama_settings.model), None
    )
    with st.container(border=True, key="ats_settings_models", gap="small"):
        st.html('<h2 class="ats-settings-section-title">AI model</h2>')
        st.html(
            '<div class="ats-settings-current">'
            '<span class="ats-settings-label">Active model</span>'
            f'<span class="ats-job-status ats-green">{escape(ats.ollama_settings.model)}</span>'
            '</div>'
        )
        st.caption("Choose the local model for job-description and CV analysis.")
        choice = st.selectbox(
            "Model profile", profiles, index=profiles.index(default) if default else None,
            format_func=lambda name: f"{name} · {MODEL_PROFILES[name]}",
        )
        descriptions = {
            "Development": "Fastest option for testing and bulk processing.",
            "Evaluation": "Balanced option for fuller CV analysis.",
            "Detailed analysis": "Slower option for detailed analysis; longer CV runs.",
        }
        if choice:
            st.caption(descriptions[choice])
        if st.button(
            "Apply model profile", type="primary", disabled=choice is None or choice == default,
        ):
            try:
                save_model_profile(ats.storage.directory.parent, choice)
            except OSError:
                st.error("Could not save the model profile. Check data directory permissions.")
            else:
                st.rerun()
        st.caption("Changes apply to new analysis runs. Existing CVs are retained.")


def local_settings(ats):
    details = (
        ("Data directory", str(ats.storage.directory.parent)),
        ("Database engine", ats.db.engine.dialect.name),
        ("Maximum CV file size", f"{ats.storage.max_bytes // 1024**2} MB"),
        ("Running local code", app_revision),
    )
    with st.container(border=True, key="ats_settings_installation", gap="xxsmall"):
        st.html('<h2 class="ats-settings-section-title">Installation details</h2>')
        for number, (label, value) in enumerate(details):
            with st.container(key=f"ats_settings_row_{number}", gap="xxsmall"):
                name, detail = st.columns([1, 2], vertical_alignment="center")
                name.text(f"{label}:", width="stretch")
                detail.text(value, width="stretch")
        st.caption("Local prototype · no authentication. Use on a trusted computer.")


def settings_workspace(ats):
    with st.container(key="ats_settings_workspace", gap="small"):
        st.title("Settings")
        installation, model = st.tabs(
            ["Local installation", "Models"],
            key="settings_workspace_tab", on_change="rerun",
        )
        if installation.open:
            with installation:
                local_settings(ats)
        if model.open:
            with model:
                models(ats)


pages = {
    "Dashboard": (dashboard, "dashboard"),
    "Jobs": (jobs, "work_outline"),
    "Applicants": (applicant_workspace, "group"),
    "CV Pipeline": (cv_pipeline, "account_tree"),
    "Settings": (settings_workspace, "settings"),
    "Troubleshooting": (troubleshooting_workspace, "build"),
}
page = st.session_state.get("navigation")
if page not in pages:
    page = "Dashboard"

st.html(Path(__file__).parent / "src" / "job_hire_ai" / "dashboard.css")
st.html(Path(__file__).parent / "src" / "job_hire_ai" / "settings_typography.css")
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
