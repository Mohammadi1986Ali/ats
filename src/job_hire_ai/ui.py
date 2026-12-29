import io
from base64 import b64encode
from collections import defaultdict
from html import escape

import pymupdf
import streamlit as st
from docx import Document
from pydantic import ValidationError

from job_hire_ai.ai.requirement_text import declares_no_requirements
from job_hire_ai.dashboard_ui import (
    CLASSIFICATIONS,
    job_listing_badge,
    job_status_badge,
    open_job_page,
    render_job_details,
)
from job_hire_ai.dashboard_ui import dashboard as dashboard
from job_hire_ai.dashboard_view import candidate_results, processing_state
from job_hire_ai.errors import ATSError, CriteriaSetupBlocked
from job_hire_ai.job_form_ui import clear_form_widgets, form_state, job_criteria_editor
from job_hire_ai.job_search_ui import job_title_search
from job_hire_ai.schemas import VacancyInput
from job_hire_ai.troubleshooting_ui import open_pipeline_monitor


def notify(message):
    st.session_state.notice = message
    st.rerun()


def vacancy_fields(prefix, state):
    title = st.text_input("Job title *", value=state["title"], key=f"{prefix}_t")
    department = st.text_input(
        "Department (optional)",
        value=state["department"],
        key=f"{prefix}_d",
    )
    description = st.text_area(
        "Job description *",
        value=state["description"],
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


JOBS_DIRECTORY_PER_PAGE = 10


def jobs(ats):
    # Keep the list filters while its widgets are hidden on a job's detail page.
    for key in ("job_directory_status", "job_title_search"):
        if key in st.session_state:
            st.session_state[key] = st.session_state[key]
    vacancies = ats.vacancies.list()
    detail_id = st.session_state.get("jobs_detail_id")
    vacancy = next((job for job in vacancies if job.id == detail_id), None)
    if vacancy is not None:
        if st.session_state.get("jobs_editing"):
            _edit_job(ats, vacancy)
        else:
            render_job_details(ats, vacancy, source="Jobs")
        return
    if st.session_state.get("show_create_vacancy"):
        with st.container(key="ats_job_workspace_header"):
            heading, actions = st.columns([3, 2], vertical_alignment="center")
            heading.title("New Job")
            actions.button(
                "All jobs", icon=":material/arrow_back:", key="jobs_back",
                on_click=open_job_page, args=("Jobs",),
            )
        _create_job(ats)
        return

    heading, action = st.columns([4, 1], vertical_alignment="center")
    heading.title("Jobs")
    action.button(
        "New Job", icon=":material/add:", type="primary", width="stretch",
        key="jobs_create", on_click=open_job_page, args=("Jobs",), kwargs={"create": True},
    )
    if not vacancies:
        st.info("No jobs yet. Select New Job to add one.")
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
    filtered = [
        job for job in vacancies
        if (status != "Archived" or job.status == status) and query in job.title.casefold()
    ]
    page_key = "job_directory_page"
    filters_key = "job_directory_filters"
    if st.session_state.get(filters_key) != (status, query):
        st.session_state[filters_key] = (status, query)
        st.session_state[page_key] = 1
    if not filtered:
        st.info("No jobs match your search." if query else "No archived jobs.")
        return
    page_count = (len(filtered) + JOBS_DIRECTORY_PER_PAGE - 1) // JOBS_DIRECTORY_PER_PAGE
    page = max(1, min(st.session_state.get(page_key, 1), page_count))
    st.session_state[page_key] = page
    start = (page - 1) * JOBS_DIRECTORY_PER_PAGE
    visible = filtered[start:start + JOBS_DIRECTORY_PER_PAGE]
    counts = ats.applications.applicant_counts()
    criteria_ready = ats.criteria.current_approved_job_ids(
        job for job in visible if job.status == "Active"
    )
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
                state.html(job_listing_badge(job.status, job.id in criteria_ready))
                count = counts.get(job.id, 0)
                count_label = "applicant" if count == 1 else "applicants"
                applicants.html(
                    f'<span class="job-directory-count" data-label="{count_label}" '
                    f'aria-label="{count} {count_label}">'
                    f'{count:,}</span>'
                )
                with actions, st.container(
                    key=f"ats_job_actions_directory_{'active' if active else 'archived'}_{job.id}",
                    horizontal=True, gap="xxsmall", vertical_alignment="center", wrap=False,
                ):
                    if st.button(
                        "Archive" if active else "Reactivate", key=f"jobs_status_{job.id}",
                        help=f"{'Archive' if active else 'Reactivate'} {job.title}",
                        type="tertiary",
                    ):
                        _set_job_status(ats, job)
                    st.button(
                        "View", key=f"jobs_view_{job.id}", help=f"View {job.title}",
                        on_click=open_job_page, args=("Jobs", job.id), type="tertiary",
                    )
    with st.container(
        key="ats_jobs_pagination", horizontal=True,
        horizontal_alignment="distribute", vertical_alignment="center",
    ):
        st.caption(
            f"Showing {start + 1}–{start + len(visible)} of {len(filtered)} jobs",
            width="content",
        )
        if page_count > 1:
            with st.container(horizontal=True, vertical_alignment="center", width="content",
                              wrap=False):
                st.button("Previous", key="jobs_prev", disabled=page == 1,
                          on_click=_set_applicant_value, args=(page_key, page - 1))
                st.caption(f"{page} of {page_count}", width="content", wrap=False)
                st.button("Next", key="jobs_next", disabled=page == page_count,
                          on_click=_set_applicant_value, args=(page_key, page + 1))


def _create_job(ats):
    _job_form(ats, "new")


def _return_to_job(job_id, *, review_scoring=False):
    source = st.session_state.pop("job_edit_return_page", "Jobs")
    open_job_page(source, job_id)
    st.session_state.dashboard_scroll_to_top = True
    tab = f"ats_job_tabs_{job_id}"
    if review_scoring:
        st.session_state[tab] = "JD Requirements"
    else:
        st.session_state.pop(tab, None)


def _edit_job(ats, vacancy):
    with st.container(key="ats_job_workspace_header"):
        st.title("Edit job")
    _job_form(ats, f"edit_{vacancy.id}", vacancy)


def _job_form(ats, prefix, vacancy=None):
    vacancy_id = vacancy.id if vacancy else None
    state = form_state(ats, prefix, vacancy)
    with st.container(border=True, key="ats_edit_job_form" if vacancy else "create_vacancy"):
        title, department, description, jd_upload = vacancy_fields(prefix, state)
        upload_ok = True
        if jd_upload:
            try:
                description = uploaded_description(ats, description, jd_upload)
            except ATSError as exc:
                st.error(str(exc))
                upload_ok = False
        approved = None
        if vacancy:
            approved = next((c for c in ats.criteria.history(vacancy.id)
                             if c.status == "APPROVED"), None)
        reuse = bool(
            vacancy and approved and not ats.criteria.issues(approved, description.strip())
        )
        records = state["rows"]
        criteria, confirmed = None, False
        if reuse:
            st.caption("The job’s approved scoring criteria won’t change.")
        else:
            if vacancy:
                st.info("Confirm criteria for this description before saving. "
                        "The live job isn’t changed until you save.")
            records, criteria, confirmed = job_criteria_editor(
                ats, prefix, description, state, approved,
            )
        with st.container(horizontal=True):
            submit = st.button(
                "Save changes" if vacancy else "Create job", type="primary",
                disabled=not (upload_ok and title.strip() and description.strip()
                              and (reuse or confirmed)),
                key=f"{prefix}_publish",
            )
            draft = st.button("Save draft", disabled=not upload_ok, key=f"{prefix}_save_form")
            cancel = st.button("Cancel", key=f"{prefix}_cancel")
        if draft:
            try:
                ats.vacancies.save_form({
                    **state, "title": title, "department": department, "description": description,
                    "rows": records, "rows_initialized": bool(records) or state.get(
                        "rows_initialized", False,
                    ),
                }, vacancy_id)
            except ATSError as exc:
                st.error(str(exc))
            else:
                st.success("Draft saved. No changes were made to the jobs list.")
        if cancel:
            clear_form_widgets(prefix)
            if vacancy:
                _return_to_job(vacancy.id)
            else:
                open_job_page("Jobs")
            st.rerun()
        if not submit:
            return
        try:
            values = validated_vacancy(
                title, department, description,
                default_weights=vacancy is None or vacancy.weighting_mode != "MANUAL",
                rules=vacancy.weighting_rules if vacancy else "",
            )
            ats.vacancies.publish(
                values, criteria, vacancy_id=vacancy_id,
                expected_description=vacancy.description if vacancy else None,
            )
        except ATSError as exc:
            st.error(str(exc))
            return
        clear_form_widgets(prefix)
        if vacancy:
            st.session_state[f"job_updated_{vacancy.id}"] = True
            _return_to_job(vacancy.id)
        else:
            open_job_page("Jobs")
            st.session_state.job_directory_status = "All"
            st.session_state.job_directory_page = 1
            st.session_state.job_title_search = {"value": ""}
            st.session_state.notice = "Job created. Scoring is ready."
        st.rerun()


def _set_job_status(ats, vacancy):
    target = "Archived" if vacancy.status == "Active" else "Active"
    try:
        ats.vacancies.set_status(vacancy.id, target)
        notify(f"Vacancy is now {target.lower()}. Historical applications are retained.")
    except ATSError as exc:
        st.error(str(exc))


def _job_settings(ats, vacancy, *, source):
    with st.container(border=True, key="ats_job_settings"):
        st.html('<h3 class="ats-jobs-toolbar-title">Job status</h3>')
        active = vacancy.status == "Active"
        st.caption("Archiving stops new CV uploads; existing applications are retained." if active
                   else "Reactivate this job to accept new CVs.")
        if st.button("Archive vacancy" if active else "Reactivate vacancy",
                     icon=":material/archive:" if active else ":material/unarchive:",
                     key=f"settings_job_status_{vacancy.id}"):
            _set_job_status(ats, vacancy)
        st.divider()
        st.html('<h3 class="ats-jobs-toolbar-title">Score bands</h3>')
        with st.form(f"score_bands_{vacancy.id}", border=False):
            left, right = st.columns(2)
            medium = left.number_input("Medium starts at", 1, 99, vacancy.medium_threshold)
            good = right.number_input("Good starts at", 2, 100, vacancy.good_threshold)
            save = st.form_submit_button("Save score bands")
        if save:
            try:
                ats.vacancies.set_score_bands(vacancy.id, good, medium)
                notify("Score bands updated.")
            except ATSError as exc:
                st.error(str(exc))
        st.divider()
        st.html('<h3 class="ats-jobs-toolbar-title">Delete this job</h3>')
        st.caption("Permanently deletes this job, its CVs and analysis records.")
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            confirm = st.checkbox(
                "I confirm permanent deletion", key=f"confirm_job_delete_{vacancy.id}",
            )
            if st.button("Delete job", disabled=not confirm, key=f"delete_job_{vacancy.id}",
                         icon=":material/delete_outline:"):
                try:
                    ats.deletion.delete_vacancies([vacancy.id])
                    st.session_state.pop("workspace_job_id", None)
                    open_job_page(source)
                    notify("Job deleted.")
                except ATSError as exc:
                    st.error(str(exc))


APPLICANTS_PER_PAGE = 10


def _applicant_job_label(job):
    return job.title + (" (Archived)" if job.status == "Archived" else "")


def select_applicant_job(ats):
    vacancies = {job.id: job for job in ats.vacancies.list()}
    if not vacancies:
        st.info("Create a job before uploading CVs.")
        return vacancies, None
    key = "applicant_job_choice"
    target = st.session_state.pop("applicant_job_target", None)
    if target in vacancies:
        st.session_state[key] = target
    elif st.session_state.get(key) not in vacancies and st.session_state.get(key) is not None:
        st.session_state[key] = None
    with st.container(width=480):
        job_id = st.selectbox(
            "Job", [None, *vacancies], key=key, placeholder="All jobs",
            format_func=lambda value: _applicant_job_label(vacancies[value])
            if value is not None else "All jobs",
        )
    if job_id is not None:
        st.session_state.workspace_job_id = job_id
    return vacancies, vacancies.get(job_id)


def candidates(ats, vacancy=None, *, vacancies=None):
    if vacancies is None:
        if vacancy is None:
            vacancies, vacancy = select_applicant_job(ats)
        else:
            vacancies = {vacancy.id: vacancy}
    if not vacancies:
        return
    scope = vacancy.id if vacancy else "all"
    all_applications = ats.applications.list(vacancy.id if vacancy else None)
    if vacancy and vacancy.status == "Archived":
        st.info("This job is archived. You can still view existing applications.")
    _applications(ats, all_applications, scope)


def _set_applicant_value(key, value):
    st.session_state[key] = value


def _close_application_dialog():
    st.session_state.pop("applicant_row_dialog", None)


def _open_application_dialog(action, scope, application_id):
    st.session_state.applicant_row_dialog = (action, scope, application_id)


def _applications(ats, all_applications, scope):
    page_key = f"applicant_list_page_{scope}"
    heading, search_col, status_col = st.columns([1.3, 2, 1], vertical_alignment="center")
    heading.html('<h3 class="ats-jobs-toolbar-title">Applications</h3>')
    if error := st.session_state.pop("application_remove_error", None):
        st.error(error)
    search = search_col.text_input(
        "Search applications", placeholder="Search CVs or jobs…", label_visibility="collapsed",
        key=f"applicant_search_{scope}",
        on_change=_set_applicant_value, args=(page_key, 1),
    ).strip().casefold()
    status = status_col.selectbox(
        "Application status", ["Uploaded", "Removed", "All"],
        key=f"applicant_status_{scope}", label_visibility="collapsed",
        on_change=_set_applicant_value, args=(page_key, 1),
    )
    applications = [
        app for app in all_applications
        if (status == "All" or app.status == status)
        and search in (
            f"{app.id} {app.candidate.reference} {app.candidate.display_name or ''} "
            f"{app.candidate.email or ''} {app.vacancy.title} "
            f"{' '.join(doc.original_filename for doc in app.documents)}"
        ).casefold()
    ]
    if not applications:
        st.info(
            "No applications match these filters." if all_applications else "No CVs uploaded yet."
        )
        return
    page_count = (len(applications) + APPLICANTS_PER_PAGE - 1) // APPLICANTS_PER_PAGE
    page = min(st.session_state.get(page_key, 1), page_count)
    start = (page - 1) * APPLICANTS_PER_PAGE
    visible = applications[start:start + APPLICANTS_PER_PAGE]
    results = _application_cv_results(ats, visible, scope)
    with st.container(border=True, key="ats_applicants_list"):
        with st.container(key="ats_applicants_header"):
            st.html(
                '<div class="ats-application-fields ats-table-heading">'
                '<span>CV filename</span><span>Job position</span><span>CV status</span>'
                '<span>Classification</span><span>Actions</span></div>'
            )
        for app in visible:
            with st.container(key=f"ats_applicant_row_{app.id}"):
                data, action = st.columns([5, 1], vertical_alignment="center")
                data.html(_application_cv_cells(app, results))
                with action:
                    _application_row_actions(ats, app, scope)
    with st.container(
        key="ats_applicants_pagination", horizontal=True,
        horizontal_alignment="distribute", vertical_alignment="center",
    ):
        st.caption(
            f"Showing {start + 1}–{start + len(visible)} of {len(applications)} applications",
            width="content",
        )
        if page_count > 1:
            with st.container(horizontal=True, vertical_alignment="center", width="content",
                              wrap=False):
                st.button("Previous", key=f"applicants_prev_{scope}", disabled=page == 1,
                          on_click=_set_applicant_value, args=(page_key, page - 1))
                st.caption(f"{page} of {page_count}", width="content", wrap=False)
                st.button("Next", key=f"applicants_next_{scope}", disabled=page == page_count,
                          on_click=_set_applicant_value, args=(page_key, page + 1))
    if target := st.session_state.get("applicant_row_dialog"):
        mode, dialog_scope, application_id = target
        selected = next((app for app in visible if app.id == application_id), None)
        if selected is not None and dialog_scope == scope:
            if mode == "view" and selected.status == "Uploaded" and selected.documents:
                _view_application_cv(ats, selected)
            elif mode == "download" and selected.status == "Uploaded" and selected.documents:
                _download_application_cvs(ats, selected)
            elif mode == "reprocess" and selected.status == "Uploaded" and selected.documents:
                _reprocess_application_cv(ats, selected)
            elif mode == "remove" and (selected.status == "Uploaded" or selected.documents):
                _confirm_application_removal(ats, selected)
            else:
                _close_application_dialog()
        else:
            _close_application_dialog()


def _application_cv_results(ats, applications, scope):
    jobs = {app.vacancy.id: app.vacancy for app in applications if app.status == "Uploaded"}
    document_ids = {
        doc.id for app in applications if app.status == "Uploaded" for doc in app.documents
    }
    if not document_ids:
        return {}
    _, items = ats.pipeline.overview(None if scope == "all" else scope)
    by_job = defaultdict(list)
    for item in items:
        if item["CV"] in document_ids:
            by_job[item["Job ID"]].append(item)
    scores = [
        score for score in ats.candidate_scoring.list_for_vacancies(jobs)
        if score.document_id in document_ids
    ]
    reviewed = ats.hr_scores.current_for_evidence_scores(scores)
    by_score_job = defaultdict(list)
    for score in scores:
        by_score_job[score.vacancy_id].append(score)
    ready = ats.criteria.current_approved_job_ids(jobs.values())
    results = {}
    for job_id, job in jobs.items():
        rows, _ = candidate_results(
            job, by_job[job_id], by_score_job[job_id], job_id in ready, reviewed=reviewed,
        )
        results.update((row["CV ID"], row) for row in rows)
    return results


def _application_cv_cells(application, results):
    rows = []
    for doc in application.documents or [None]:
        row = results.get(doc.id, {}) if doc else {}
        classification = row.get("Classification")
        if classification:
            color = CLASSIFICATIONS[classification][0]
            category = f'<span class="ats-job-status ats-{color}">{escape(classification)}</span>'
        else:
            category = '<span class="ats-application-unknown">—</span>'
        if application.status != "Uploaded":
            status = '<span class="ats-job-status ats-gray">Removed</span>'
        elif row:
            status = job_status_badge(row["Status"])
        else:
            status = '<span class="ats-application-unknown">—</span>'
        filename = doc.original_filename if doc else "No CV on file"
        rows.append(
            '<div class="ats-application-fields ats-job-data">'
            f'<div class="job-directory-title">{escape(filename)}</div>'
            f'<div class="job-directory-title">{escape(application.vacancy.title)}</div>'
            f'<div data-label="CV status">{status}</div>'
            f'<div data-label="Classification">{category}</div></div>'
        )
    return "".join(rows)


def _application_row_actions(ats, application, scope):
    application_id = application.id
    documents = application.documents
    with st.container(
        horizontal=True, vertical_alignment="center", gap="xxsmall",
        key=f"ats_application_actions_{application_id}",
    ):
        if application.status == "Uploaded":
            st.button(
                "View CV", key=f"view_application_{application_id}", disabled=not documents,
                help="View CV", type="tertiary",
                on_click=_open_application_dialog, args=("view", scope, application_id),
            )
            if len(documents) == 1:
                _application_cv_download(
                    ats, documents[0], key=f"download_application_{application_id}", icon_only=True,
                )
            else:
                st.button(
                    "Download CV", key=f"download_application_{application_id}",
                    help="Download CV", type="tertiary",
                    disabled=not documents,
                    on_click=_open_application_dialog, args=("download", scope, application_id),
                )
            st.button(
                "Reprocess CV", key=f"reprocess_application_{application_id}",
                help="Reprocess CV", type="tertiary", disabled=not documents,
                on_click=_open_application_dialog, args=("reprocess", scope, application_id),
            )
        if application.status == "Uploaded" or documents:
            label = "Remove application" if application.status == "Uploaded" else "Retry removal"
            st.button(
                label, key=f"remove_application_{application_id}", type="tertiary", help=label,
                on_click=_open_application_dialog, args=("remove", scope, application_id),
            )


def _application_cv_download(ats, document, *, key, icon_only=False):
    label = "Download CV" if icon_only else "Download"
    button_type = "tertiary" if icon_only else "secondary"
    try:
        filename, data, kind = ats.documents.download(document.id)
    except (ATSError, OSError):
        st.button(
            label, key=key, disabled=True, type=button_type,
            help="The CV file is unavailable.",
        )
        return
    st.download_button(
        label, data=data, file_name=filename, mime=_cv_mime(kind),
        key=key, on_click="ignore", type=button_type, help=label if icon_only else None,
    )


def _application_cv_labels(documents):
    names = [doc.original_filename for doc in documents]
    return {
        doc.id: f"{doc.original_filename} (file {i})"
        if names.count(doc.original_filename) > 1 else doc.original_filename
        for i, doc in enumerate(documents, 1)
    }


@st.dialog("View CV", width="large", on_dismiss=_close_application_dialog)
def _view_application_cv(ats, application):
    vacancy = application.vacancy
    st.caption(f"Job: {vacancy.title}")
    document = application.documents[0]
    if len(application.documents) > 1:
        labels = _application_cv_labels(application.documents)
        cv_id = st.selectbox("CV file", list(labels), format_func=labels.__getitem__,
                             key=f"application_preview_choice_{application.id}")
        document = next(doc for doc in application.documents if doc.id == cv_id)
    else:
        st.html(f'<div class="job-directory-title">{escape(document.original_filename)}</div>')
    _, items = ats.pipeline.overview(vacancy.id)
    if item := next((row for row in items if row["CV"] == document.id), None):
        criteria_ready = vacancy.id in ats.criteria.current_approved_job_ids([vacancy])
        has_score = criteria_ready and item.get("SCORING") == "COMPLETED"
        state, stage = processing_state(item, has_score, criteria_ready)
        if stage == "JD requirements need approval":
            st.caption("Scoring is paused until this job’s criteria are approved.")
        elif state == "Failed" and st.button(
            "View processing details", key=f"application_pipeline_{document.id}",
        ):
            _close_application_dialog()
            open_pipeline_monitor(vacancy.id, document.id)
    try:
        _, data, kind = ats.documents.download(document.id)
        preview_cv(data, kind, document.id)
    except (ATSError, OSError, ValueError, pymupdf.FileDataError):
        st.warning("This CV could not be previewed.")


@st.dialog("Download CVs", on_dismiss=_close_application_dialog)
def _download_application_cvs(ats, application):
    st.caption(f"Job: {application.vacancy.title}")
    labels = _application_cv_labels(application.documents)
    cv_id = st.selectbox("CV file", list(labels), format_func=labels.__getitem__,
                         key=f"application_download_choice_{application.id}")
    document = next(doc for doc in application.documents if doc.id == cv_id)
    _application_cv_download(ats, document, key=f"download_cv_dialog_{document.id}")


@st.dialog("Reprocess CV", on_dismiss=_close_application_dialog)
def _reprocess_application_cv(ats, application):
    st.caption(f"Job: {application.vacancy.title}")
    labels = _application_cv_labels(application.documents)
    if len(labels) == 1:
        document_id, = labels
        st.write(labels[document_id])
    else:
        document_id = st.selectbox("CV file", list(labels), format_func=labels.__getitem__,
                                   key=f"reprocess_cv_choice_{application.id}")
    st.caption("Run the CV pipeline again using the original file. Previous analysis is retained.")
    with st.container(horizontal=True):
        if st.button("Cancel", key=f"cancel_reprocess_{application.id}"):
            _close_application_dialog()
            st.rerun()
        if st.button("Reprocess CV", type="primary", key=f"confirm_reprocess_{application.id}"):
            try:
                ats.pipeline.reprocess_document(document_id)
            except ATSError as exc:
                st.error(str(exc))
            else:
                _close_application_dialog()
                notify("CV queued for reprocessing. Follow its progress in CV Pipeline.")


@st.dialog("Remove application", on_dismiss=_close_application_dialog)
def _confirm_application_removal(ats, application):
    st.caption(f"Job: {application.vacancy.title}")
    docs = application.documents
    labels = _application_cv_labels(docs)
    selected = None
    if len(docs) > 1 and application.status == "Uploaded":
        selected = st.selectbox(
            "What do you want to remove?", [None, *labels],
            format_func=lambda value: "Entire application" if value is None else labels[value],
            key=f"application_remove_choice_{application.id}",
        )
    else:
        for name in labels.values():
            st.text(name)
    st.warning(
        "This permanently deletes the selected CV file." if selected is not None
        else "This permanently deletes all CV files for this application."
    )
    with st.container(horizontal=True, vertical_alignment="center"):
        if st.button("Cancel", key=f"cancel_remove_application_{application.id}"):
            _close_application_dialog()
            st.rerun()
        if st.button(
            "Remove CV" if selected is not None else "Remove application",
            key=f"confirm_remove_application_{application.id}",
        ):
            try:
                if selected is not None:
                    ats.deletion.delete_documents([selected], application.vacancy.id)
                else:
                    ats.applications.remove(application.id)
            except ATSError as exc:
                # The service may already have marked the row Removed, so refresh the table.
                _close_application_dialog()
                st.session_state.application_remove_error = str(exc)
                st.rerun()
            _close_application_dialog()
            notify("CV removed." if selected is not None else "Application removed.")


def _set_pdf_preview_page(key, target, total):
    st.session_state[key] = max(1, min(target, total))


def _cv_mime(kind):
    return ("application/pdf" if kind == "pdf"
            else "application/vnd.openxmlformats-officedocument.wordprocessingml.document")


def _preview_download(data, filename, kind, document_id):
    st.download_button(
        "Download CV", data, filename, mime=_cv_mime(kind), on_click="ignore",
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


def _pdf_page_preview(page):
    # Glyph outlines preserve the PDF's typography at any screen size, without
    # relying on installed browser fonts or enlarging a low-resolution bitmap.
    try:
        svg = page.get_svg_image(text_as_path=True)
        if len(svg) <= 8_000_000:
            return svg
    except (RuntimeError, ValueError):
        pass
    # Bound the fallback for complex pages; a data URL avoids Streamlit's
    # automatic 1460px image downsampling while retaining lossless PNG pixels.
    scale = min(4, 3600 / max(page.rect.width, page.rect.height, 1))
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    return "data:image/png;base64," + b64encode(pixmap.tobytes("png")).decode("ascii")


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
            with st.container(border=True, key=f"cv_preview_sheet_{document_id}"):
                st.image(
                    _pdf_page_preview(page), width="stretch", alt=f"CV page {number} of {total}",
                )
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
