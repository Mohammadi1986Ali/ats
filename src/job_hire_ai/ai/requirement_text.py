"""Identify standalone statements that explicitly waive a qualification."""

import re

_ABSENCE = re.compile(
    r"(?:no (?:specific |mandatory |required )?"
    r"(?:skills?|qualifications?|(?:skill |job )?requirements?|experience)"
    r"(?: (?:are |is )?(?:required|needed|specified|listed|defined|stated))?|none required)"
)


def declares_no_requirements(text: str) -> bool:
    """Match the whole statement, not a clause beside a real qualification."""
    normalized = " ".join(text.casefold().split()).strip(" -–—•*:#.!?;")
    return _ABSENCE.fullmatch(normalized) is not None


def is_absence_criterion(criterion) -> bool:
    return any(declares_no_requirements(text) for text in (
        criterion.name, criterion.description, criterion.source_excerpt,
    ))
