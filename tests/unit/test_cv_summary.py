from job_hire_ai.cv_summary import cv_summary_html


def test_summary_escapes_text_hides_empty_sections_and_places_unique_warnings_first():
    html = cv_summary_html({
        "extraction_warnings": ["Check <page 2>"],
        "employment_history": [{
            "job_title": "Backend engineer", "employer": "A & B",
            "start_date": "2021", "currently_employed": True,
        }],
        "technical_skills": [{
            "name": "Java", "claim_status": "UNCERTAIN", "uncertainty": "<script>unsafe</script>",
        }],
        "education": [],
        "certifications": [],
    }, ["Check <page 2>"])
    assert html.index("Extraction warnings") < html.index("Work history")
    assert html.count("Check &lt;page 2&gt;") == 1
    assert "A &amp; B" in html and "2021 – Present" in html
    assert "Needs verification: &lt;script&gt;unsafe&lt;/script&gt;" in html
    assert "Education" not in html and "Certifications" not in html


def test_empty_summary_points_to_original_cv_without_claiming_absence():
    assert "No CV details were extracted. Check the original CV." in cv_summary_html({})
