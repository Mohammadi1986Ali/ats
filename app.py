import logging
import os
import subprocess
from importlib.metadata import version

import streamlit as st
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.exc import SQLAlchemyError

from job_hire_ai.ai.provider import ProviderError
from job_hire_ai.ai.settings import MODEL_PROFILES, save_model_profile, selected_model_profile
from job_hire_ai.cv_ui import cv_analysis_page
from job_hire_ai.dashboard_ui import pipeline_monitor
from job_hire_ai.errors import ATSError
from job_hire_ai.hr_review_ui import candidate_review
from job_hire_ai.runtime import Runtime
from job_hire_ai.settings import ROOT, Settings
from job_hire_ai.ui import candidates, dashboard, jobs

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



st.sidebar.title("Job Hire AI")
st.sidebar.caption(f"Running local code: {app_revision}")
st.sidebar.caption("Applicant tracking · Job and CV analysis")
page = st.sidebar.radio(
    "Navigation",
    [
        "Dashboard", "Pipeline Monitor", "HR Candidate Review", "Job Management",
        "Candidate Management", "CV Analysis",
    ],
    key="navigation",
)
st.sidebar.caption("Local prototype · no authentication. Use on a trusted computer.")
with st.sidebar.expander("Local model"):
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
            save_model_profile(settings.directory, choice)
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
if message := st.session_state.pop("notice", None):
    st.success(message)
try:
    {
        "Dashboard": dashboard,
        "Pipeline Monitor": pipeline_monitor,
        "HR Candidate Review": candidate_review,
        "Job Management": jobs,
        "Candidate Management": candidates,
        "CV Analysis": cv_analysis_page,
    }[page](ats)
except SQLAlchemyError:
    st.error("The database operation failed. Refresh and retry; check local database availability.")
except OSError:
    st.error("File storage is unavailable. Check free space and local directory permissions.")
except ATSError as exc:
    st.error(str(exc))
