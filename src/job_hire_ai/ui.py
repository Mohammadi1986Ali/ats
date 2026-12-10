import io

import pandas as pd
import pymupdf
import streamlit as st
from docx import Document
from pydantic import ValidationError

from job_hire_ai.ai_ui import render_ai_requirements
from job_hire_ai.dashboard_ui import dashboard as dashboard
from job_hire_ai.dashboard_ui import open_job_page
from job_hire_ai.errors import ATSError
from job_hire_ai.schemas import VacancyInput
from job_hire_ai.services.document_service import MAX_UPLOAD_BATCH


def vacancy_label(v):
    return f"{v.id} · {v.title} ({v.status})"


def notify(message):
    st.session_state.notice = message
    st.rerun()


def vacancy_fields(prefix, vacancy=None):
    title = st.text_input("Job title *", value=vacancy.title if vacancy else "", key=f"{prefix}_t")
    department = st.text_input(
        "Department (optional)",
        value=(vacancy.department or "") if vacancy else "",
        key=f"{prefix}_d",
    )
    description = st.text_area(
        "Job description *",
        value=vacancy.description if vacancy else "",
        height=180,
        key=f"{prefix}_desc",
    )
    upload = st.file_uploader(
        "Upload a job description (replaces the text above)",
        type=["pdf", "docx", "txt"], key=f"{prefix}_jd_file",
    )
    return title, department, description, upload


def uploaded_description(ats, description, upload):
    if upload is None:
        return description
    data = upload.getvalue()
    if not data or len(data) > ats.storage.max_bytes:
        raise ATSError("The job description file is empty or exceeds the file size limit.")
    if upload.name.lower().endswith(".txt"):
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ATSError("Save the job description as UTF-8 text.") from exc
    source = ats.pipeline.extractor.extract(upload.name, data)
    return "\n".join(segment.text for segment in source.segments)


def validated_vacancy(title, department, description, default_weights=True, rules=""):
    try:
        return VacancyInput(
            title=title,
            department=department or None,
            description=description,
            weighting_mode="DEFAULT" if default_weights else "MANUAL",
            weighting_rules="" if default_weights else rules.strip(),
        )
    except ValidationError:
        raise ATSError(
            "Enter a title (1–200 characters) and a description (1–100,000 characters)."
        ) from None


def _configure_jd_weighting(ats, vacancy_id, *, reextract=True):
    """Analyze the saved JD and apply the weighting choice made on the JD form."""
    vacancy = next(v for v in ats.vacancies.list() if v.id == vacancy_id)
    history = ats.criteria.history(vacancy_id)
    existing = next((c for c in history if c.status == "DRAFT"), None)
    with st.spinner("Preparing JD requirements and applying weights…"):
        if not reextract and existing and existing.job_description_snapshot == vacancy.description:
            draft_id = existing.id
        elif not reextract and any(
            c.status == "APPROVED" and c.job_description_snapshot == vacancy.description
            for c in history
        ) and existing is None:
            draft_id = ats.criteria.create_draft(vacancy_id)
        else:
            draft_id = ats.job_analysis.analyze(vacancy_id, replace_draft=bool(existing))
        ats.criteria.activate_entered_weights(
            draft_id, mode=vacancy.weighting_mode, rules=vacancy.weighting_rules,
        )


def _weighting_fields(prefix, vacancy=None):
    default = st.checkbox(
        "Use default weighting (based on model-extracted JD requirements)",
        value=vacancy.weighting_mode == "DEFAULT" if vacancy else True,
        key=f"{prefix}_default_weights",
    )
    rules = st.text_area(
        "Manual criteria weights (only when default is unchecked)",
        value=vacancy.weighting_rules if vacancy else "",
        placeholder="Java = 40\nSpring Boot = 35\nKafka = 25",
        key=f"{prefix}_weight_rules",
        help="One model-extracted criterion name = integer weight per line; total 100%.",
    )
    return default, rules


def jobs(ats):
    st.title("Jobs")
    with st.expander(
        "Create vacancy",
        expanded=st.session_state.get("show_create_vacancy", False) or not ats.vacancies.list(),
    ):
        with st.form("create_vacancy", clear_on_submit=True):
            title, department, description, jd_upload = vacancy_fields("new")
            default, rules = _weighting_fields("new")
            submitted = st.form_submit_button("Create vacancy", type="primary")
        if submitted:
            try:
                if not default:
                    from job_hire_ai.services.criteria_service import parse_manual_weights

                    parse_manual_weights(rules)
                description = uploaded_description(ats, description, jd_upload)
                vacancy = ats.vacancies.create(
                    validated_vacancy(title, department, description, default, rules)
                )
                st.session_state.pop("show_create_vacancy", None)
                st.session_state.workspace_job_id = vacancy.id
                try:
                    _configure_jd_weighting(ats, vacancy.id)
                except ATSError as exc:
                    st.warning(
                        f"Job saved, but JD criteria could not be activated: {exc}. "
                        "Use the retry control below after reviewing the draft."
                    )
                else:
                    notify("Job created with JD-time weighting configuration.")
            except ATSError as exc:
                st.error(str(exc))
    status = st.selectbox("Status filter", ["All", "Active", "Archived"], key="job_status_filter")
    vacancies = ats.vacancies.list(None if status == "All" else status)
    if not vacancies:
        st.info("No vacancies match this filter.")
        return
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "ID": v.id,
                    "Title": v.title,
                    "Department": v.department,
                    "Status": v.status,
                    "Created": v.created_at,
                    "Updated": v.updated_at,
                }
                for v in vacancies
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    requested = st.session_state.get("workspace_job_id")
    initial = next((index for index, v in enumerate(vacancies) if v.id == requested), 0)
    vacancy = st.selectbox(
        "View / edit vacancy",
        vacancies,
        format_func=vacancy_label,
        index=initial,
        key=f"selected_job_{status}_{requested}",
    )
    st.session_state.workspace_job_id = vacancy.id
    st.subheader(vacancy.title)
    st.text(vacancy.description)
    st.caption(f"Status: {vacancy.status} · ID: {vacancy.id}")
    with st.form(f"edit_{vacancy.id}"):
        title, department, description, jd_upload = vacancy_fields(f"edit_{vacancy.id}", vacancy)
        default, rules = _weighting_fields(f"edit_{vacancy.id}", vacancy)
        saved = st.form_submit_button("Save changes", type="primary")
    if saved:
        try:
            if not default:
                from job_hire_ai.services.criteria_service import parse_manual_weights

                parse_manual_weights(rules)
            description = uploaded_description(ats, description, jd_upload)
            values = validated_vacancy(title, department, description, default, rules)
            changed = (
                description != vacancy.description
                or values.weighting_mode != vacancy.weighting_mode
                or values.weighting_rules != vacancy.weighting_rules
            )
            ats.vacancies.edit(vacancy.id, values)
            if changed:
                try:
                    _configure_jd_weighting(
                        ats, vacancy.id, reextract=values.description != vacancy.description,
                    )
                except ATSError as exc:
                    st.warning(f"Job saved; JD criteria activation needs attention: {exc}")
                else:
                    notify("JD weighting updated and applied.")
            else:
                notify("Vacancy updated.")
        except ATSError as exc:
            st.error(str(exc))
    target = "Archived" if vacancy.status == "Active" else "Active"
    if st.button("Archive vacancy" if target == "Archived" else "Reactivate vacancy"):
        try:
            ats.vacancies.set_status(vacancy.id, target)
            notify(f"Vacancy is now {target.lower()}. Historical applications are retained.")
        except ATSError as exc:
            st.error(str(exc))
    st.caption(
        "Weighting: "
        + ("System default (not HR-approved)" if vacancy.weighting_mode == "DEFAULT"
           else "Manual weights supplied during JD entry")
    )
    if st.button("Retry JD extraction and apply saved weighting", key=f"retry_jd_{vacancy.id}"):
        try:
            _configure_jd_weighting(ats, vacancy.id)
            notify("Saved JD weights applied.")
        except ATSError as exc:
            st.error(str(exc))
    render_ai_requirements(ats, vacancy)
    _job_settings(ats, vacancy)


def _job_settings(ats, vacancy):
    with st.expander("Score bands"):
        with st.form(f"score_bands_{vacancy.id}"):
            medium = st.number_input("Medium starts at", 1, 99, vacancy.medium_threshold)
            good = st.number_input("Good starts at", 2, 100, vacancy.good_threshold)
            save = st.form_submit_button("Save score bands")
        if save:
            try:
                ats.vacancies.set_score_bands(vacancy.id, good, medium)
                notify("Score bands updated.")
            except ATSError as exc:
                st.error(str(exc))
    with st.expander("Delete this job"):
        confirm = st.checkbox(
            "Permanently delete this job, its CVs, and its analysis records",
            key=f"confirm_job_delete_{vacancy.id}",
        )
        if st.button("Delete job", disabled=not confirm, key=f"delete_job_{vacancy.id}"):
            try:
                ats.deletion.delete_vacancies([vacancy.id])
                st.session_state.pop("workspace_job_id", None)
                notify("Job deleted.")
            except ATSError as exc:
                st.error(str(exc))


def candidates(ats):
    st.title("Candidates")
    vacancies = ats.vacancies.list()
    if not vacancies:
        st.info("Create a vacancy in Jobs before uploading CVs.")
        return
    requested = st.session_state.get("workspace_job_id")
    index = next((i for i, job in enumerate(vacancies) if job.id == requested), 0)
    vacancy = st.selectbox("Job position", vacancies, index=index, format_func=vacancy_label)
    st.session_state.workspace_job_id = vacancy.id
    if vacancy.status == "Active":
        _upload(ats, vacancy)
    else:
        st.info(
            "Archived vacancy: historical applications are available below. Reactivate to upload."
        )
    _applications(ats, vacancy)


def _upload(ats, vacancy):
    st.subheader("Upload CVs")
    st.caption(
        f"PDF or DOCX · up to {MAX_UPLOAD_BATCH} files · "
        f"{ats.storage.max_bytes // 1024**2} MB per file. The worker processes uploaded CVs."
    )
    existing = ats.candidates.list()
    chosen = st.selectbox(
        "Candidate association",
        [None, *existing],
        format_func=lambda c: (
            "Create a separate candidate for each file" if c is None else c.reference
        ),
    )
    st.caption("Select an existing reference only when you know the CVs belong to that applicant.")
    generation = st.session_state.get("upload_generation", 0)
    files = st.file_uploader(
        "Choose CV files",
        type=["pdf", "docx"],
        accept_multiple_files=True,
        key=f"files_{vacancy.id}_{generation}",
    )
    too_many = len(files) > MAX_UPLOAD_BATCH
    if too_many:
        st.error(f"Select at most {MAX_UPLOAD_BATCH} files per batch.")
    if st.button("Upload batch", type="primary", disabled=not files or too_many):
        with st.spinner("Validating and storing CVs…"):
            prepared = [(file.name, file.getvalue()) for file in files]
            results = ats.documents.upload_batch(
                vacancy.id, prepared, chosen.id if chosen else None
            )
        st.session_state[f"upload_results_{vacancy.id}"] = [r.model_dump() for r in results]
        st.session_state.upload_generation = generation + 1
        st.rerun()
    if results := st.session_state.get(f"upload_results_{vacancy.id}"):
        success = sum(r["success"] for r in results)
        st.info(
            f"Submitted: {len(results)} · Uploaded: {success} · Rejected: {len(results) - success}"
        )
        st.dataframe(pd.DataFrame(results), hide_index=True, width="stretch")
        if success:
            st.button("View results", on_click=open_job_page, args=("Dashboard", vacancy.id))


def _applications(ats, vacancy):
    st.subheader("Applications")
    search = st.text_input("Search candidate reference, application ID or filename").strip().lower()
    status = st.selectbox("Application status", ["Uploaded", "Removed", "All"])
    applications = [
        a
        for a in ats.applications.list(vacancy.id)
        if (status == "All" or a.status == status)
        and (
            not search
            or search
            in f"{a.id} {a.candidate.reference} "
            f"{' '.join(d.original_filename for d in a.documents)}".lower()
        )
    ]
    if not applications:
        st.info("No applications match your filters.")
        return
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Application": a.id,
                    "Candidate": a.candidate.reference,
                    "Name": a.candidate.display_name,
                    "Email": a.candidate.email,
                    "Status": a.status,
                    "CVs": len(a.documents),
                    "Created": a.created_at,
                }
                for a in applications
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    application = st.selectbox(
        "View application",
        applications,
        format_func=lambda a: f"Application {a.id} · {a.candidate.reference}",
    )
    for document in application.documents:
        with st.expander(document.original_filename, expanded=len(application.documents) == 1):
            st.caption(f"CV {document.id} · {document.file_type.upper()}")
            if document.text_extraction_status == "Unavailable":
                st.warning("No extractable text. This document may be scanned; OCR is unavailable.")
            if application.status == "Uploaded":
                try:
                    filename, data, kind = ats.documents.download(document.id)
                    mime = (
                        "application/pdf"
                        if kind == "pdf"
                        else (
                            "application/vnd.openxmlformats-officedocument."
                            "wordprocessingml.document"
                        )
                    )
                    st.download_button(
                        "Download original CV",
                        data,
                        filename,
                        mime=mime,
                        key=f"download_{document.id}",
                    )
                    if st.checkbox("Preview CV", key=f"preview_{document.id}"):
                        preview_cv(data, kind, document.id)
                except ATSError as exc:
                    st.error(str(exc))
                if len(application.documents) > 1:
                    confirmed = st.checkbox(
                        "Confirm removal of this CV", key=f"confirm_{document.id}_cv",
                    )
                    if st.button(
                        "Remove this CV", key=f"remove_cv_{document.id}", disabled=not confirmed,
                    ):
                        try:
                            ats.deletion.delete_documents([document.id], vacancy.id)
                            notify("CV removed.")
                        except ATSError as exc:
                            st.error(str(exc))
    if application.status == "Removed" and not application.documents:
        st.caption("Application removed. Its files and document metadata have been deleted.")
        return
    confirmed = st.checkbox(
        "I confirm permanent deletion of all CV files for this application.",
        key=f"confirm_{application.id}",
    )
    if st.button(
        "Remove application" if application.status == "Uploaded" else "Retry file deletion",
        disabled=not confirmed,
    ):
        try:
            ats.applications.remove(application.id)
            notify("Application removed and associated CV files deleted.")
        except ATSError as exc:
            st.error(str(exc))


def preview_cv(data, kind, document_id):
    if kind == "pdf":
        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            number = st.number_input(
                "Preview page",
                min_value=1,
                max_value=pdf.page_count,
                value=1,
                step=1,
                key=f"page_{document_id}",
            )
            page = pdf[int(number) - 1]
            scale = min(1.5, 1400 / max(page.rect.width, page.rect.height, 1))
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            st.image(pixmap.tobytes("png"))
    else:
        st.caption("DOCX text preview. Download the original for full layout and images.")
        document = Document(io.BytesIO(data))
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        table_text = "\n".join(
            " | ".join(cell.text for cell in row.cells)
            for table in document.tables
            for row in table.rows
        )
        st.text((text + "\n" + table_text).strip() or "No text available in this document.")
