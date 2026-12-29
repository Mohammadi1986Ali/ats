"""Publish only a complete job. Incomplete forms are stored separately."""

import json

import pandas as pd
import streamlit as st
from pydantic import ValidationError

from job_hire_ai.ai.jd_grounding import technology_matches
from job_hire_ai.ai.schemas import Category, CriterionInput
from job_hire_ai.errors import ATSError
from job_hire_ai.services.criteria_service import criterion_input, description_hash
from job_hire_ai.services.vacancy_service import validate_job_criteria

DEFAULT_PRIORITY = "Required"
PRIORITIES = {"Required": "REQUIRED", "Preferred": "PREFERRED"}
PRIORITY_LABELS = {value: name for name, value in PRIORITIES.items()}
COLUMNS = ("Requirement", "Priority", "Weight (%)", "Quote from job description")


def form_state(ats, prefix, vacancy=None):
    key = f"{prefix}_form_state"
    if key not in st.session_state:
        saved = ats.vacancies.load_form(vacancy.id if vacancy else None)
        st.session_state[key] = saved or {
            "title": vacancy.title if vacancy else "",
            "department": (vacancy.department or "") if vacancy else "",
            "description": vacancy.description if vacancy else "",
            "rows": [],
            "metadata": {},
        }
    return st.session_state[key]


def clear_form_widgets(prefix):
    st.session_state.pop(f"{prefix}_form_state", None)


def _criterion_record(row):
    return dict(zip(COLUMNS, (
        row.name, PRIORITY_LABELS.get(row.requirement_type, DEFAULT_PRIORITY),
        row.weight, row.source_excerpt,
    ), strict=True))


def _form_criteria(records, metadata):
    rows = []
    for order, entry in enumerate(records, 1):
        name = (entry.get("Requirement") or "").strip()
        quote = (entry.get("Quote from job description") or "").strip()
        priority = entry.get("Priority")
        weight = entry.get("Weight (%)")
        if not (name or quote or weight is not None):
            continue
        prior = metadata.get(name.casefold(), {})
        category = Category.TECHNICAL_SKILLS if technology_matches(name) else Category.OTHER
        rows.append(CriterionInput(
            name=name,
            category=prior.get("category", category),
            description=prior.get("description", name),
            requirement_type=PRIORITIES.get(priority or DEFAULT_PRIORITY, "UNCLEAR"),
            source_excerpt=quote,
            weight=weight,
            display_order=order,
        ))
    return rows


def _initial_editor_rows(state, approved):
    if state.get("rows_initialized") or not approved:
        return
    values = [criterion_input(row) for row in approved.criteria]
    state["rows"] = [_criterion_record(row) for row in values]
    state["metadata"] = {row.name.casefold(): row.model_dump(mode="json") for row in values}
    state["rows_initialized"] = True


def _replace_suggestions(ats, prefix, description, state):
    try:
        with st.spinner("Looking for requirements in the job description…"):
            suggestions = ats.job_analysis.suggest_for_form(description)
    except ATSError as exc:
        st.warning(f"Couldn’t suggest criteria: {exc} You can add them below.")
    else:
        if not suggestions:
            st.warning("No requirements found. Add clear requirements to the description.")
            return
        state["rows"] = [_criterion_record(row) for row in suggestions]
        state["metadata"] = {
            row.name.casefold(): row.model_dump(mode="json") for row in suggestions
        }
        state["rows_initialized"] = True
        state["generation"] = state.get("generation", 0) + 1
        st.rerun()


def job_criteria_editor(ats, prefix, description, state, approved=None):
    st.subheader("Scoring criteria")
    st.caption("Add each requirement separately. Use the exact wording as evidence.")
    _initial_editor_rows(state, approved)
    # Retain row edits before replacing suggestions. Changing the description alone
    # never silently discards them; old evidence is checked against the new text.
    can_suggest = bool(description.strip()) and len(description) <= 100000
    replace = st.button(
        "Replace with suggestions" if state["rows"] else "Suggest criteria",
        disabled=not can_suggest, key=f"{prefix}_suggest",
    )
    if replace:
        _replace_suggestions(ats, prefix, description.strip(), state)

    # Older saved forms may contain the former priority placeholder. Default it
    # in the editor without changing any published criteria or the extraction rules.
    frame = pd.DataFrame(state["rows"], columns=COLUMNS)
    frame["Priority"] = frame["Priority"].map(
        lambda priority: priority if priority in PRIORITIES else DEFAULT_PRIORITY,
    ).astype("string")
    frame["Weight (%)"] = pd.to_numeric(frame["Weight (%)"], errors="coerce").astype("Int64")
    edited = st.data_editor(
        frame, hide_index=True, num_rows="dynamic", width="stretch",
        key=f"{prefix}_criteria_{state.get('generation', 0)}",
        column_config={
            "Requirement": st.column_config.TextColumn(required=True, max_chars=200),
            "Priority": st.column_config.SelectboxColumn(
                options=list(PRIORITIES), required=True, default=DEFAULT_PRIORITY,
            ),
            "Weight (%)": st.column_config.NumberColumn(min_value=0, max_value=100, step=1),
            "Quote from job description": st.column_config.TextColumn(max_chars=3000),
        },
    )
    records = edited.astype(object).where(edited.notna(), None).to_dict("records")
    st.caption(f"Weight assigned: {sum(item['Weight (%)'] or 0 for item in records)} of 100%")
    try:
        criteria = _form_criteria(records, state["metadata"])
        validate_job_criteria(description.strip(), criteria)
    except ValidationError:
        st.caption("Each row needs a requirement, priority, whole-number weight and quote.")
        return records, None, False
    except ATSError as exc:
        st.caption(str(exc))
        return records, None, False

    fingerprint = description_hash(
        description.strip() + json.dumps(records, ensure_ascii=False, sort_keys=True)
    )
    confirmed = st.checkbox(
        "I confirm these criteria for scoring.", key=f"{prefix}_confirm_{fingerprint}",
    )
    return records, criteria, confirmed
