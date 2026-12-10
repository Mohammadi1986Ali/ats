import logging
import os
import subprocess
from datetime import timedelta
from importlib.metadata import version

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



def candidate_workspace(ats):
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
    st.title("Pipeline Monitor")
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
    st.title("Models")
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
    st.title("Settings")
    st.subheader("Local installation")
    st.text(f"Data directory: {ats.storage.directory.parent}")
    st.text(f"Database engine: {ats.db.engine.dialect.name}")
    st.text(f"Maximum CV file size: {ats.storage.max_bytes // 1024**2} MB")
    st.text(f"Running local code: {app_revision}")
    st.caption("Local prototype · no authentication. Use on a trusted computer.")


pages = {
    "Dashboard": (dashboard, "dashboard"),
    "Jobs": (jobs, "work_outline"),
    "Candidates": (candidate_workspace, "group"),
    "Pipeline Monitor": (pipeline_monitor, "monitoring"),
    "Models": (models, "memory"),
    "Settings": (local_settings, "settings"),
}
page = st.session_state.get("navigation")
if page not in pages:
    page = "Dashboard"

st.html("""
<style>
/* Keep navigation visually aligned with the simple neutral dashboard style. */
[data-testid="stSidebar"]:has(.st-key-ats_navigation) {
    background: #fbfcfd;
    border-right: 1px solid #d7dde5;
}
.st-key-ats_navigation { gap: .25rem; }
.st-key-ats_navigation button {
    justify-content: flex-start;
    border-radius: 8px;
}
.st-key-ats_navigation button[data-testid="stBaseButton-primary"] {
    background: #ffffff;
    border: 1px solid #d7dde5;
    color: inherit;
    font-weight: 600;
}
.st-key-ats_navigation button[data-testid="stBaseButton-primary"]:hover {
    background: #f5f7f9;
    border-color: #c9d0d9;
    color: inherit;
}
</style>
""")
st.sidebar.markdown("### :material/business_center: Job Hire AI ATS")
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
