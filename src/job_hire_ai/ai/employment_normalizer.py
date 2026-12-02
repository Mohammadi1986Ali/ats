"""Conservative, source-grounded normalization of extracted CV job records.

A job is an employer + role, not a responsibility, CV bullet, or isolated
technology. Never manufacture an employer, title or dates when repairing the
output of a small local model.
"""
import copy
import re

from job_hire_ai.ai.cv_schemas import ClaimStatus, CVExtraction
from job_hire_ai.ai.literal_cv_fallback import employment_entries
from job_hire_ai.text_extraction import normalize_text

NORMALIZATION_VERSION = "employment-records-v4"
PLACEHOLDERS = {"", "unknown", "n/a", "none", "null", "not provided", "not specified"}


def _normalized(value):
    return " ".join(normalize_text(value or "").casefold().split())


def _is_title(value):
    if not isinstance(value, str) or not 2 <= len(value.strip()) <= 100:
        return False
    if _normalized(value) in PLACEHOLDERS:
        return False
    if any(char in value for char in "\n•"):
        return False
    if len(value.split()) > 12 or value.strip().endswith((".", ":", ";")):
        return False
    return True


def _is_employer(value):
    if not isinstance(value, str) or not 2 <= len(value.strip()) <= 100:
        return False
    if _normalized(value) in PLACEHOLDERS:
        return False
    if any(char in value for char in "\n•"):
        return False
    if len(value.split()) > 12 or value.strip().endswith((".", ":", ";")):
        return False
    return True


def _mentioned_in_source(value, source_segments):
    token = _normalized(value)
    if not token:
        return False
    # Avoid matching short partial words such as "in" inside "banking".
    pattern = re.compile(r"(?<!\w)" + re.escape(token) + r"(?!\w)")
    return any(pattern.search(_normalized(segment.text)) for segment in source_segments)


def normalize_employment(extraction: CVExtraction, source):
    """Keep only source-supported employer/role pairs; merge duplicated roles.

    A role may be mentioned across adjacent CV blocks. Do not require all
    dates to be present, but retain separate entries with conflicting dates,
    as those could represent distinct periods of employment.
    """
    payload = extraction.model_dump()
    original = payload["employment_history"]
    lines = [(line.strip(), "") for segment in source.segments
             for line in segment.text.splitlines() if line.strip()]
    headers = {(_normalized(employer[0]), _normalized(title[0]))
               for _, (employer, title, _, _, _) in employment_entries(lines)}
    known_employers = {employer for employer, _ in headers}
    known_titles = {title for _, title in headers}
    kept = []
    by_identity = {}
    dropped = 0
    merged = 0
    unsupported_dates = 0
    for row in original:
        employer = row.get("employer")
        title = row.get("job_title")
        if (
            not _is_employer(employer) or not _is_title(title)
            or not _mentioned_in_source(employer, source.segments)
            or not _mentioned_in_source(title, source.segments)
            or _normalized(employer) == _normalized(title)
        ):
            dropped += 1
            continue
        key = (_normalized(employer), _normalized(title))
        if key not in headers and key[0] in known_employers and key[1] in known_titles:
            dropped += 1
            continue
        for field in ("start_date", "end_date"):
            if row.get(field) and not _mentioned_in_source(row[field], source.segments):
                row[field] = None
                if field == "end_date":
                    row["currently_employed"] = None
                row["claim_status"] = ClaimStatus.UNCERTAIN
                unsupported_dates += 1
        old_index = next(
            (index for index in by_identity.get(key, []) if all(
                not (kept[index].get(field) and row.get(field)
                     and _normalized(kept[index][field]) != _normalized(row[field]))
                for field in ("start_date", "end_date")
            )), None,
        )
        if old_index is None:
            kept.append(copy.deepcopy(row))
            by_identity.setdefault(key, []).append(len(kept) - 1)
            continue
        saved = kept[old_index]
        merged += 1
        for field in ("start_date", "end_date", "employment_type", "currently_employed"):
            if saved.get(field) is None and row.get(field) is not None:
                saved[field] = row[field]
        for field in ("technologies", "responsibilities", "evidence"):
            for value in row.get(field) or []:
                if value not in saved[field]:
                    saved[field].append(value)
        if row.get("claim_status") == ClaimStatus.UNCERTAIN:
            saved["claim_status"] = ClaimStatus.UNCERTAIN
        saved["uncertainty"] = "; ".join(dict.fromkeys(
            text for text in (saved.get("uncertainty"), row.get("uncertainty")) if text
        ))[:2000]
    payload["employment_history"] = kept
    omitted_details = 0
    for row in kept:
        for field, limit in {"responsibilities": 30, "technologies": 40, "evidence": 800}.items():
            omitted_details += max(0, len(row[field]) - limit)
            row[field] = row[field][:limit]
    if dropped or merged or unsupported_dates:
        payload["extraction_warnings"] = payload["extraction_warnings"][:99] + [
            f"Employment record normalization: combined {merged} duplicate "
            f"role entries and excluded {dropped} incomplete/unsupported records. "
            f"Removed {unsupported_dates} dates absent from the source. "
            "Inspect the original CV for missing or ambiguous work history."
        ]
    if omitted_details:
        payload["extraction_warnings"] = payload["extraction_warnings"][:99] + [
            "Some merged employment details exceed the profile limit. Read the original CV."
        ]
    return CVExtraction.model_validate(payload)
