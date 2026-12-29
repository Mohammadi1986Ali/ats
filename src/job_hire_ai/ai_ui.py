import math
import re
from collections import Counter
from uuid import uuid4

import pandas as pd
import streamlit as st
from pydantic import ValidationError
from sqlalchemy.orm.exc import StaleDataError

from job_hire_ai.ai.jd_grounding import (
    independent_criteria_needed,
    technology_matches,
    without_redundant_category_rows,
)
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

    outdated = not no_requirements and (stale or (approved and not active and not draft))
    if not outdated:
        if active:
            st.caption("Scoring is active. Draft edits do not change scores.")
        elif no_requirements or (draft and not draft.criteria and not retry_needed):
            st.info("Scoring is off. Add clear requirements to the job description.")
        elif not retry_needed:
            st.caption("Scoring is paused until you approve the job criteria.")

        if retry_needed:
            st.warning("Couldn’t suggest scoring criteria. Retry or check the logs.")
        elif feedback == "active":
            st.success("New scoring criteria are active.")
        if duplicates:
            st.info(
                "This draft has duplicates from an older extraction. Refresh it before reviewing."
            )

    if not no_requirements and (retry_needed or stale or duplicates or (not active and not draft)):
        label = ("Retry extraction" if retry_needed else "Refresh criteria" if draft
                 else "Suggest scoring criteria")
        button_key = f"retry_jd_{vacancy.id}" if retry_needed else f"analyze_{vacancy.id}"
        refresh_key = f"confirm_refresh_criteria_{vacancy.id}"
        confirmed = False
        if outdated:
            with st.container(
                horizontal=True, vertical_alignment="center", key="ats_scoring_update_notice",
            ):
                with st.container(width=470, gap="xxsmall"):
                    st.badge("Draft out of date" if active else "Scoring paused", color="orange")
                    if retry_needed:
                        st.write("Couldn’t update the criteria. Retry or check the logs.")
                    elif active:
                        st.write("This draft is out of date. Scoring is still active.")
                    else:
                        st.write(
                            "The job description changed. Approve updated criteria to resume."
                        )
                clicked = st.button(label, type="primary", key=button_key)
        else:
            clicked = st.button(label, type="primary", key=button_key)
        if clicked:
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

    if retry_needed and st.button(
        "View logs", type="tertiary", key=f"criteria_logs_{vacancy.id}",
    ):
        _open_logs(vacancy.id)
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
                    key: value for key, value in st.session_state.items()
                    if key.startswith(prefix) and (key.endswith(("_priority", "_weight"))
                        or key[len(prefix):] in {"edited_weights", "added", "removed", "add_open",
                                                "add_name", "add_quote"})
                }
                st.session_state[editor_key] = True
                st.rerun()
            if can_create_empty and st.button(
                "Create New Draft", key=f"new_draft_{vacancy.id}",
            ):
                _create_draft(ats, vacancy.id)

def _open_logs(vacancy_id):
    st.session_state.navigation = "Troubleshooting"
    st.session_state.troubleshooting_tab = "Logs"
    st.session_state.troubleshooting_log_job = vacancy_id


def _create_draft(ats, vacancy_id):
    try:
        ats.criteria.create_draft(vacancy_id)
        st.rerun()
    except ATSError as exc:
        st.error(str(exc))


def _literal(text):
    return re.sub(r"([\\\`*_{}\[\]()#+\-.!|<>$~:])", r"\\\1", str(text))


def _checklist(ats, vacancy, draft):
    # Keep tentative choices when the reviewer briefly opens the manual editor.
    prefix = f"quick_criterion_{draft.id}_{draft.revision}_"
    if st.session_state.get(f"restore_checklist_{draft.id}"):
        for key, value in st.session_state.pop(f"restore_checklist_{draft.id}").items():
            if key.startswith(prefix):
                st.session_state[key] = value
    edited_weights_key = f"{prefix}edited_weights"
    st.caption("Review the priorities and weights, then apply the criteria for scoring.")
    kept, needs_priority, needs_quote, needs_split = [], [], [], []
    weight_slots = []
    original = without_redundant_category_rows(draft.criteria, vacancy.description)
    added_key, removed_key = f"{prefix}added", f"{prefix}removed"
    additions = st.session_state.get(added_key, [])
    removed = set(st.session_state.get(removed_key, []))
    records = [(row.criterion_key, criterion_input(row)) for row in original]
    records += [(row_id, CriterionInput.model_validate(value)) for row_id, value in additions]
    # Preserve previously excluded rows when upgrading from the old Ignore control.
    removed.update(row_id for row_id, _ in records
                   if st.session_state.get(f"{prefix}{row_id}_priority") == "Ignore")
    st.session_state[removed_key] = list(removed)
    baseline = [data.model_copy() for _, data in records]
    visible = [(row_id, data) for row_id, data in records if row_id not in removed]
    layout = [3, 3, 2, 1]
    with st.container(key="ats_quick_criteria", gap="xxsmall"):
        with st.container(key="ats_quick_criteria_header", gap="xxsmall"):
            for col, label in zip(
                st.columns(layout, gap="small"),
                ("Requirement", "Priority", "Weight (%)", "Actions"), strict=True,
            ):
                col.html(f'<span class="ats-quick-criteria-label">{label}</span>')
        for row_id, data in visible:
            key = f"{prefix}{row_id}"
            with st.container(key=key, gap="xxsmall"):
                name_col, priority_col, weight_col, action_col = st.columns(
                    layout, gap="small", vertical_alignment="center",
                )
                name_col.markdown(_literal(data.name))
                current = {
                    "REQUIRED": "Required", "PREFERRED": "Preferred", "UNCLEAR": "Required",
                }[data.requirement_type]
                choice = priority_col.segmented_control(
                    f"Priority for {data.name}", ("Required", "Preferred"),
                    default=current, key=f"{key}_priority", label_visibility="collapsed",
                    width="content",
                )
                if action_col.button("Remove", key=f"{key}_remove", type="tertiary",
                                     help=f"Remove {data.name}"):
                    st.session_state[removed_key] = [*removed, row_id]
                    st.rerun()
                weight_slots.append((weight_col.empty(), f"{key}_weight"))
                if not choice:
                    needs_priority.append(data.name)
                else:
                    data.requirement_type = RequirementType(choice.upper())

                if verify_evidence(data.source_excerpt, vacancy.description) != "VERIFIED":
                    needs_quote.append(data.name)
                if is_absence_criterion(data) or (
                    data.category == Category.TECHNICAL_SKILLS and independent_criteria_needed(
                        data.name, data.description, data.source_excerpt,
                    )
                ):
                    needs_split.append(data.name)
                kept.append(data)

    add_open = f"{prefix}add_open"
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        if st.button("Add requirement", icon=":material/add:", key=f"{prefix}add",
                     disabled=len(visible) >= 50):
            st.session_state[add_open] = True
        if removed and st.button("Restore removed requirements", type="tertiary",
                                 key=f"{prefix}restore_removed"):
            for row_id in removed:
                if st.session_state.get(f"{prefix}{row_id}_priority") == "Ignore":
                    st.session_state.pop(f"{prefix}{row_id}_priority", None)
            st.session_state[removed_key] = []
            st.rerun()
    if st.session_state.get(add_open):
        with st.form(f"{prefix}add_form", border=True):
            name = st.text_input("Requirement", max_chars=200, key=f"{prefix}add_name")
            quote = st.text_area("Exact quote from job description", max_chars=3000,
                                 key=f"{prefix}add_quote", height=90)
            with st.container(horizontal=True):
                add = st.form_submit_button("Add", type="primary")
                cancel = st.form_submit_button("Cancel")
        if cancel:
            st.session_state[add_open] = False
            st.rerun()
        if add:
            name, quote = name.strip(), quote.strip()
            if not name or verify_evidence(quote, vacancy.description) != "VERIFIED":
                st.error("Enter a requirement and an exact quote from the job description.")
            elif any(data.name.casefold() == name.casefold() for _, data in visible):
                st.error("This requirement is already in the list.")
            elif len(visible) >= 50:
                st.error("Use at most 50 criteria.")
            else:
                category = Category.TECHNICAL_SKILLS if technology_matches(name) else Category.OTHER
                value = CriterionInput(
                    name=name, description=name, source_excerpt=quote, category=category,
                    requirement_type=RequirementType.REQUIRED, display_order=1,
                )
                st.session_state[added_key] = [
                    *additions, (uuid4().hex, value.model_dump(mode="json")),
                ]
                st.session_state[add_open] = False
                st.rerun()

    repeated = [
        name for name, count in Counter(item.name.casefold() for item in kept).items() if count > 1
    ]
    edited_weights = st.session_state.get(edited_weights_key, False)
    if kept:
        for item, (slot, key), suggested in zip(
            kept, weight_slots, _suggested_checklist_weights(
                vacancy, kept, baseline,
            ), strict=True,
        ):
            if not edited_weights or key not in st.session_state:
                st.session_state[key] = suggested
            item.weight = slot.number_input(
                f"Weight for {item.name} (%)", min_value=0, max_value=100, step=1,
                key=key, label_visibility="collapsed",
                on_change=_mark_weights_edited, args=(edited_weights_key,),
            )
    total = sum(item.weight or 0 for item in kept)
    if kept:
        st.caption(f"Total weight: {total}% of 100%")
        if edited_weights:
            st.button(
                "Reset to suggested weights", key=f"{prefix}reset_weights", type="tertiary",
                on_click=_reset_checklist_weights, args=(edited_weights_key,),
            )
    if not kept:
        message = "Keep at least one criterion to turn on scoring."
    elif len(kept) > 50:
        message = "Use at most 50 criteria. Remove the extra requirements."
    elif needs_priority:
        message = "Choose a priority for: " + ", ".join(needs_priority) + "."
    elif needs_quote:
        message = (
            "Couldn’t verify these criteria: " + ", ".join(needs_quote)
            + ". Remove them or edit them in More scoring options."
        )
    elif repeated:
        message = "Remove duplicate criteria: " + ", ".join(repeated) + "."
    elif needs_split:
        message = (
            "Remove grouped or invalid suggestions, or edit them in More scoring options: "
            + ", ".join(needs_split) + "."
        )
    elif total != 100:
        message = "Adjust the weights so they add up to 100%."
    else:
        message = ""

    if message:
        st.caption(_literal(message))

    if st.button(
        "Use these criteria for scoring", disabled=bool(message), type="primary",
        key=f"apply_quick_criteria_{draft.id}",
    ):
        try:
            for order, item in enumerate(kept, 1):
                item.display_order = order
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


def _suggested_checklist_weights(vacancy, kept, original):
    stored = [item.weight for item in kept]
    same_priorities = len(kept) == len(original) and all(
        item.requirement_type == old.requirement_type
        for item, old in zip(kept, original, strict=True)
    )
    if same_priorities and all(weight is not None for weight in stored) and sum(stored) == 100:
        return stored
    if vacancy.weighting_mode == "MANUAL" and vacancy.weighting_rules.strip():
        try:
            configured = parse_manual_weights(vacancy.weighting_rules)
        except ATSError:
            configured = {}
        weights = [configured.get(item.name.casefold()) for item in kept]
        if all(weight is not None for weight in weights) and sum(weights) == 100:
            return weights
    return default_weights(kept)


def _mark_weights_edited(key):
    st.session_state[key] = True


def _reset_checklist_weights(key):
    st.session_state.pop(key, None)


def _active_summary(configuration):
    st.dataframe(
        pd.DataFrame([
            {"Requirement": c.name, "Priority": c.requirement_type.title(), "Weight (%)": c.weight}
            for c in configuration.criteria
        ]), hide_index=True, width="stretch",
    )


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
    records = [
        criterion_input(c).model_dump(mode="json")
        for c in without_redundant_category_rows(draft.criteria, vacancy.description)
    ]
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
    unsaved = cleaned != records or len(records) != len(draft.criteria)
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
