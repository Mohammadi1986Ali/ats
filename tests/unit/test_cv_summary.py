from job_hire_ai.cv_summary import cv_diagnostic_notes, cv_summary_html, cv_summary_warnings


def test_quick_scan_keeps_warnings_out_of_the_default_summary():
    warning = "PARTIAL DETERMINISTIC EXTRACTION (FAST 1B MODE): technical explanation"
    diagnostics = [warning, "technical_skills.0: uncertain source information."]
    payload = {
        "extraction_warnings": [warning],
        "employment_history": [{
            "job_title": "Backend engineer", "employer": "A & B",
            "start_date": "2021", "currently_employed": True, "claim_status": "UNCERTAIN",
        }],
        "technical_skills": [
            {"name": name, "claim_status": "UNCERTAIN", "uncertainty": "<script>unsafe</script>"}
            for name in ("Java", "Docker", "Git")
        ],
        "education": [{"degree": "MSc", "claim_status": "UNCERTAIN"}],
        "certifications": [],
    }
    warnings = cv_summary_warnings(payload, diagnostics)
    assert warnings == tuple(diagnostics)
    html = cv_summary_html(payload, warnings)
    notice = "This summary may be incomplete. See the Original CV tab."
    assert html.index(notice) < html.index("Work history")
    assert "Quick scan only" not in html
    assert "Mentioned in the CV" not in html
    assert "Check these entries against the original CV" not in html
    assert html.count("ats-summary-warning") == 1
    assert "A &amp; B" in html and "2021 – Present" in html
    assert "1B MODE" not in html and "technical_skills.0" not in html and "unsafe" not in html
    assert "Education" in html and "MSc" in html and "Certifications" not in html


def test_fully_uncertain_section_has_one_notice_even_without_extraction_warnings():
    html = cv_summary_html({"technical_skills": [{"name": "Java", "claim_status": "UNCERTAIN"}]})
    assert html.count("ats-summary-warning") == 1
    assert "Mentioned in the CV" not in html
    assert "Java" in html


def test_mixed_section_flags_only_uncertain_entries_and_escapes_text():
    html = cv_summary_html({"language_skills": [
        {"language": "<English>", "claim_status": "SUPPORTED"},
        {"language": "Dutch", "claim_status": "UNCERTAIN"},
    ]})
    assert "&lt;English&gt;" in html
    assert "Dutch</strong><span" in html
    assert html.count(">Check CV<") == 1


def test_empty_summary_points_to_original_cv_without_claiming_absence():
    assert "No CV details were extracted. Check the original CV." in cv_summary_html({})

def test_plain_diagnostics_count_distinct_records_not_duplicate_warnings():
    warnings = [
        "PARTIAL DETERMINISTIC EXTRACTION (FAST 1B MODE): example diagnostic.",
        "technical_skills.0: uncertain source information.",
        "technical_skills.0: ambiguous evidence.",
        "technical_skills.1.name: ambiguous evidence.",
        "employment_history.2: uncertain source information.",
    ]
    assert cv_diagnostic_notes(warnings) == [
        "A quick scan was used, so some jobs, dates, or skills may be missing.",
        "1 work entry needs checking against the original CV.",
        "2 skills need checking. A mention alone doesn’t confirm proficiency.",
    ]


def test_plain_diagnostics_handle_no_warnings_and_unclassified_warnings():
    assert cv_diagnostic_notes([]) == ["No extraction warnings were recorded."]
    assert cv_diagnostic_notes(["Parser note"]) == [
        "The scan flagged details to check against the original CV."
    ]
