import json
from collections import Counter
from html import escape
from pathlib import Path

import pandas as pd
import streamlit as st
from pydantic import ValidationError

from job_hire_ai.ai.cv_schemas import PROFILE_SECTIONS, CVExtraction, ReviewInput
from job_hire_ai.errors import ATSError

PAGE_SIZE = 10
CV_STATES = {
    "PENDING": ("Pending", "gray"),
    "PROCESSING": ("Processing", "blue"),
    "EXTRACTING": ("Reading CV", "blue"),
    "ANALYZING": ("Analyzing", "blue"),
    "VALIDATING": ("Validating", "blue"),
    "COMPLETED": ("Complete", "green"),
    "FAILED": ("Failed", "alert"),
    "NEEDS_REVIEW": ("Extraction warnings", "amber"),
}


def _status(value):
    label, color = CV_STATES.get(value, (str(value).replace("_", " ").title(), "gray"))
    return f'<span class="ats-job-status ats-{color}">{escape(label)}</span>'


def _text(value):
    return escape(str(value)) if value is not None else "—"


def _set_page(key, page):
    st.session_state[key] = page


def _paginated_table(headers, rows, key):
    count = len(rows)
    total_pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(st.session_state.get(key, 1), total_pages))
    start = (page - 1) * PAGE_SIZE
    header = "".join(f'<th scope="col">{escape(h)}</th>' for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{value}</td>" for value in row) + "</tr>"
                   for row in rows[start:start + PAGE_SIZE])
    st.html(f'<div class="ats-cvdiagnostic-table-wrap"><table class="ats-cvdiagnostic-table">'
            f'<thead><tr>{header}</tr></thead><tbody>{body}</tbody></table></div>')
    if not count:
        return
    with st.container(horizontal=True, horizontal_alignment="distribute",
                      vertical_alignment="center"):
        st.caption(f"Showing {start + 1}–{min(start + PAGE_SIZE, count)} of {count} CVs",
                   width="content")
        if total_pages > 1:
            with st.container(horizontal=True, vertical_alignment="center", width="content",
                              wrap=False):
                st.button("Previous", key=f"{key}_prev", disabled=page == 1,
                          on_click=_set_page, args=(key, page - 1))
                st.caption(f"{page} of {total_pages}", width="content", wrap=False)
                st.button("Next", key=f"{key}_next", disabled=page == total_pages,
                          on_click=_set_page, args=(key, page + 1))


def _document_table(rows, vacancy_id):
    _paginated_table(("CV filename", "Extraction status", "Version"), [
        (_text(row["Filename"]), _status(row["Status"]), _text(row["Version"]))
        for row in rows
    ], f"cv_diag_documents_{vacancy_id}")
    failures = [r for r in rows if r["Error"]]
    names = Counter(r["Filename"] for r in rows)
    if failures:
        with st.expander("Extraction errors"):
            selected = st.selectbox(
                "CV with error", failures,
                format_func=lambda r: (r["Filename"] if names[r["Filename"]] == 1
                                       else f'{r["Filename"]} · CV {r["Document"]}'),
                key=f"cv_diag_error_{vacancy_id}",
            )
            st.text(selected["Error"])


def _notice(message):
    st.session_state.notice = message
    st.rerun()


def cv_analysis_page(ats, *, embedded=False):
    st.html(Path(__file__).with_name("cv_analysis_theme.css"))
    if not embedded:
        st.title("CV Analysis")
    with st.container(key="ats_trouble_card_cv_analysis"):
        st.subheader("CV extraction")
        st.caption("Inspect extracted CVs and manually retry extraction when needed.")
        vacancies = ats.vacancies.list()
        if not vacancies:
            st.info("Create a vacancy in Jobs and upload CVs in Applicants to start.")
            return
        titles = Counter(v.title for v in vacancies)
        vacancy = st.selectbox(
            "Job",
            vacancies,
            format_func=lambda v: v.title if titles[v.title] == 1 else f"{v.title} · Job {v.id}",
            key="cv_vacancy",
        )
        rows = ats.cv_analysis.list_documents(vacancy.id)
        status = ats.provider.check()
        connection_state = "Connected" if status.available else "Disconnected"
        connection_color = "green" if status.available else "amber"
        st.html(f'<div class="ats-cvdiagnostic-connection">Model: {_text(status.model)} '
                f'<span class="ats-job-status ats-{connection_color}">'
                f'{connection_state}</span></div>')
        if not status.available:
            st.caption(status.message)
        if not rows:
            st.info("No uploaded CVs for this vacancy. Upload PDF/DOCX files in Applicants.")
        else:
            _document_table(rows, vacancy.id)
            choices = {row["Document"]: row for row in rows}
            labels = Counter(row["Filename"] for row in rows)
            selected = st.multiselect(
                "Select CVs",
                list(choices),
                format_func=lambda key: (choices[key]["Filename"]
                                         if labels[choices[key]["Filename"]] == 1
                                         else f'{choices[key]["Filename"]} · CV {key}'),
                key=f"cv_selection_{vacancy.id}",
            )
            pending = [
                r["Document"] for r in rows if r["Profile"] is None and r["Status"] == "PENDING"
            ]
            with st.container(horizontal=True, vertical_alignment="center"):
                if st.button("Analyze Selected", disabled=not selected, type="primary"):
                    _queue(ats, vacancy.id, selected)
                if st.button("Analyze All Pending", disabled=not pending):
                    _queue(ats, vacancy.id, pending[:100])
            st.caption("Analysis creates a persistent batch and processes CVs sequentially.")
            if len(pending) > 100:
                st.info(
                    "The first 100 pending CVs are queued; process them before queuing "
                    "the remainder."
                )
    with st.container(key="ats_trouble_card_cv_batches"):
        _batches(ats, vacancy.id, {r["Document"]: r["Filename"] for r in rows})
    with st.container(key="ats_trouble_card_cv_profiles"):
        _profiles(ats, vacancy.id)


def _queue(ats, vacancy_id, document_ids, force=False):
    try:
        batch_id = ats.cv_analysis.create_batch(vacancy_id, document_ids, force)
        st.session_state[f"active_cv_batch_{vacancy_id}"] = batch_id
        _execute(ats, batch_id)
    except ATSError as exc:
        st.error(str(exc))


def _execute(ats, batch_id, progress=None):
    if progress is None:
        bar, current, counters = st.progress(0), st.empty(), st.empty()

        def progress(values, document_id, stage):
            finished = values["Completed"] + values["Failed"] + values["Needs review"]
            bar.progress(finished / values["Total"])
            current.info(f"Current document: {document_id or '—'} · {stage or 'Saved progress'}")
            counters.caption(f"{finished} of {values['Total']} CVs processed · "
                             f"{values['Failed']} failed · {values['Needs review']} warnings")

    with st.spinner("Processing CVs sequentially with the local model…", show_time=True):
        ats.cv_analysis.process_batch(batch_id, progress)
    _notice("Batch processing finished. Inspect saved profiles and any failed documents.")


def _batches(ats, vacancy_id, filenames):
    st.subheader("Analysis progress")
    batches = ats.cv_analysis.batches(vacancy_id)
    if not batches:
        st.caption("No analysis batches yet.")
        return
    requested = st.session_state.get(f"active_cv_batch_{vacancy_id}")
    initial = next((i for i, b in enumerate(batches) if b.id == requested), 0)
    batch = st.selectbox(
        "Batch history",
        batches,
        index=initial,
        format_func=lambda b: f"{b.created_at:%d %b %Y, %H:%M} UTC · {len(b.jobs)} CVs",
        key=f"batch_history_{vacancy_id}_{requested}",
    )
    summary = ats.cv_analysis.summary(batch.id)
    counts = [(label, summary[label]) for label in
              ("Total", "Pending", "Completed", "Failed", "Needs review", "Processing")]
    st.html('<div class="ats-cvdiagnostic-summary">' + "".join(
        f'<div><span>{escape("Warnings" if label == "Needs review" else label)}</span>'
        f'<span>{value}</span></div>' for label, value in counts
    ) + "</div>")
    jobs = ats.cv_analysis.jobs(batch.id)
    if jobs:
        _paginated_table(("CV filename", "Status", "Attempts", "Duration"), [
            (_text(filenames.get(j.document_id, "Removed CV")), _status(j.status),
             _text(j.attempts), f"{j.duration_ms / 1000:.1f} s" if j.duration_ms else "—")
            for j in jobs
        ], f"cv_diag_batch_{batch.id}")
        with st.expander("Batch technical details"):
            j = st.selectbox("CV in batch", jobs,
                             format_func=lambda j: filenames.get(j.document_id, "Removed CV"),
                             key=f"cv_diag_batch_details_{batch.id}")
            metrics = j.runs[-1].inference_options.get("metrics", {}) if j.runs else {}
            st.json({"Batch": batch.id, "Job": j.id, "Document": j.document_id,
                     "Reused extraction": j.reused_profile, "Duration (ms)": j.duration_ms,
                     "Error": j.error_summary,
                     "Chunks completed": j.runs[-1].chunks_completed if j.runs else 0,
                     "Total chunks": j.runs[-1].chunk_count if j.runs else 0,
                     "Metrics": metrics, "Batch elapsed (s)": summary["Elapsed processing (s)"]},
                    expanded=False)
    progress_bar = st.progress(
        (summary["Completed"] + summary["Failed"] + summary["Needs review"]) / summary["Total"]
    )
    current = st.empty()
    elapsed = st.empty()

    def report(values, document_id, stage):
        finished = values["Completed"] + values["Failed"] + values["Needs review"]
        progress_bar.progress(finished / values["Total"])
        filename = filenames.get(document_id, "—")
        current.caption(f"{filename} · {stage or 'Saved progress'}")
        elapsed.caption(f"{finished} of {values['Total']} CVs processed · "
                        f"{values['Failed']} failed · {values['Needs review']} warnings")

    with st.container(horizontal=True, vertical_alignment="center"):
        available = summary["Pending"] or summary["Processing"]
        if st.button("Run / Resume Batch", disabled=not available):
            try:
                _execute(ats, batch.id, report)
            except ATSError as exc:
                st.error(str(exc))
        if st.button("Retry Failed", disabled=not summary["Failed"]):
            try:
                ats.cv_analysis.retry_failed(batch.id)
                _execute(ats, batch.id, report)
            except ATSError as exc:
                st.error(str(exc))


def _profiles(ats, vacancy_id):
    st.subheader("Extraction history")
    profiles = ats.profiles.list(vacancy_id)
    if not profiles:
        st.caption("No extracted profiles yet.")
        return
    versions = Counter((p.document.original_filename, p.extraction_version) for p in profiles)
    profile = st.selectbox(
        "Extraction version",
        profiles,
        format_func=lambda p: (
            f"{p.document.original_filename} · version {p.extraction_version}"
            + (f" · CV {p.document_id}"
               if versions[(p.document.original_filename, p.extraction_version)] > 1 else "")
        ),
        key=f"profile_version_{vacancy_id}",
    )
    status = ats.profiles.status(profile)
    run = profile.analysis_run
    st.html(f'<div class="ats-cvdiagnostic-connection">{_text(profile.document.original_filename)}'
            f' · Version {profile.extraction_version} {_status(status)}</div>')
    with st.expander("Model and run details"):
        st.caption(
            f"Candidate: {profile.candidate.reference} · Profile: {profile.id} · "
            f"Model: {run.model_name} · digest: {run.model_digest} · "
            f"prompt: {run.prompt_version} · "
            f"schema: {run.schema_version} · duration: {run.duration_ms} ms · "
            f"chunks: {run.chunk_count}"
        )
        if metrics := run.inference_options.get("metrics"):
            st.json(metrics, expanded=False)
            st.caption(
                "Missing token counts mean the server did not report usage for every attempt."
            )
    if profile.warnings:
        with st.expander(f"Extraction warnings ({len(profile.warnings)})"):
            for warning in profile.warnings:
                st.warning(warning)
    if profile.reviews:
        st.info(
            "HR corrections are shown below. Original extraction and quoted evidence are retained."
        )
    effective = ats.profiles.effective(profile)
    with st.expander("Extracted profile data"):
        for section in PROFILE_SECTIONS:
            st.caption(section.replace("_", " ").title())
            if not effective[section]:
                st.caption("Not documented. This does not establish absence of a qualification.")
            else:
                for index, record in enumerate(effective[section]):
                    corrected = any(
                        event.field_path == section
                        or event.field_path.startswith(f"{section}.{index}.")
                        for event in profile.reviews
                    )
                    st.caption(f"Record {index + 1} · "
                               f"{'HR corrected' if corrected else 'AI extraction'}")
                    st.json(record, expanded=False)
    with st.expander("Source evidence viewer"):
        source = ats.profiles.source(profile.id)
        references = {segment.reference: segment for segment in source.segments}
        st.caption(
            "Quotation verification establishes text location, not semantic truth or suitability."
        )
        for evidence in profile.evidence:
            st.write(
                f"{evidence.field_path} · {evidence.verification_status} · "
                f"page {evidence.page_number or '—'} · {evidence.source_reference or 'unspecified'}"
            )
            st.text(evidence.source_excerpt)
            st.caption(
                f"Normalized character offsets: {evidence.character_start}–{evidence.character_end}"
            )
        reference = st.selectbox(
            "Inspect source location", list(references), key=f"source_{profile.id}"
        )
        if reference:
            st.text(references[reference].text)
        st.caption(
            "Source text is local personal data. Application removal deletes all extraction data."
        )
    _corrections(ats, profile, effective)
    if st.checkbox(
        "Create a new extraction version, preserving this profile", key=f"recheck_{profile.id}"
    ):
        if st.button("Re-analyze", key=f"reanalyze_{profile.id}"):
            _queue(ats, vacancy_id, [profile.document_id], force=True)


def _corrections(ats, profile, effective):
    with st.expander("Advanced: corrections and validation"):
        st.caption(
            "Use a field path such as technical_skills.0.name. To add an omitted record, replace "
            "a section such as education with a complete JSON array following the profile schema. "
            "Values must be JSON: quote strings, use brackets for lists and null for unknowns."
        )
        with st.expander("Profile JSON schema / original AI extraction"):
            st.json(CVExtraction.model_json_schema())
            st.json(profile.original_extraction)
        with st.form(f"correction_{profile.id}_{len(profile.reviews)}"):
            path = st.text_input("Field corrected", key=f"field_{profile.id}")
            value = st.text_area("Corrected value (JSON)", key=f"value_{profile.id}")
            reviewer = st.text_input(
                "Reviewer identifier (optional)", max_chars=200, key=f"cv_reviewer_{profile.id}"
            )
            note = st.text_area("Review note", max_chars=2000, key=f"review_note_{profile.id}")
            saved = st.form_submit_button("Save Correction")
        if saved:
            try:
                correction = ReviewInput(
                    field_path=path,
                    corrected_value=json.loads(value),
                    reviewer=reviewer or None,
                    note=note,
                )
                ats.profiles.correct(profile.id, correction, len(profile.reviews))
                _notice("Correction saved separately. Review and validate the corrected profile.")
            except (ValidationError, json.JSONDecodeError):
                st.error(
                    "Use JSON matching the field type and enter a review note. No correction saved."
                )
            except ATSError as exc:
                st.error(str(exc))
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Field": event.field_path,
                        "Original value": json.dumps(event.original_value),
                        "Corrected value": json.dumps(event.corrected_value),
                        "Reviewer": event.reviewer,
                        "Timestamp (UTC)": event.created_at,
                        "Note": event.note,
                    }
                    for event in profile.reviews
                ]
            ),
            hide_index=True,
        )
        validation_note = st.text_input(
            "Profile validation note", key=f"validate_note_{profile.id}"
        )
        validation_reviewer = st.text_input(
            "Validation reviewer (optional)", max_chars=200, key=f"validate_reviewer_{profile.id}"
        )
        acknowledged = st.checkbox(
            "I reviewed the source and all claims, corrections, warnings and unverified evidence. "
            "Validation acknowledges these issues; it does not verify unsupported claims.",
            key=f"validate_ack_{profile.id}_{len(profile.reviews)}",
        )
        if st.button(
            "Save Validated Profile", disabled=not acknowledged or not validation_note.strip()
        ):
            try:
                ats.profiles.validate(
                    profile.id,
                    validation_reviewer or None,
                    validation_note,
                    acknowledged,
                    len(profile.reviews),
                )
                _notice(
                    "HR validation recorded. Original extraction and evidence remain unchanged."
                )
            except ATSError as exc:
                st.error(str(exc))
