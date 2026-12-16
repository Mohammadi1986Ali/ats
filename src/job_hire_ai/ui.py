import io
from collections import Counter
from html import escape

import pymupdf
import streamlit as st
from docx import Document
from pydantic import ValidationError

from job_hire_ai.ai.requirement_text import declares_no_requirements
from job_hire_ai.dashboard_ui import dashboard as dashboard
from job_hire_ai.dashboard_ui import job_listing_badge, open_job_page, render_job_details
from job_hire_ai.dashboard_view import cv_processing_label, processing_state
from job_hire_ai.errors import ATSError, CriteriaSetupBlocked
from job_hire_ai.job_form_ui import clear_form_widgets, form_state, job_criteria_editor
from job_hire_ai.job_search_ui import job_title_search
from job_hire_ai.schemas import VacancyInput
from job_hire_ai.services.document_service import MAX_UPLOAD_BATCH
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
            with st.expander("Job settings"):
                if st.button("Archive vacancy" if vacancy.status == "Active"
                             else "Reactivate vacancy"):
                    _set_job_status(ats, vacancy)
                _job_settings(ats, vacancy)
        return
    if st.session_state.get("show_create_vacancy"):
        with st.container(key="ats_job_workspace_header"):
            heading, actions = st.columns([3, 2], vertical_alignment="center")
            heading.title("New job")
            actions.button(
                "All jobs", icon=":material/arrow_back:", key="jobs_back",
                on_click=open_job_page, args=("Jobs",),
            )
        _create_job(ats)
        return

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


APPLICANTS_PER_PAGE = 15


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
            "Job", [None, *vacancies], key=key,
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
    active = {job.id: job for job in vacancies.values() if job.status == "Active"}
    if vacancy and vacancy.status == "Archived":
        st.info("This job is archived. You can view existing applications, but not upload CVs.")
    elif active:
        upload = st.expander(
            "Upload CVs", key=f"applicant_upload_{scope}", on_change="rerun",
            expanded=not all_applications,
        )
        if upload.open:
            with upload:
                upload_job = vacancy
                if upload_job is None:
                    upload_job_id = st.selectbox(
                        "Job to upload to", list(active), index=None, key="applicant_upload_job",
                        format_func=lambda value: _applicant_job_label(active[value]),
                    )
                    upload_job = active.get(upload_job_id)
                if upload_job:
                    _upload(ats, upload_job)
    _applications(ats, all_applications, scope)


def _upload(ats, vacancy):
    st.caption(
        f"PDF or DOCX · up to {MAX_UPLOAD_BATCH} files · "
        f"{ats.storage.max_bytes // 1024**2} MB per file"
    )
    chosen = None
    options = st.expander(
        "Attach to an existing applicant", key=f"attach_existing_cv_{vacancy.id}",
        on_change="rerun",
    )
    if options.open:
        with options:
            labels = _existing_applicant_labels(ats.applications.list())
            if labels:
                chosen = st.selectbox(
                    "Applicant", list(labels), index=None, format_func=labels.__getitem__,
                    key=f"attach_candidate_{vacancy.id}",
                    help="Leave blank to create a separate applicant for each CV.",
                )
                if chosen is not None:
                    st.text(f"New CVs will be attached to {labels[chosen]}.")
            else:
                st.caption("No applicants with CVs yet.")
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
    if st.button("Upload CVs", type="primary", disabled=not files or too_many):
        with st.spinner("Validating and storing CVs…"):
            prepared = [(file.name, file.getvalue()) for file in files]
            results = ats.documents.upload_batch(
                vacancy.id, prepared, chosen
            )
        st.session_state[f"upload_results_{vacancy.id}"] = [r.model_dump() for r in results]
        st.session_state.upload_generation = generation + 1
        st.rerun()
    if results := st.session_state.get(f"upload_results_{vacancy.id}"):
        success = sum(r["success"] for r in results)
        if success:
            st.success(f"{success} {'CV' if success == 1 else 'CVs'} uploaded.")
        failed = [r for r in results if not r["success"]]
        if failed:
            label = "file was" if len(failed) == 1 else "files were"
            st.warning(f"{len(failed)} {label} not uploaded.")
            for row in failed:
                st.text(f"{row['filename']}: {row.get('message') or 'Could not upload this file.'}")


def _set_applicant_value(key, value):
    st.session_state[key] = value


def _select_application(key, application_id):
    _set_applicant_value(key, application_id)
    st.session_state.scroll_to_applicant_detail = True


def _open_cv_review(scope, document_id):
    st.session_state[f"hr_review_cv_{scope}"] = document_id
    st.session_state[f"hr_review_search_{scope}"] = ""
    st.session_state.candidate_workspace_tab = "Review CVs"


def _applicant_name(application):
    if name := (application.candidate.display_name or "").strip():
        return name
    if application.documents:
        return application.documents[0].original_filename
    return "Unnamed applicant"


def _existing_applicant_labels(applications):
    by_applicant = {}
    for app in applications:
        if app.status == "Uploaded" and app.documents:
            by_applicant.setdefault(app.candidate_id, app)
    names = {key: _applicant_name(app) for key, app in by_applicant.items()}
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


def _applications(ats, all_applications, scope):
    page_key = f"applicant_list_page_{scope}"
    chosen_key = f"applicant_selected_{scope}"
    heading, search_col, status_col = st.columns([1.3, 2, 1], vertical_alignment="center")
    heading.subheader("Applications")
    search = search_col.text_input(
        "Search applicants", placeholder="Search applicants or CVs…", label_visibility="collapsed",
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
    selected = st.session_state.get(chosen_key)
    application = next((app for app in visible if app.id == selected), visible[0])
    layout = [4, 1.15, 1, 1.25]
    with st.container(border=True, key="ats_applicants_list"):
        with st.container(key="ats_applicants_header"):
            for col, label in zip(
                st.columns(layout), ("Applicant / CV", "Application status", "CVs", "Actions"),
                strict=True,
            ):
                col.markdown(f"**{label}**")
        for app in visible:
            with st.container(key=f"ats_applicant_row_{app.id}"):
                name, state, count, action = st.columns(layout, vertical_alignment="center")
                primary = escape(_applicant_name(app))
                context = " · ".join(filter(None, (
                    app.vacancy.title if scope == "all" else None, app.candidate.email,
                )))
                secondary = (
                    f'<div class="job-directory-meta">{escape(context)}</div>' if context else ""
                )
                name.html(f'<div class="job-directory-title">{primary}</div>{secondary}')
                color = "green" if app.status == "Uploaded" else "gray"
                state.html(f'<span class="ats-job-status ats-{color}">{escape(app.status)}</span>')
                count.markdown(f"{len(app.documents)}")
                action.button(
                    "Viewing" if app.id == application.id else "View",
                    key=f"view_application_{app.id}", disabled=app.id == application.id,
                    help=f"View {_applicant_name(app)}", width="stretch",
                    on_click=_select_application, args=(chosen_key, app.id),
                )
    count_col, controls = st.columns([3, 2], vertical_alignment="center")
    count_col.caption(
        f"Showing {start + 1}–{start + len(visible)} of {len(applications)} applications"
    )
    if page_count > 1:
        with controls.container(horizontal=True, horizontal_alignment="right"):
            st.button("Previous", key=f"applicants_prev_{scope}", disabled=page == 1,
                      on_click=_set_applicant_value, args=(page_key, page - 1))
            st.caption(f"{page} of {page_count}")
            st.button("Next", key=f"applicants_next_{scope}", disabled=page == page_count,
                      on_click=_set_applicant_value, args=(page_key, page + 1))
    with st.container(border=True, key="ats_applicant_detail"):
        _application_details(ats, application.vacancy, application, scope)

    if st.session_state.pop("scroll_to_applicant_detail", False):
        st.html(
            """<script>requestAnimationFrame(() => requestAnimationFrame(() => {
                document.querySelector('.st-key-ats_applicant_detail')
                    ?.scrollIntoView({block: 'start'});
            }));</script>""",
            unsafe_allow_javascript=True,
        )


def _application_details(ats, vacancy, application, scope):
    st.html(f'<h3 class="ats-cv-title">{escape(_applicant_name(application))}</h3>')
    if scope == "all":
        st.caption(vacancy.title)
    pipeline_by_cv = {}
    if application.status == "Uploaded":
        _, items = ats.pipeline.overview(vacancy.id)
        pipeline_by_cv = {item["CV"]: item for item in items}
    criteria_ready = vacancy.id in ats.criteria.current_approved_job_ids([vacancy])
    for document in application.documents:
        label = document.original_filename
        state, stage = None, None
        if item := pipeline_by_cv.get(document.id):
            has_score = criteria_ready and item.get("SCORING") == "COMPLETED"
            state, stage = processing_state(item, has_score, criteria_ready)
            status = (
                "Needs criteria" if stage == "JD requirements need approval"
                else cv_processing_label(state)
            )
            label = f"{label} · {status}"
        with st.expander(label, expanded=len(application.documents) == 1):
            if stage == "JD requirements need approval":
                st.caption("Approve this job’s scoring criteria before scoring CVs.")
            if state == "Failed" and st.button(
                "View details", key=f"application_pipeline_{document.id}",
                icon=":material/arrow_forward:", help="Open Pipeline Monitor for this CV",
            ):
                open_pipeline_monitor(vacancy.id, document.id)
            if document.text_extraction_status == "Unavailable":
                st.warning("No readable text was found. Check the original CV.")
            if application.status == "Uploaded":
                st.button(
                    "Review CV", key=f"review_application_cv_{document.id}",
                    on_click=_open_cv_review, args=(scope, document.id),
                )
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
    with st.expander("Remove application", key=f"manage_removal_{application.id}",
                     on_change="rerun") as removal:
        if not removal.open:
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
