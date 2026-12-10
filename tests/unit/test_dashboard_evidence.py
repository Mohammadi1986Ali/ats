"""CV evidence previews keep every literal excerpt and its source."""

from job_hire_ai.dashboard_ui import _quote_list


def test_short_evidence_never_needs_expanding():
    assert _quote_list([]) == "—"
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
    assert "Show 1 more excerpt<" in _quote_list(quotes[:3])
