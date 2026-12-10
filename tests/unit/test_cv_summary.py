from job_hire_ai.cv_summary import cv_summary_html, cv_summary_warnings


def test_quick_scan_keeps_warnings_out_of_the_default_summary():
    warning = "PARTIAL DETERMINISTIC EXTRACTION (FAST 1B MODE): technical explanation"
    diagnostics = [warning, "technical_skills.0: uncertain source information."]
    payload = {
        "extraction_warnings": [warning],
        "employment_history": [{
            "job_title": "Backend engineer", "employer": "A & B",
            "start_date": "2021", "currently_employed": True,
        }],
        "technical_skills": [
            {"name": name, "claim_status": "UNCERTAIN", "uncertainty": "<script>unsafe</script>"}
            for name in ("Java", "Docker", "Git")
        ],
        "education": [],
        "certifications": [],
    }
    warnings = cv_summary_warnings(payload, diagnostics)
    assert warnings == tuple(diagnostics)
    html = cv_summary_html(payload, warnings)
    assert html.index("Quick scan only") < html.index("Work history")
    assert html.count("Experience and proficiency are not confirmed.") == 1
    assert "A &amp; B" in html and "2021 – Present" in html
    assert "1B MODE" not in html and "technical_skills.0" not in html and "unsafe" not in html
    assert "Education" not in html and "Certifications" not in html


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
