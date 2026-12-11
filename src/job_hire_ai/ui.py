import io
from html import escape

import pandas as pd
import pymupdf
import streamlit as st
from docx import Document
from pydantic import ValidationError

from job_hire_ai.ai.requirement_text import declares_no_requirements
from job_hire_ai.ai_ui import render_ai_requirements
from job_hire_ai.dashboard_ui import dashboard as dashboard
from job_hire_ai.dashboard_ui import job_status_badge, open_job_page
from job_hire_ai.errors import ATSError, CriteriaSetupBlocked
from job_hire_ai.job_search_ui import job_title_search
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
    if declares_no_requirements(vacancy.description):
        if vacancy.weighting_mode == "MANUAL":
            raise CriteriaSetupBlocked("empty", "Add job requirements before applying weights.")
        return "empty"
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


def _setup_scoring(ats, vacancy_id, *, reextract=True):
    try:
        outcome = _configure_jd_weighting(ats, vacancy_id, reextract=reextract)
        return outcome if outcome == "empty" else "active"
    except CriteriaSetupBlocked as exc:
        return exc.outcome
    except ATSError:
        return "failed"


def _job_feedback(verb, outcome, *, edit_page=False):
    first = f"Job {verb}."
    if outcome == "review":
        link = (
            "[Review the draft](#scoring-criteria)" if edit_page
            else "Open the job to review the draft"
        )
        st.warning(f"{first} {link} before using the new scoring criteria.")
    elif outcome == "empty":
        st.info(f"{first} No scoring criteria found. Add clear requirements to turn on scoring.")
    elif outcome == "failed":
        link = "[Retry extraction](#scoring-criteria)" if edit_page else "Open the job to retry"
        st.warning(f"{first} Criteria extraction couldn’t finish. {link}.")
    elif outcome == "active":
        st.success(f"{first} New scoring criteria are active.")
    else:
        st.success(first)


def _remember_weight_draft(draft_key, field_key):
    st.session_state[draft_key] = st.session_state[field_key]


def _weighting_fields(prefix, vacancy=None):
    automatic = "Automatic (recommended)"
    manual = "Manual"
    mode = st.radio(
        "Scoring weights",
        (automatic, manual),
        index=1 if vacancy and vacancy.weighting_mode == "MANUAL" else 0,
        horizontal=True,
        key=f"{prefix}_weighting_mode",
    )
    if mode == automatic:
        st.caption(
            "The app gives required items more weight than preferred items. "
            "If the JD is unclear, review the draft before scoring."
        )
        return True, ""

    st.caption(
        "Enter one line per extracted job requirement, using its exact name and a whole-number "
        "percentage. The weights must total 100%."
    )
    if vacancy is None:
        st.caption(
            "Not sure of the requirement names? Start with Automatic, then review the extracted "
            "requirements before switching to Manual."
        )
    field_key, draft_key = f"{prefix}_weight_rules", f"{prefix}_weight_draft"
    rules = st.text_area(
        "Requirement weights",
        value=st.session_state.get(draft_key, vacancy.weighting_rules if vacancy else ""),
        key=field_key,
        on_change=_remember_weight_draft,
        args=(draft_key, field_key),
    )
    with st.expander("See a formatting example"):
        st.code("Requirement A = 60\nRequirement B = 40", language="text")
    return False, rules


def jobs(ats):
    # Keep the list filters while its widgets are hidden on a job's detail page.
    for key in ("job_directory_status", "job_title_search"):
        if key in st.session_state:
            st.session_state[key] = st.session_state[key]
    vacancies = ats.vacancies.list()
    detail_id = st.session_state.get("jobs_detail_id")
    vacancy = next((job for job in vacancies if job.id == detail_id), None)
    if st.session_state.get("show_create_vacancy") or vacancy is not None:
        with st.container(key="ats_job_workspace_header"):
            heading, actions = st.columns([3, 2], vertical_alignment="center")
            heading.title("New job" if vacancy is None else "Edit job")
            with actions, st.container(horizontal=True, horizontal_alignment="right", gap="small"):
                st.button(
                    "All jobs", icon=":material/arrow_back:", key="jobs_back",
                    on_click=open_job_page, args=("Jobs",),
                )
                if vacancy is not None:
                    st.button(
                        "View applicants", icon=":material/group:",
                        key=f"jobs_applicants_{vacancy.id}",
                        on_click=open_job_page, args=("Applicants", vacancy.id),
                    )
        if vacancy is None:
            _create_job(ats)
        else:
            _job_details(ats, vacancy)
        return

    if outcome := st.session_state.pop("job_creation_outcome", None):
        _job_feedback("created", outcome)
    heading, action = st.columns([4, 1], vertical_alignment="center")
    heading.title("Jobs")
    action.button(
        "New job", icon=":material/add:", type="primary", width="stretch",
        key="jobs_create", on_click=open_job_page, args=("Jobs",), kwargs={"create": True},
    )
    if not vacancies:
        st.info("No jobs yet. Select New job to add one.")
        return

    archived = sum(job.status == "Archived" for job in vacancies)
    filters, search = st.columns([2, 3], vertical_alignment="center")
    status = filters.segmented_control(
        "Job status", ["All", "Archived"], default="All", key="job_directory_status",
        format_func=lambda value: (
            f"All jobs ({len(vacancies)})" if value == "All" else f"Archived ({archived})"
        ),
        label_visibility="collapsed",
    )
    with search:
        query = job_title_search("job_title_search")
    visible = [
        job for job in vacancies
        if (status != "Archived" or job.status == status) and query in job.title.casefold()
    ]
    if not visible:
        st.info("No jobs match your search." if query else "No archived jobs.")
        return
    counts = ats.applications.applicant_counts()
    layout = [4, 1.25, 1.25, 2.75]
    with st.container(border=True, key="ats_job_directory"):
        with st.container(key="job_directory_header"):
            for column, label in zip(
                st.columns(layout), ("Job title", "Status", "Applicants", "Actions"), strict=True,
            ):
                column.markdown(f"**{label}**")
        for job in visible:
            with st.container(key=f"job_directory_row_{job.id}"):
                title, state, applicants, actions = st.columns(layout, vertical_alignment="center")
                department = f" · {job.department}" if job.department else ""
                title.html(
                    f'<div class="job-directory-title">{escape(job.title)}</div>'
                    f'<div class="job-directory-meta">Job {job.id}{escape(department)}</div>'
                )
                active = job.status == "Active"
                state.html(job_status_badge(job.status))
                count = counts.get(job.id, 0)
                count_label = "applicant" if count == 1 else "applicants"
                applicants.html(
                    f'<span class="job-directory-count" data-label="{count_label}" '
                    f'aria-label="{count} {count_label}">'
                    f'{count:,}</span>'
                )
                toggle, view = actions.columns(2, gap="small")
                if toggle.button(
                    "Archive" if active else "Reactivate", key=f"jobs_status_{job.id}",
                    icon=":material/archive:" if active else ":material/unarchive:",
                    help=f"{'Archive' if active else 'Reactivate'} {job.title}", type="tertiary",
                ):
                    _set_job_status(ats, job)
                view.button(
                    "View", icon=":material/arrow_forward:", key=f"jobs_view_{job.id}",
                    help=f"View {job.title}",
                    on_click=open_job_page, args=("Jobs", job.id), width="stretch",
                )
    st.caption(f"Showing {len(visible):,} of {len(vacancies):,} jobs")


def _create_job(ats):
    with st.container(border=True, key="create_vacancy"):
        title, department, description, jd_upload = vacancy_fields("new")
        default, rules = _weighting_fields("new")
        submitted = st.button("Create vacancy", type="primary")
    if not submitted:
        return
    try:
        if not default:
            from job_hire_ai.services.criteria_service import parse_manual_weights

            parse_manual_weights(rules)
        description = uploaded_description(ats, description, jd_upload)
        vacancy = ats.vacancies.create(
            validated_vacancy(title, department, description, default, rules)
        )
    except ATSError as exc:
        st.error(str(exc))
        return
    st.session_state.pop("new_weight_draft", None)
    outcome = _setup_scoring(ats, vacancy.id)
    st.session_state.job_creation_outcome = outcome
    if outcome == "failed":
        st.session_state[f"criteria_retry_{vacancy.id}"] = True
    # Return to the unfiltered directory so the new active job is visible.
    open_job_page("Jobs")
    st.session_state.job_directory_status = "All"
    st.session_state.job_title_search = {"value": ""}
    st.rerun()


def _job_details(ats, vacancy):
    st.caption(f"{vacancy.status} · Job {vacancy.id}")
    prefix = f"edit_{vacancy.id}"
    feedback_key = f"job_feedback_{vacancy.id}"
    retry_key = f"criteria_retry_{vacancy.id}"
    if st.session_state.pop(f"{prefix}_refresh_fields", False):
        for suffix in ("t", "d", "desc", "jd_file"):
            st.session_state.pop(f"{prefix}_{suffix}", None)
    with st.container(border=True, key="ats_edit_job_form"):
        title, department, description, jd_upload = vacancy_fields(prefix, vacancy)
        default, rules = _weighting_fields(prefix, vacancy)
        saved = st.button("Save changes", type="primary")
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
            st.session_state.pop(f"{prefix}_weight_draft", None)
            outcome = (
                _setup_scoring(ats, vacancy.id, reextract=values.description != vacancy.description)
                if changed else "saved"
            )
            if changed:
                st.session_state[retry_key] = outcome == "failed"
            st.session_state[feedback_key] = outcome
            st.session_state[f"{prefix}_refresh_fields"] = True
            st.rerun()
        except ATSError as exc:
            st.error(str(exc))
    elif outcome := st.session_state.pop(feedback_key, None):
        _job_feedback("updated", outcome, edit_page=True)

    def retry():
        result = _setup_scoring(ats, vacancy.id)
        st.session_state[retry_key] = result == "failed"
        st.session_state[f"criteria_feedback_{vacancy.id}"] = result
        st.rerun()

    render_ai_requirements(
        ats, vacancy, retry=retry, retry_needed=st.session_state.get(retry_key, False),
    )
    if st.button("Archive vacancy" if vacancy.status == "Active" else "Reactivate vacancy"):
        _set_job_status(ats, vacancy)
    _job_settings(ats, vacancy)


def _set_job_status(ats, vacancy):
    target = "Archived" if vacancy.status == "Active" else "Active"
    try:
        ats.vacancies.set_status(vacancy.id, target)
        notify(f"Vacancy is now {target.lower()}. Historical applications are retained.")
    except ATSError as exc:
        st.error(str(exc))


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
                st.session_state.pop("jobs_detail_id", None)
                notify("Job deleted.")
            except ATSError as exc:
                st.error(str(exc))


def candidates(ats):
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
                    if st.checkbox("Preview CV", key=f"preview_{document.id}"):
                        preview_cv(data, kind, document.id, filename=filename)
                    else:
                        _preview_download(data, filename, kind, document.id)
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


def _set_pdf_preview_page(key, target, total):
    st.session_state[key] = max(1, min(target, total))


def _preview_download(data, filename, kind, document_id):
    mime = ("application/pdf" if kind == "pdf"
            else "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    st.download_button(
        "Download CV", data, filename, mime=mime, on_click="ignore",
        key=f"cv_preview_download_{document_id}",
    )


def _pdf_preview_toolbar(document_id, total, data, filename):
    key = f"cv_preview_page_{document_id}"
    number = max(1, min(st.session_state.get(key, 1), total))
    with st.container(
        horizontal=True, gap="small", vertical_alignment="center",
        key=f"cv_preview_toolbar_{document_id}",
    ):
        if filename is not None:
            _preview_download(data, filename, "pdf", document_id)
        st.button(
            "Previous", key=f"{key}_previous",
            disabled=number == 1, on_click=_set_pdf_preview_page, args=(key, number - 1, total),
        )
        st.markdown(f"**{number} of {total}**")
        st.button(
            "Next", key=f"{key}_next",
            disabled=number == total, on_click=_set_pdf_preview_page, args=(key, number + 1, total),
        )
    return number


def preview_cv(data, kind, document_id, *, filename=None):
    if kind == "pdf":
        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            total = pdf.page_count
            if not total:
                if filename is not None:
                    _preview_download(data, filename, "pdf", document_id)
                st.info("This PDF has no pages to preview.")
                return
            number = _pdf_preview_toolbar(document_id, total, data, filename)
            page = pdf[number - 1]
            scale = min(1.5, 1400 / max(page.rect.width, page.rect.height, 1))
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            with st.container(border=True, key=f"cv_preview_sheet_{document_id}"):
                st.image(pixmap.tobytes("png"))
    else:
        if filename is not None:
            _preview_download(data, filename, "docx", document_id)
        with st.container(border=True, key=f"cv_preview_sheet_{document_id}"):
            st.caption("DOCX text preview. Download the original for full layout and images.")
            document = Document(io.BytesIO(data))
            text = "\n".join(paragraph.text for paragraph in document.paragraphs)
            table_text = "\n".join(
                " | ".join(cell.text for cell in row.cells)
                for table in document.tables
                for row in table.rows
            )
            st.text((text + "\n" + table_text).strip() or "No text available in this document.")
