"""Readable projection of the effective CV profile, not a match decision."""

import re
from collections import defaultdict
from html import escape

# Display only named, reviewer-facing fields. The full profile remains available as JSON.
SECTIONS = (
    ("employment_history", "Work history", ("job_title", "employer"), ("employment_type",)),
    ("technical_skills", "Technical skills", ("name",), ("category",)),
    ("education", "Education", ("degree", "field_of_study"), ("institution",)),
    ("certifications", "Certifications", ("name",), ("issuer", "date")),
    ("projects", "Projects", ("project_name",), ("description",)),
    ("language_skills", "Languages", ("language",), ("proficiency",)),
    ("relevant_domain_experience", "Domain experience", ("information",), ()),
    ("availability", "Availability", ("information",), ()),
    ("location_information", "Location information", ("information",), ()),
    ("additional_job_relevant_information", "Other job-relevant information", ("information",), ()),
)


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _join(values):
    return " · ".join(dict.fromkeys(value for value in values if value))


def _dates(record, end_key):
    start, end = _text(record.get("start_date")), _text(record.get(end_key))
    if not end and record.get("currently_employed") is True:
        end = "Present"
    if start and end:
        return f"{start} – {end}"
    if start:
        return f"From {start}"
    return end


def _entry(record, field, title_keys, detail_keys):
    title = _join(_text(record.get(key)) for key in title_keys)
    details = [_text(record.get(key)) for key in detail_keys]
    if field == "employment_history":
        details.append(_dates(record, "end_date"))
    elif field == "education":
        details.append(_dates(record, "graduation_date"))
    subtitle = _join(details)
    if not title and not subtitle:
        return None
    content = f"<strong>{escape(title or subtitle)}</strong>"
    if title and subtitle:
        content += f"<small>{escape(subtitle)}</small>"
    return content, record.get("claim_status") == "UNCERTAIN"


def cv_summary_warnings(payload, stored_warnings=()):
    return tuple(dict.fromkeys(
        warning for item in (*stored_warnings, *(payload.get("extraction_warnings") or ()))
        if (warning := _text(item))
    ))


def _is_partial(warning):
    return warning.upper().startswith("PARTIAL DETERMINISTIC EXTRACTION")


def cv_summary_html(payload, warnings=()):
    blocks = []
    if warnings:
        partial = any(_is_partial(warning) for warning in warnings)
        title = "Quick scan only" if partial else "Some details need checking"
        message = (
            "This summary may miss jobs, dates, or other details. Check the original CV."
            if partial else "Compare unclear entries with the original CV before relying on them."
        )
        blocks.append(
            f'<section class="ats-summary-warning"><h4>{title}</h4>'
            f"<p>{message}</p></section>"
        )
    sections = []
    for field, label, title_keys, detail_keys in SECTIONS:
        entries = [
            entry for record in payload.get(field) or () if isinstance(record, dict)
            if (entry := _entry(record, field, title_keys, detail_keys)) is not None
        ]
        if not entries:
            continue
        skills = field == "technical_skills"
        all_uncertain = all(uncertain for _, uncertain in entries)
        note = ""
        if all_uncertain:
            text = (
                "Mentioned in the CV. Experience and proficiency are not confirmed."
                if skills else "Check these entries against the original CV."
            )
            note = f'<p class="ats-summary-section-note">{text}</p>'
        check = '<span class="ats-summary-uncertain">Check CV</span>'
        items = "".join(
            f'<li>{content}{check if uncertain and not all_uncertain else ""}</li>'
            for content, uncertain in entries
        )
        layout = "ats-summary-skills" if skills else "ats-summary-entries"
        sections.append(
            f'<section><h4>{label}</h4>{note}<ul class="{layout}">{items}</ul></section>'
        )
    if not sections:
        sections.append("<p>No CV details were extracted. Check the original CV.</p>")
    return f'<div class="ats-cv-summary">{"".join(blocks + sections)}</div>'


DIAGNOSTIC_LABELS = {
    "employment_history": ("work entry", "work entries"),
    "technical_skills": ("skill", "skills"),
    "education": ("education entry", "education entries"),
    "certifications": ("certification", "certifications"),
    "projects": ("project", "projects"),
    "language_skills": ("language entry", "language entries"),
    "relevant_domain_experience": ("domain experience entry", "domain experience entries"),
    "availability": ("availability entry", "availability entries"),
    "location_information": ("location entry", "location entries"),
    "additional_job_relevant_information": ("other entry", "other entries"),
}


def cv_diagnostic_notes(warnings):
    """Explain extraction flags without treating them as match or scoring results."""
    if not warnings:
        return ["No extraction warnings were recorded."]

    flagged = defaultdict(set)
    partial = False
    for warning in warnings:
        if _is_partial(warning):
            partial = True
        match = re.match(r"^([a-z_]+)\.(\d+)(?:\.[^:]*)?:", warning)
        if match and match[1] in DIAGNOSTIC_LABELS:
            flagged[match[1]].add(int(match[2]))

    notes = []
    if partial:
        notes.append("A quick scan was used, so some jobs, dates, or skills may be missing.")
    for field, (singular, plural) in DIAGNOSTIC_LABELS.items():
        count = len(flagged[field])
        if not count:
            continue
        if field == "technical_skills":
            noun, verb = (singular, "needs") if count == 1 else (plural, "need")
            notes.append(
                f"{count} {noun} {verb} checking. A mention alone doesn’t confirm proficiency."
            )
        else:
            noun, verb = (singular, "needs") if count == 1 else (plural, "need")
            notes.append(f"{count} {noun} {verb} checking against the original CV.")
    if not notes:
        notes.append("The scan flagged details to check against the original CV.")
    return notes
