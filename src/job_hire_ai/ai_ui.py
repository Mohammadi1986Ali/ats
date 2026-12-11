import math
from decimal import Decimal

import pandas as pd
import streamlit as st
from pydantic import ValidationError
from sqlalchemy.orm.exc import StaleDataError

from job_hire_ai.ai.requirement_text import declares_no_requirements
from job_hire_ai.ai.schemas import Category, CriterionInput, RequirementType, verify_evidence
from job_hire_ai.errors import ATSError
from job_hire_ai.services.criteria_service import criterion_input, description_hash


def _notice(message):
    st.session_state.notice = message
    st.rerun()


def render_ai_requirements(ats, vacancy, *, retry=None, retry_needed=False):
    st.header("Scoring criteria", anchor="scoring-criteria")
    history = ats.criteria.history(vacancy.id)
    draft = next((c for c in history if c.status == "DRAFT"), None)
    approved = next((c for c in history if c.status == "APPROVED"), None)
    runs = ats.job_analysis.runs(vacancy.id)
    current_hash = description_hash(vacancy.description)
    active = approved is not None and approved.job_description_hash == current_hash
    stale = draft is not None and draft.job_description_hash != current_hash
    no_requirements = declares_no_requirements(vacancy.description)
    verified_names = {
        row.name.casefold() for row in draft.criteria if row.evidence_status == "VERIFIED"
    } if draft else set()
    duplicates = bool(draft and any(
        row.name.casefold() in verified_names and row.evidence_status != "VERIFIED"
        for row in draft.criteria
    ))
    failed = bool(runs and runs[0].status == "FAILED"
                  and runs[0].input_description_hash == current_hash)
    retry_needed = (failed or retry_needed) and not no_requirements
    feedback = st.session_state.pop(f"criteria_feedback_{vacancy.id}", None)

    if active:
        st.caption("Scoring is active. Draft edits do not change scores.")
    elif no_requirements or (draft and not stale and not draft.criteria and not retry_needed):
        st.info("Scoring is off. Add clear requirements to the job description.")
    elif not retry_needed:
        st.caption("Scoring is off until criteria for this job description are approved.")

    if retry_needed:
        st.warning("Criteria extraction couldn’t finish. Retry, or edit the job description.")
    elif feedback == "active":
        st.success("New scoring criteria are active.")

    if stale and not no_requirements:
        st.info("This draft uses the previous job description. Refresh it before editing criteria.")
    if duplicates and not stale:
        st.info("This draft has duplicate suggestions. Refresh it or remove duplicates.")
    if not no_requirements and (retry_needed or stale or duplicates or draft is None):
        replace = not draft or st.checkbox(
            "Replace the saved draft", key=f"replace_draft_{vacancy.id}",
            help="A fresh extraction replaces the draft and any unsaved table edits.",
        )
        label = ("Retry extraction" if retry_needed else "Refresh criteria" if stale or duplicates
                 else "Analyze Job Description")
        if st.button(
            label, disabled=not replace, type="primary",
            key=f"retry_jd_{vacancy.id}" if retry_needed else f"analyze_{vacancy.id}",
        ):
            if retry_needed and retry is not None:
                retry()
            try:
                with st.spinner("Reading the job description…"):
                    ats.job_analysis.analyze(vacancy.id, replace_draft=bool(draft))
                st.rerun()
            except ATSError:
                st.session_state[f"criteria_retry_{vacancy.id}"] = True
                st.rerun()

    if draft and not stale and not no_requirements:
        _editor(ats, vacancy, draft)
    elif active:
        _active_summary(approved)

    with st.expander("Advanced scoring details"):
        if not draft and not no_requirements and st.button(
            "Create New Draft", key=f"new_draft_{vacancy.id}",
        ):
            try:
                ats.criteria.create_draft(vacancy.id)
                st.rerun()
            except ATSError as exc:
                st.error(str(exc))
        st.caption(f"Local model: {ats.ollama_settings.model}")
        if st.button("Check Ollama connection", key=f"check_model_{vacancy.id}"):
            status = ats.provider.check()
            (st.success if status.available else st.warning)(status.message)
        if history:
            chosen = st.selectbox(
                "Criteria version", history,
                format_func=lambda c: f"Version {c.version} · {c.status}",
                key=f"history_{vacancy.id}",
            )
            _read_only(chosen)
        if runs:
            st.caption("Recent extraction runs")
            st.dataframe(
                pd.DataFrame([
                    {"Run": r.id, "Model": r.model_name, "Prompt": r.prompt_version,
                     "Started (UTC)": r.started_at, "Status": r.status, "Error": r.error_summary}
                    for r in runs
                ]), hide_index=True,
            )


def _active_summary(configuration):
    st.dataframe(
        pd.DataFrame([
            {"Requirement": c.name, "Priority": c.requirement_type.title(), "Weight (%)": c.weight}
            for c in configuration.criteria
        ]), hide_index=True, width="stretch",
    )


def _read_only(configuration):
    provenance = (
        "System default — not HR reviewed"
        if configuration.approved_by == "SYSTEM_DEFAULT_NOT_HR"
        else "JD-entered manual weights"
        if configuration.approved_by == "USER_ENTERED_JD_WEIGHTS"
        else configuration.approved_by or "not recorded"
    )
    st.caption(
        f"{configuration.status} · created {configuration.created_at} UTC · "
        f"activated {configuration.approved_at or '—'} · source: {provenance}"
    )
    st.code(configuration.job_description_hash, language=None)
    st.dataframe(
        pd.DataFrame(
            [
                {
                    **criterion_input(c).model_dump(mode="json"),
                    "origin": c.created_by,
                    "evidence_status": c.evidence_status,
                }
                for c in configuration.criteria
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    with st.expander("Job description snapshot for this version"):
        st.text(configuration.job_description_snapshot)


def _clean_records(frame):
    records = frame.to_dict("records") if isinstance(frame, pd.DataFrame) else list(frame)
    cleaned = []
    for record in records:
        value = dict(record)
        for key, item in value.items():
            if item is None or isinstance(item, float) and math.isnan(item):
                value[key] = None if key in {"weight", "criterion_id"} else ""
        for key in ("weight", "display_order"):
            item = value.get(key)
            if isinstance(item, float) and item.is_integer():
                value[key] = int(item)
        value["evidence_acknowledged"] = value.get("evidence_acknowledged") is True
        cleaned.append(CriterionInput.model_validate(value).model_dump(mode="json"))
    return cleaned


def _editor(ats, vacancy, draft):
    st.subheader("Review draft")
    st.caption("Check each requirement and its quote. Save the draft before approving it.")
    columns = list(CriterionInput.model_fields)
    records = [criterion_input(c).model_dump(mode="json") for c in draft.criteria]
    frame = pd.DataFrame(records, columns=columns)
    frame["weight"] = pd.array(frame["weight"], dtype="Int64")
    frame["display_order"] = pd.array(frame["display_order"], dtype="Int64")
    frame["evidence_acknowledged"] = pd.array(frame["evidence_acknowledged"], dtype="boolean")
    edited = st.data_editor(
        frame,
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key=f"criteria_editor_{draft.id}_{draft.revision}",
        disabled=["criterion_id"],
        column_order=(
            "name", "requirement_type", "weight", "source_excerpt", "description", "category",
            "display_order", "evidence_acknowledged", "acknowledgement_note",
        ),
        column_config={
            "criterion_id": None,
            "extraction_notes": None,
            "uncertainty": None,
            "name": st.column_config.TextColumn("Requirement", width="medium"),
            "category": st.column_config.SelectboxColumn(
                "Category", options=[c.value for c in Category],
            ),
            "requirement_type": st.column_config.SelectboxColumn(
                "Priority", options=[t.value for t in RequirementType]
            ),
            "weight": st.column_config.NumberColumn(
                "Weight (%)", min_value=0, max_value=100, step=1,
            ),
            "display_order": st.column_config.NumberColumn(
                "Order", min_value=1, max_value=50, step=1,
            ),
            "description": st.column_config.TextColumn("Description"),
            "source_excerpt": st.column_config.TextColumn(
                "Quote from job description", width="large",
            ),
            "evidence_acknowledged": st.column_config.CheckboxColumn(
                "Acknowledge quote issue", default=False,
            ),
            "acknowledgement_note": st.column_config.TextColumn("Review note"),
        },
    )
    total = sum(
        (Decimal(str(value)) for value in edited["weight"] if not pd.isna(value)),
        Decimal(0),
    )
    st.caption(f"Weights: {total:g} of 100% assigned.")
    try:
        cleaned = _clean_records(edited)
    except ValidationError:
        cleaned = None
    unsaved = cleaned != records
    if st.button("Save Draft", key=f"save_draft_{draft.id}"):
        try:
            if cleaned is None:
                st.error("Fill in the requirement, priority, description, category, and order.")
            else:
                ats.criteria.save_draft(draft.id, cleaned, draft.revision)
                st.session_state[f"draft_saved_{draft.id}"] = True
                st.rerun()
        except (ATSError, StaleDataError) as exc:
            st.error(str(exc) if isinstance(exc, ATSError) else "Draft changed. Refresh and retry.")
    if st.session_state.pop(f"draft_saved_{draft.id}", False):
        st.success("Draft saved.")
    issues = ats.criteria.issues(draft, vacancy.description)
    if unsaved:
        st.info("Save your table changes before approving.")
    elif issues and records:
        bad_quotes = [
            row["name"] for row in records
            if verify_evidence(row["source_excerpt"], vacancy.description) != "VERIFIED"
            and not (row["evidence_acknowledged"] and row["acknowledgement_note"].strip())
        ]
        steps = []
        if bad_quotes:
            names = ", ".join(sorted(set(bad_quotes), key=str.casefold))
            steps.append(f"Check quotes for: {names}.")
        if total != 100 or any(r["weight"] is None for r in records):
            steps.append("Give each requirement a weight. The total must be 100%.")
        st.warning("Before approval: " + (" ".join(steps) or "Check the saved draft."))
        with st.expander("Approval details"):
            st.write(issues)
    with st.expander("Reviewer name (optional)"):
        reviewer = st.text_input(
            "Reviewer name or ID", max_chars=200, key=f"reviewer_{draft.id}"
        )
    acknowledge = st.checkbox(
        "I checked the requirements, quotes, and weights.",
        key=f"approve_confirmation_{draft.id}_{draft.revision}", disabled=bool(issues) or unsaved,
    )
    if st.button(
        "Approve criteria",
        disabled=bool(issues) or not acknowledge or unsaved,
        key=f"approve_{draft.id}",
    ):
        try:
            ats.criteria.approve(draft.id, draft.revision, reviewer)
            _notice("Scoring criteria approved.")
        except (ATSError, StaleDataError) as exc:
            st.error(str(exc) if isinstance(exc, ATSError) else "Draft changed. Refresh and retry.")
