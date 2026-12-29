"""CV evidence previews keep every literal excerpt and its source."""

from job_hire_ai.dashboard_ui import _match_findings, _quote_list, _requirement_block


def test_short_evidence_never_needs_expanding():
    assert "No CV excerpt available." in _quote_list([])
    quotes = [
        {"source_excerpt": "Java and <Spring>", "page_number": 2},
        {"source_excerpt": "Kafka", "source_reference": "Paragraph 4"},
    ]
    assert "<details" not in _quote_list(quotes[:1])
    html = _quote_list(quotes)
    assert "<details" not in html
    assert "Java and &lt;Spring&gt;" in html
    assert "<small>CV page 2</small>" in html
    assert "<small>Paragraph 4</small>" in html


def test_preview_prefers_distinct_context_and_keeps_remaining_quotes_expandable():
    summary = "Developed payment APIs with Java and Spring Boot for the billing team."
    project = "Used Java to migrate the bank's overnight settlements to event processing."
    quotes = [
        {"source_excerpt": "Java", "page_number": 1},
        {"source_excerpt": summary, "page_number": 2},
        {"source_excerpt": summary.upper(), "page_number": 3},
        {"source_excerpt": project, "page_number": 4},
    ]
    preview, more = _quote_list(quotes).split('<details class="ats-more-evidence">')
    assert preview.count("<li>") == more.count("<li>") == 2
    assert "CV page 2" in preview and "CV page 4" in preview
    assert "CV page 1" in more and "CV page 3" in more
    assert "Show 2 more excerpts" in more
    assert "Hide 2 excerpts" in more
    preview, more = _quote_list(quotes[:3]).split('<details class="ats-more-evidence">')
    assert preview.count("<li>") == 1
    assert "Show 2 more excerpts" in more
    assert "CV page 1" in more and "CV page 3" in more


def test_clear_citations_are_shown_first_and_cutoffs_are_marked():
    quotes = [
        {"source_excerpt": "Specializing in Java development, with a strong", "page_number": 1},
        {"source_excerpt": "Used Java SE/EE, object-oriented programming,", "page_number": 2},
        {
            "source_excerpt": "Built payment services in Java.\nMaintained automated tests.",
            "page_number": 3,
        },
        {"source_excerpt": "Database: MSSQL, Oracle, PostgreSQL, MongoDB", "page_number": 4},
    ]
    preview, more = _quote_list(quotes).split('<details class="ats-more-evidence">')
    assert "CV page 3" in preview and "CV page 4" in preview
    assert "CV page 1" in more and "CV page 2" in more
    assert 'programming<span aria-label="excerpt continues">…</span>' in more
    assert 'with a strong<span aria-label="excerpt continues">…</span>' in more
    assert "Built payment services in Java. Maintained automated tests." in preview
    assert "PostgreSQL, MongoDB" in preview and "excerpt continues" not in preview
    assert quotes[1]["source_excerpt"].endswith(",")


def test_weight_match_and_points_are_distinct_fields_in_the_header():
    # A display-only change must use the recorded points, not compute them from the match.
    card = _requirement_block("Java <JVM>", 15, "EVIDENCED", 10, details=())
    header = card.split("</header>")[0]
    assert "<h4>Java &lt;JVM&gt;</h4>" in header
    assert "<dt>Weight</dt><dd>15%</dd>" in header
    assert "<dt>Match</dt>" in header and "Verified evidence" in header
    assert "<dt>Points earned</dt><dd>10 / 15</dd>" in header


def test_match_filter_prioritizes_unverified_and_keeps_absent_evidence_distinct():
    findings = [
        {"name": "Java", "evidence_status": "EVIDENCED"},
        {"name": "Python", "evidence_status": "NOT_EVIDENCED"},
        {"name": "Docker", "evidence_status": "REVIEW_REQUIRED"},
        {"name": "Redis", "evidence_status": "EVIDENCED"},
    ]
    def names(selected):
        return [row["name"] for row in _match_findings(
            findings, status_field="evidence_status", selected=selected,
        )]
    assert names("All") == ["Docker", "Python", "Java", "Redis"]
    assert names("Unverified") == ["Docker"]
    assert names("No evidence") == ["Python"]
    assert names("Verified") == ["Java", "Redis"]
    assert findings[0]["name"] == "Java"
    assert "ats-requirement-unverified" in _requirement_block(
        "Docker", 20, "REVIEW_REQUIRED", 0, details=(),
    )


def test_excerpt_markers_use_original_sentence_context_without_changing_quotes():
    source = {
        "pdf:p1:block1": (
            "Built applications for high-demand environments. Solid foundation in Java SE/EE, "
            "object-oriented programming, and automated testing."
        ),
        "pdf:p1:block2": (
            "As a Java Developer, I was responsible for maintaining Core Banking\n"
            "solutions aligned with business needs, leveraging Java SE/EE technologies."
        ),
        "pdf:p1:block3": "Senior Java Developer\n• Tech Stack: Java, Kafka\n• Cloud: Docker",
    }
    quotes = [
        {"source_excerpt": "high-demand environments. Solid foundation in Java SE/EE, "
         "object-oriented programming,", "source_reference": "pdf:p1:block1", "page_number": 1},
        {"source_excerpt": "As a Java Developer, I was responsible for maintaining Core Banking",
         "source_reference": "pdf:p1:block2", "page_number": 1},
        {"source_excerpt": "solutions aligned with business needs, leveraging Java SE/EE "
         "technologies.", "source_reference": "pdf:p1:block2", "page_number": 1},
        {"source_excerpt": "Senior Java Developer", "source_reference": "pdf:p1:block3",
         "page_number": 1},
        {"source_excerpt": "• Tech Stack: Java, Kafka", "source_reference": "pdf:p1:block3",
         "page_number": 1},
    ]
    html = _quote_list(quotes, source)
    assert 'preceding context omitted">…</span> high-demand environments.' in html
    assert 'programming<span aria-label="excerpt continues">…</span>' in html
    assert 'Core Banking<span aria-label="excerpt continues">…</span>' in html
    assert 'preceding context omitted">…</span> solutions aligned' in html
    assert 'technologies.</blockquote>' in html
    assert '<blockquote>Senior Java Developer</blockquote>' in html
    assert '<blockquote>• Tech Stack: Java, Kafka</blockquote>' in html
    assert quotes[0]["source_excerpt"].endswith("programming,")
