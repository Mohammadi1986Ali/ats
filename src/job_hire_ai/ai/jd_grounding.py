"""Conservative source checks before AI-extracted requirements become scoreable."""

import re

from job_hire_ai.ai.literal_cv_fallback import KNOWN_TERMS
from job_hire_ai.ai.schemas import Category, ExtractedCriterion, RequirementType, verify_evidence

TECH_LABELS = {"technical skills", "skills", "technologies", "technology stack", "tech stack"}
_TECH = re.compile(
    r"(?<![\w+#])(?:"
    + "|".join(re.escape(term) for term in sorted(KNOWN_TERMS, key=len, reverse=True))
    + r")(?![\w+#])", re.I,
)
_REQUIRED = re.compile(r"\b(?:requir(?:e|es|ed)|must(?:[- ]have)?|mandatory|essential)\b", re.I)
_PREFERRED = re.compile(
    r"\b(?:preferred|prefer|desirable|nice[- ]to[- ]have|a plus|an advantage|optional)\b", re.I,
)
_WAIVED = re.compile(
    r"\b(?:not (?:strictly )?(?:required|necessary|needed|mandatory|essential|preferred)|"
    r"no\b[^.;\n]*\b(?:required|necessary|needed|mandatory)|"
    r"do(?:es)? not require|need not|without (?:requiring|prior))\b", re.I,
)
_ALTERNATIVE = re.compile(r"\b(?:or|either|one of)\b|\s/\s", re.I)
_REQUIRED_HEADINGS = {
    "requirements", "required", "required skills", "required qualifications",
    "minimum qualifications", "must have", "must-have",
}
_PREFERRED_HEADINGS = {
    "preferred", "preferred skills", "preferred qualifications", "nice to have",
    "nice-to-have", "desirable skills", "optional skills",
}


def source_parts(description):
    """Yield short contiguous quotes with nearby priority, never spanning sections."""
    heading = RequirementType.UNCLEAR
    for line in description.splitlines():
        content = line.strip(" \t•*-")
        label = content.rstrip(":").casefold()
        if label in _REQUIRED_HEADINGS:
            heading = RequirementType.REQUIRED
            continue
        if label in _PREFERRED_HEADINGS:
            heading = RequirementType.PREFERRED
            continue
        if not content:
            continue
        if content.endswith(":"):
            heading = RequirementType.UNCLEAR
            continue
        for part in re.split(r"(?<=[.!?;])\s+", content):
            if part:
                yield part, priority(part, heading)


def priority(text, heading=RequirementType.UNCLEAR):
    """None means waived, while UNCLEAR means insufficient or conflicting wording."""
    if _WAIVED.search(text):
        return None
    required, preferred = bool(_REQUIRED.search(text)), bool(_PREFERRED.search(text))
    if required and preferred:
        return RequirementType.UNCLEAR
    if required:
        return RequirementType.REQUIRED
    if preferred:
        return RequirementType.PREFERRED
    return heading


def technology_matches(text):
    return list(_TECH.finditer(text))


def independent_criteria_needed(name, description, source_excerpt):
    """Catch bundles without splitting legitimate alternatives or losing qualifiers."""
    if name.strip().casefold() in TECH_LABELS:
        return True
    in_name = technology_matches(name)
    if len({match.group().casefold() for match in in_name}) > 1:
        return True
    if _ALTERNATIVE.search(source_excerpt) and len(technology_matches(source_excerpt)) > 1:
        return True
    name_terms = {match.group().casefold() for match in in_name}
    description_terms = {match.group().casefold() for match in technology_matches(description)}
    return bool(name_terms and len(description_terms) > 1 and description_terms - name_terms)


def _literal_list(text):
    """Recognize only plain, affirmative lists of known technologies."""
    text = text.strip().rstrip(".")
    for marker in (_REQUIRED, _PREFERRED):
        text = marker.sub("", text)
    text = re.sub(r"\b(?:is|are)\s*$", "", text.strip()).strip(" :")
    matches = technology_matches(text)
    if not matches:
        return []
    remainder = _TECH.sub("", text)
    if re.fullmatch(r"(?:\s|,|&|\band\b)*", remainder, re.I):
        return [match.group() for match in matches]
    return []


_GENERIC_LABELS = TECH_LABELS | {category.value.casefold() for category in Category}


def without_redundant_category_rows(criteria, description):
    """Drop a category label only when the same literal skill is already represented."""
    rows = list(criteria)
    specific = set()
    for row in rows:
        terms = _literal_list(row.source_excerpt)
        if (len(terms) == 1 and priority(row.source_excerpt) is not None
                and row.name.strip().casefold() == terms[0].casefold()
                and verify_evidence(row.source_excerpt, description) == "VERIFIED"):
            specific.add(row.source_excerpt.strip().casefold())
    return [
        row for row in rows
        if not (row.name.strip().casefold() in _GENERIC_LABELS
                and row.source_excerpt.strip().casefold() in specific
                and verify_evidence(row.source_excerpt, description) == "VERIFIED")
    ]


def ground_criteria(criteria, description):
    """Recover clear lists and keep uncertain model proposals in the draft."""
    parts = list(source_parts(description))
    literal = {}
    waived = set()
    conflicts = set()
    for part, kind in parts:
        if kind is None:
            waived.update(match.group().casefold() for match in technology_matches(part))
            continue
        names = _literal_list(part)
        for name in names:
            key = name.casefold()
            if key in conflicts:
                continue
            if key not in literal or (
                literal[key].requirement_type == RequirementType.UNCLEAR
                and kind != RequirementType.UNCLEAR
            ):
                simple = len(names) == 1
                literal[key] = ExtractedCriterion(
                    name=name, category=Category.TECHNICAL_SKILLS, description=name,
                    requirement_type=kind, source_excerpt=part if simple else name,
                    extraction_notes="Technology stated in the job description.",
                    uncertainty=("Required or preferred is not stated clearly."
                                 if kind == RequirementType.UNCLEAR else ""),
                )
            elif kind != RequirementType.UNCLEAR and literal[key].requirement_type != kind:
                conflicts.add(key)
                literal[key] = literal[key].model_copy(update={
                    "requirement_type": RequirementType.UNCLEAR,
                    "uncertainty": "The job description gives conflicting priorities.",
                })

    for name in waived & literal.keys():
        if literal[name].requirement_type in {RequirementType.REQUIRED, RequirementType.UNCLEAR}:
            del literal[name]
    # On a plain skill list, exact source tokens beat definitions the model invented.
    # Do not let an invented quote crowd out a literal row or add a new criterion.
    bare_list = bool(literal) and bool(parts) and all(
        kind == RequirementType.UNCLEAR
        and len(part.split()) <= 4
        and not part.endswith((".", "!", "?", ";"))
        and re.fullmatch(r"[\w +#./-]+", part)
        for part, kind in parts
    )
    grounded, represented = [], set()
    for row in criteria:
        if verify_evidence(row.source_excerpt, description) != "VERIFIED":
            if not bare_list and row.name.casefold() not in literal:
                grounded.append(row)
            continue
        quoted_parts = [(part, kind) for part, kind in parts if row.source_excerpt in part]
        relevant = [kind for _, kind in quoted_parts]
        # An exact quote can span a list; it doesn't justify a generic umbrella criterion.
        if row.category == Category.TECHNICAL_SKILLS and independent_criteria_needed(
            row.name, row.description, row.source_excerpt,
        ):
            from_quote = {
                name.casefold() for part in row.source_excerpt.splitlines()
                for name in _literal_list(part.strip(" \t•*-"))
            }
            from_summary = {name.casefold() for name in _literal_list(row.description)}
            tokens = from_quote | from_summary
            if (from_quote and len(tokens) > 1 and tokens.issubset(literal)
                    and not _ALTERNATIVE.search(row.source_excerpt)):
                continue  # The independent literal rows are added below.
            grounded.append(row.model_copy(update={
                "requirement_type": RequirementType.UNCLEAR,
                "uncertainty": "Split independent skills or clarify an alternative before scoring.",
            }))
            continue
        if relevant and all(kind is None for kind in relevant):
            continue
        supported = set(relevant)
        kind = next(iter(supported)) if len(supported) == 1 else RequirementType.UNCLEAR
        if kind is None:
            continue
        if row.name.casefold() in waived and kind != RequirementType.PREFERRED:
            continue
        if row.category == Category.TECHNICAL_SKILLS:
            named = {match.group().casefold() for match in technology_matches(row.name)}
            quoted = {
                match.group().casefold() for part, _ in quoted_parts
                for match in technology_matches(part)
            }
            if (named and not named.issubset(quoted)) or any(
                _ALTERNATIVE.search(part) and len(technology_matches(part)) > 1
                for part, _ in quoted_parts
            ):
                kind = RequirementType.UNCLEAR
        # A name copied from an unstructured bare line is not a job qualification
        # unless a section or the line states it, or it is a supported technical token.
        if (
            " ".join(row.name.casefold().split()) in row.source_excerpt.casefold().splitlines()[0]
            and len(row.source_excerpt.split()) <= 4
            and kind == RequirementType.UNCLEAR and row.name.casefold() not in literal
            and not technology_matches(row.source_excerpt)
        ):
            continue
        row = row.model_copy(update={
            "requirement_type": kind,
            "uncertainty": (
                row.uncertainty or "Required or preferred is not stated clearly."
                if kind == RequirementType.UNCLEAR else row.uncertainty
            ),
        })
        grounded.append(row)
        represented.add(row.name.casefold())
    grounded.extend(row for name, row in literal.items() if name not in represented)
    return without_redundant_category_rows(grounded, description)[:50]
