"""Readable projection of the effective CV profile, not a match decision."""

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
        return ""
    content = f"<strong>{escape(title or subtitle)}</strong>"
    if title and subtitle:
        content += f"<small>{escape(subtitle)}</small>"
    if record.get("claim_status") == "UNCERTAIN":
        note = _text(record.get("uncertainty"))
        text = f"Needs verification: {note}" if note else "Needs verification"
        content += f'<span class="ats-summary-uncertain">{escape(text)}</span>'
    return f"<li>{content}</li>"


def cv_summary_html(payload, stored_warnings=()):
    warnings = dict.fromkeys(
        warning for item in (*stored_warnings, *(payload.get("extraction_warnings") or ()))
        if (warning := _text(item))
    )
    blocks = []
    if warnings:
        messages = "".join(f"<li>{escape(warning)}</li>" for warning in warnings)
        blocks.append(
            '<section class="ats-summary-warning"><h4>Extraction warnings</h4>'
            f"<ul>{messages}</ul></section>"
        )
    sections = []
    for field, label, title_keys, detail_keys in SECTIONS:
        items = "".join(
            _entry(record, field, title_keys, detail_keys)
            for record in payload.get(field) or () if isinstance(record, dict)
        )
        if items:
            layout = "ats-summary-skills" if field == "technical_skills" else "ats-summary-entries"
            sections.append(f'<section><h4>{label}</h4><ul class="{layout}">{items}</ul></section>')
    if not sections:
        sections.append("<p>No CV details were extracted. Check the original CV.</p>")
    return f'<div class="ats-cv-summary">{"".join(blocks + sections)}</div>'
