"""Job-scoped CV uploads for the existing Upload CVs button."""

import math
from collections import Counter

import streamlit as st

from job_hire_ai.services.document_service import MAX_UPLOAD_BATCH


def open_cv_upload(ats, vacancy):
    key = f"job_cv_upload_result_{vacancy.id}"
    st.session_state.pop(key, None)
    generation_key = f"job_cv_upload_generation_{vacancy.id}"
    st.session_state[generation_key] = st.session_state.get(generation_key, 0) + 1
    _upload_dialog(ats, vacancy, key, generation_key)


@st.dialog("Upload CVs", on_dismiss="rerun")
def _upload_dialog(ats, vacancy, result_key, generation_key):
    st.text(vacancy.title)
    st.caption(f"Up to {MAX_UPLOAD_BATCH} files per upload.")
    generation = st.session_state[generation_key]
    files = st.file_uploader(
        "Choose CV files", type=["pdf", "docx"], accept_multiple_files=True,
        key=f"job_cv_files_{vacancy.id}_{generation}",
        max_upload_size=math.ceil(ats.storage.max_bytes / 1024**2),
    )
    chosen = None
    options = st.expander(
        "Attach to an existing applicant",
        key=f"job_cv_attach_{vacancy.id}_{generation}", on_change="rerun",
    )
    if options.open:
        with options:
            labels = _existing_applicant_labels(ats.applications.list())
            if labels:
                chosen = st.selectbox(
                    "Applicant", list(labels), index=None, format_func=labels.__getitem__,
                    key=f"job_cv_applicant_{vacancy.id}_{generation}",
                    help="Leave blank to create a separate applicant for each CV.",
                )
            else:
                st.caption("No applicants with CVs yet.")
    too_many = len(files) > MAX_UPLOAD_BATCH
    if too_many:
        st.error(f"Choose at most {MAX_UPLOAD_BATCH} files at a time.")
    if results := st.session_state.get(result_key):
        success = sum(result["success"] for result in results)
        if success:
            st.success(f"{success} {'CV' if success == 1 else 'CVs'} uploaded.")
        for result in results:
            if not result["success"]:
                st.text(f"{result['filename']}: {result['message']}")
    upload, done = st.columns(2)
    if upload.button("Add CVs", type="primary", disabled=not files or too_many,
                     key=f"job_cv_submit_{vacancy.id}"):
        with st.spinner("Uploading CVs…"):
            results = ats.documents.upload_batch(
                vacancy.id, [(file.name, file.getvalue()) for file in files], chosen,
            )
        st.session_state[result_key] = [result.model_dump() for result in results]
        st.session_state[generation_key] = generation + 1
        st.rerun(scope="fragment")
    if done.button("Done", key=f"job_cv_done_{vacancy.id}"):
        st.rerun()


def _existing_applicant_labels(applications):
    by_applicant = {}
    for app in applications:
        if app.status == "Uploaded" and app.documents:
            by_applicant.setdefault(app.candidate_id, app)
    names = {
        key: (app.candidate.display_name or "").strip() or app.documents[0].original_filename
        for key, app in by_applicant.items()
    }
    duplicates = Counter(name.casefold() for name in names.values())
    labels = {
        key: (
            f"{name} · {by_applicant[key].vacancy.title}"
            if duplicates[name.casefold()] > 1 else name
        )
        for key, name in names.items()
    }
    duplicate_labels = Counter(label.casefold() for label in labels.values())
    return {
        key: f"{label} · {by_applicant[key].candidate.reference}"
        if duplicate_labels[label.casefold()] > 1 else label
        for key, label in sorted(labels.items(), key=lambda pair: pair[1].casefold())
    }
