import math
import re
from collections import Counter

import pandas as pd
import streamlit as st
from pydantic import ValidationError
from sqlalchemy.orm.exc import StaleDataError

from job_hire_ai.ai.jd_grounding import independent_criteria_needed
from job_hire_ai.ai.requirement_text import declares_no_requirements, is_absence_criterion
from job_hire_ai.ai.schemas import Category, CriterionInput, RequirementType, verify_evidence
from job_hire_ai.errors import ATSError
from job_hire_ai.services.criteria_service import (
    criterion_input,
    default_weights,
    description_hash,
    parse_manual_weights,
)


def _notice(message):
    st.session_state.notice = message
    st.rerun()


def render_ai_requirements(ats, vacancy):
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
    retry_key = f"criteria_retry_{vacancy.id}"
    retry_needed = (failed or st.session_state.get(retry_key, False)) and not no_requirements
    feedback = st.session_state.pop(f"criteria_feedback_{vacancy.id}", None)

    if active:
        st.caption("Scoring is active. Draft edits do not change scores.")
    elif no_requirements or (draft and not stale and not draft.criteria and not retry_needed):
        st.info("Scoring is off. Add clear requirements to the job description.")
    elif not retry_needed:
        st.caption("Scoring needs review. CV scoring is off until you approve the criteria.")

    if retry_needed:
        st.warning("Criteria extraction couldn’t finish. Retry, or edit the job description.")
    elif feedback == "active":
        st.success("New scoring criteria are active.")

    if stale and not no_requirements:
        st.info("The job description changed. Refresh criteria to review the new version.")
    elif duplicates:
        st.info("This draft has duplicates from an older extraction. Refresh it before reviewing.")
    if not no_requirements and (retry_needed or stale or duplicates or (not active and not draft)):
        label = ("Retry extraction" if retry_needed else "Refresh criteria" if draft
                 else "Suggest scoring criteria")
        button_key = f"retry_jd_{vacancy.id}" if retry_needed else f"analyze_{vacancy.id}"
        refresh_key = f"confirm_refresh_criteria_{vacancy.id}"
        confirmed = False
        if st.button(label, type="primary", key=button_key):
            if draft:
                st.session_state[refresh_key] = draft.id, draft.revision
            else:
                confirmed = True
        if draft and st.session_state.get(refresh_key) == (draft.id, draft.revision):
            st.caption("Refreshing replaces this draft and its edits, not any approved criteria.")
            with st.container(horizontal=True):
                if st.button("Replace draft and refresh", key=f"refresh_yes_{vacancy.id}"):
                    st.session_state.pop(refresh_key, None)
                    confirmed = True
                if st.button("Keep draft", key=f"refresh_no_{vacancy.id}"):
                    st.session_state.pop(refresh_key, None)
                    st.rerun()
        if confirmed:
            try:
                with st.spinner("Reading the job description…"):
                    ats.job_analysis.analyze(vacancy.id, replace_draft=bool(draft))
                st.session_state.pop(retry_key, None)
                st.rerun()
            except ATSError:
                st.session_state[retry_key] = True
                st.rerun()

    can_edit = draft is not None and not stale and not no_requirements
    editor_key = f"manual_criteria_editor_{draft.id}" if draft else None
    manual_editor = can_edit and (
        not draft.criteria or st.session_state.get(editor_key, False)
    )
    if manual_editor:
        st.subheader("Edit criteria manually")
        _editor(ats, vacancy, draft, mode_key=editor_key)
    elif can_edit and not duplicates:
        _checklist(ats, vacancy, draft)
    elif active:
        _active_summary(approved)
        if not draft and st.button("Edit scoring criteria", key=f"edit_criteria_{vacancy.id}"):
            _create_draft(ats, vacancy.id)

    can_open_editor = can_edit and not manual_editor
    can_create_empty = not draft and not no_requirements and not active
    if can_open_editor or can_create_empty:
        with st.expander("More scoring options"):
            if can_open_editor and st.button(
                "Edit criteria manually", key=f"open_manual_editor_{draft.id}",
            ):
                prefix = f"quick_criterion_{draft.id}_{draft.revision}_"
                st.session_state[f"restore_checklist_{draft.id}"] = {
                    key: value for key, value in st.session_state.items() if key.startswith(prefix)
                }
                st.session_state[editor_key] = True
                st.rerun()
            if can_create_empty and st.button(
                "Create New Draft", key=f"new_draft_{vacancy.id}",
            ):
                _create_draft(ats, vacancy.id)

    chosen = None
    if history:
        with st.expander("Version history"):
            by_version = {c.version: c for c in history}
            version = st.selectbox(
                "Criteria version", list(by_version),
                format_func=lambda v: (
                    f"Version {v} · {_version_status(by_version[v], current_hash)}"
                ),
                key=f"history_{vacancy.id}",
            )
            chosen = by_version[version]
            _show_version(chosen, history)

    technical = st.expander(
        "Technical details", key=f"criteria_technical_{vacancy.id}", on_change="rerun",
    )
    if technical.open:
        with technical:
            _technical_details(ats, vacancy, chosen, runs)


def _create_draft(ats, vacancy_id):
    try:
        ats.criteria.create_draft(vacancy_id)
        st.rerun()
    except ATSError as exc:
        st.error(str(exc))


def _literal(text):
    return re.sub(r"([\\\`*_{}\[\]()#+\-.!|<>$~:])", r"\\\1", str(text))


def _checklist(ats, vacancy, draft):
    st.subheader("Review suggested criteria")
    # Keep tentative choices when the reviewer briefly opens the manual editor.
    prefix = f"quick_criterion_{draft.id}_{draft.revision}_"
    if st.session_state.get(f"restore_checklist_{draft.id}"):
        for key, value in st.session_state.pop(f"restore_checklist_{draft.id}").items():
            if key.startswith(prefix):
                st.session_state[key] = value
    saved_manual = vacancy.weighting_mode == "MANUAL" and bool(vacancy.weighting_rules.strip())
    manual = st.checkbox(
        "Set weights manually", value=saved_manual,
        key=f"quick_criterion_{draft.id}_{draft.revision}_manual",
    )
    try:
        manual_weights = parse_manual_weights(vacancy.weighting_rules) if manual else {}
    except ATSError:
        manual_weights = {}
    st.caption(
        "Choose what matters for this job. Ignore anything you don’t want to score."
        + (" Enter weights that add up to 100%." if manual else " Weights are calculated for you.")
    )
    kept, needs_priority, needs_quote, needs_split = [], [], [], []
    original = list(draft.criteria)
    for row in original:
        data = criterion_input(row)
        key = f"quick_criterion_{draft.id}_{draft.revision}_{row.criterion_key}"
        with st.container(key=key, width=620):
            with st.container(horizontal=True, horizontal_alignment="distribute",
                              vertical_alignment="center"):
                st.markdown(_literal(row.name))
                current = {
                    "REQUIRED": "Required", "PREFERRED": "Preferred", "UNCLEAR": None,
                }[row.requirement_type]
                choice = st.segmented_control(
                    f"Priority for {row.name}", ("Required", "Preferred", "Ignore"),
                    default=current, key=f"{key}_priority", label_visibility="collapsed",
                    width="content",
                )
            if choice == "Ignore":
                continue
            if not choice:
                needs_priority.append(row.name)
            else:
                data.requirement_type = RequirementType(choice.upper())

            quote = row.source_excerpt
            if verify_evidence(quote, vacancy.description) == "VERIFIED":
                if quote.strip().casefold() != row.name.strip().casefold():
                    st.caption(f"From the job description: {_literal(quote)}")
            else:
                quote = st.text_area(
                    f"Exact quote for {row.name}", value=quote, key=f"{key}_quote", height=80,
                    help="Copy the exact words from the job description, or choose Ignore.",
                )
                if verify_evidence(quote, vacancy.description) != "VERIFIED":
                    st.caption(
                        "This quote doesn’t match the job description. Copy the exact words."
                    )
                    needs_quote.append(row.name)
                if quote != data.source_excerpt:
                    data.evidence_acknowledged = False
                    data.acknowledgement_note = ""
                data.source_excerpt = quote
            if is_absence_criterion(data) or (
                data.category == Category.TECHNICAL_SKILLS and independent_criteria_needed(
                    data.name, data.description, data.source_excerpt,
                )
            ):
                needs_split.append(row.name)
            if manual:
                data.weight = st.number_input(
                    f"Weight for {row.name} (%)", min_value=0, max_value=100, step=1,
                    value=row.weight if row.weight is not None else manual_weights.get(
                        row.name.casefold(), 0,
                    ), key=f"{key}_weight",
                )
            kept.append(data)

    repeated = [
        name for name, count in Counter(item.name.casefold() for item in kept).items() if count > 1
    ]
    total = sum(item.weight or 0 for item in kept)
    if not kept:
        message = "Keep at least one criterion to turn on scoring."
    elif needs_priority:
        message = "Choose a priority for: " + ", ".join(needs_priority) + "."
    elif needs_quote:
        message = "Paste the exact words from the job description for: " + ", ".join(
            needs_quote,
        ) + "."
    elif repeated:
        message = "Choose Ignore on duplicate criteria: " + ", ".join(repeated) + "."
    elif needs_split:
        message = (
            "Ignore grouped or invalid suggestions, or edit them in More scoring options: "
            + ", ".join(needs_split) + "."
        )
    elif manual and total != 100:
        message = f"Manual weights total {total}%. Change them to add up to 100%."
    else:
        message = ""

    if message:
        st.caption(_literal(message))
    elif not manual:
        same_priorities = len(kept) == len(original) and all(
            item.requirement_type == old.requirement_type
            for item, old in zip(kept, original, strict=True)
        )
        if (saved_manual or total != 100 or not same_priorities
                or any(item.weight is None for item in kept)):
            weights = default_weights(kept)
            for item, weight in zip(kept, weights, strict=True):
                item.weight = weight
        preview = " · ".join(f"{_literal(item.name)} {item.weight}%" for item in kept)
        st.caption(f"Weights that will be applied: {preview}")
    else:
        st.caption("Manual weights total 100%.")

    if st.button(
        "Use these criteria for scoring", disabled=bool(message), type="primary",
        key=f"apply_quick_criteria_{draft.id}",
    ):
        try:
            revision = ats.criteria.save_draft(
                draft.id, [item.model_dump(mode="json") for item in kept], draft.revision,
            )
            ats.criteria.approve(draft.id, revision)
            st.session_state[f"criteria_feedback_{vacancy.id}"] = "active"
            st.rerun()
        except (ATSError, StaleDataError, ValidationError) as exc:
            st.error(
                str(exc) if isinstance(exc, ATSError) else "The draft changed. Refresh and retry."
            )


def _active_summary(configuration):
    st.dataframe(
        pd.DataFrame([
            {"Requirement": c.name, "Priority": c.requirement_type.title(), "Weight (%)": c.weight}
            for c in configuration.criteria
        ]), hide_index=True, width="stretch",
    )


def _version_status(configuration, current_hash):
    if configuration.status == "DRAFT":
        return "Draft"
    if configuration.status == "APPROVED":
        return "In use" if configuration.job_description_hash == current_hash else "Not in use"
    return "Replaced"


def _display_time(timestamp):
    return timestamp.strftime("%d %b %Y, %H:%M UTC")


def _version_changes(configuration, history):
    previous = next(
        (c for c in history if c.version < configuration.version and c.approved_at), None,
    )
    if previous is None:
        return ["First version." if configuration.version == 1
                else "No earlier approved version to compare."]
    old = {c.name.casefold(): c for c in previous.criteria}
    new = {c.name.casefold(): c for c in configuration.criteria}
    fields = ("requirement_type", "weight", "source_excerpt", "description", "category")
    changes = []
    if configuration.job_description_hash != previous.job_description_hash:
        changes.append("Job description changed.")
    for label, rows in (
        ("Added", [c.name for key, c in new.items() if key not in old]),
        ("Removed", [c.name for key, c in old.items() if key not in new]),
        ("Updated", [c.name for key, c in new.items() if key in old and any(
            getattr(c, field) != getattr(old[key], field) for field in fields
        )]),
    ):
        if rows:
            changes.append(f"{label}: {', '.join(rows)}.")
    return changes or ["No changes to requirements, quotes, or weights."]


def _show_version(configuration, history):
    name = configuration.approved_by
    reviewer = {
        "SYSTEM_DEFAULT_NOT_HR": "System defaults (not reviewed)",
        "USER_ENTERED_JD_WEIGHTS": "Manually entered weights",
    }.get(name, f"Approved by {name}" if name else "Reviewer not recorded")
    if configuration.approved_at:
        st.caption(
            f"Activated {_display_time(configuration.approved_at)} · {_literal(reviewer)}"
        )
    else:
        st.caption(f"Created {_display_time(configuration.created_at)} · Not approved")
    for change in _version_changes(configuration, history):
        st.markdown(f"- {_literal(change)}")
    if configuration.criteria:
        _active_summary(configuration)
    else:
        st.caption("No criteria in this version.")
    with st.expander("Job description at the time"):
        st.text(configuration.job_description_snapshot)


def _technical_details(ats, vacancy, configuration, runs):
    st.caption(f"Local model: {ats.ollama_settings.model}")
    if st.button("Check Ollama connection", key=f"check_model_{vacancy.id}"):
        status = ats.provider.check()
        (st.success if status.available else st.warning)(status.message)
    if configuration:
        st.caption(f"Job description fingerprint for version {configuration.version}")
        st.code(configuration.job_description_hash, language=None)
        with st.expander("Raw criteria records"):
            st.dataframe(pd.DataFrame([
                {
                    **criterion_input(c).model_dump(mode="json"),
                    "origin": c.created_by,
                    "evidence_status": c.evidence_status,
                }
                for c in configuration.criteria
            ]), hide_index=True)
    if runs:
        st.caption("Recent extraction runs")
        st.dataframe(pd.DataFrame([
            {"Run": r.id, "Model": r.model_name, "Prompt": r.prompt_version,
             "Started (UTC)": r.started_at, "Status": r.status, "Error": r.error_summary}
            for r in runs
        ]), hide_index=True)


def _quote_fixes(records, draft, description):
    kept = []
    for index, row in enumerate(records):
        quote = row["source_excerpt"]
        if verify_evidence(quote, description) == "VERIFIED" or (
            row["evidence_acknowledged"] and row["acknowledgement_note"].strip()
        ):
            kept.append(row)
            continue
        name = row["name"]
        identity = row["criterion_id"] or f"new_{index}_{description_hash(name)[:8]}"
        key = f"quote_fix_{draft.id}_{draft.revision}_{identity}"
        with st.container(border=True):
            st.markdown(f"**{_literal(name)}**")
            if st.checkbox(f"Remove {name} from the draft", key=f"{key}_remove"):
                st.caption("This requirement will be removed when you save the draft.")
                continue
            fixed = st.text_area(
                f"Fix quote for {name}", value=quote, key=f"{key}_text", height=80,
            )
            if verify_evidence(fixed, description) != "VERIFIED":
                st.caption("This quote doesn’t match the job description. Copy the exact words.")
            if fixed != quote:
                row.update(source_excerpt=fixed, evidence_acknowledged=False,
                           acknowledgement_note="")
            kept.append(row)
    return kept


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


def _editor(ats, vacancy, draft, *, mode_key):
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
    try:
        cleaned = _clean_records(edited)
    except ValidationError:
        cleaned = None
    if cleaned is not None:
        cleaned = _quote_fixes(cleaned, draft, vacancy.description)
    total = sum(row["weight"] or 0 for row in (cleaned or ()))
    st.caption(f"Weights: {total} of 100% assigned.")
    unsaved = cleaned != records
    if records and st.button(
        "Discard unsaved table changes and go back" if unsaved else "Back to review",
        key=f"back_to_review_{draft.id}",
    ):
        st.session_state.pop(mode_key, None)
        st.rerun()
    if st.button("Save Draft", key=f"save_draft_{draft.id}"):
        try:
            if cleaned is None:
                st.error("Fill in the requirement, priority, description, category, and order.")
            else:
                ats.criteria.save_draft(draft.id, cleaned, draft.revision)
                st.session_state[mode_key] = True
                st.session_state[f"draft_saved_{draft.id}"] = True
                st.rerun()
        except (ATSError, StaleDataError) as exc:
            st.error(str(exc) if isinstance(exc, ATSError) else "Draft changed. Refresh and retry.")
    if st.session_state.pop(f"draft_saved_{draft.id}", False):
        st.success("Draft saved.")
    issues = ats.criteria.issues(draft, vacancy.description)
    if unsaved:
        st.info("Save the draft before approving it.")
    elif issues:
        for issue in issues:
            if "correct the source excerpt or acknowledge" not in issue:
                st.caption(_literal(issue))

    reviewer = None
    if not issues and not unsaved:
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
