"""Phase 4.1 HR review: read-only projections and existing ATS integration."""
from types import SimpleNamespace

from job_hire_ai.hr_review_ui import (
    criterion_details,
    evidence_choice_label,
    evidence_groups,
    evidence_record_label,
    grouped_evidence_label,
    requirement_evidence,
    review_summary,
)
from tests.test_job_matching import approve_criteria, make_data


def test_review_summary_does_not_invent_score_or_decision():
    docs = [{
        "CV": 8, "Application": 3, "Filename": "candidate.pdf",
        "SCORING": "COMPLETED",
    }]
    result = review_summary(docs, {}, {}, 75, 45)
    assert result[0]["Evidence score"] is None
    assert result[0]["Classification"] == "Not scored"
    assert result[0]["Llama status"] == "Not evaluated"
    assert not any("Decision" in key for key in result[0])


def test_review_summary_keeps_failed_llama_distinct_from_rule_score():
    docs = [{
        "CV": 8, "Application": 3, "Filename": "candidate.pdf",
        "SCORING": "COMPLETED",
    }]
    outcome = SimpleNamespace(status="FAILED", score=None, review_weight=None)
    rule = SimpleNamespace(documented_weight=42, review_weight=58)
    row = review_summary(docs, {8: outcome}, {8: rule}, 75, 45)[0]
    assert row["Evidence score"] == 42
    assert row["Classification"] == "Weak"
    assert row["Scoring source"] == "Literal evidence"
    assert row["Llama status"] == "FAILED"


def test_review_summary_uses_completed_llama_score():
    docs = [{
        "CV": 9, "Application": 4, "Filename": "applicant.docx",
        "SCORING": "COMPLETED",
    }]
    outcome = SimpleNamespace(status="COMPLETED", score=86, review_weight=14)
    row = review_summary(docs, {9: outcome}, {}, 75, 45)[0]
    assert row["Evidence score"] == 86
    assert row["Classification"] == "Good"
    assert row["Scoring source"] == "Llama + evidence"


def test_criterion_details_keep_citations_and_missing_evidence_visible():
    rows = criterion_details([
        {
            "criterion": "Java", "weight": 15, "status": "EVIDENCED",
            "reason": "Direct quotation",
            "evidence": [{
                "source_reference": "pdf:p1:block5",
                "page_number": 1, "source_excerpt": "Java",
            }],
        },
        {
            "name": "Redis", "status": "REVIEW_REQUIRED", "evidence": [],
        },
    ])
    assert rows[0]["Criterion"] == "Java"
    assert rows[0]["Verified excerpt"] == "Java"
    assert rows[0]["Source"] == "pdf:p1:block5"
    assert rows[1]["Criterion"] == "Redis"
    assert rows[1]["Verified excerpt"] is None


def test_review_reads_real_uploaded_document_without_writing(ats, vacancy, pdf):
    doc_id, _ = make_data(ats, vacancy, pdf)
    approve_criteria(ats, vacancy, names=("Java",))
    _, docs = ats.pipeline.overview(vacancy.id)
    assert any(row["CV"] == doc_id for row in docs)
    filename, original, kind = ats.documents.download(doc_id)
    assert filename == "matching.pdf"
    assert original == pdf
    assert kind == "pdf"
    profile = ats.profiles.list(document_id=doc_id)
    assert profile and profile[0].document_id == doc_id


def test_unverified_extraction_is_not_presented_as_verified_cv_evidence():
    evidence = SimpleNamespace(
        field_path="education.0", source_excerpt="exact short source text",
        page_number=None, verification_status="UNVERIFIED",
    )
    label = evidence_choice_label(evidence)
    assert "Unverified" in label
    assert "page unknown" in label
    assert "exact short source text" in label


def test_verified_evidence_label_is_human_readable():
    evidence = SimpleNamespace(
        field_path="technical_skills.1", source_excerpt="Java and PostgreSQL",
        page_number=2, verification_status="VERIFIED",
    )
    label = evidence_choice_label(evidence)
    assert "Verified CV quote" in label
    assert "Technical Skills" in label
    assert "page 2" in label


def test_duplicate_quotations_are_grouped_but_underlying_evidence_is_preserved():
    first = SimpleNamespace(
        id="e1", field_path="technical_skills.0",
        source_excerpt="Java SE/EE technologies", source_reference="pdf:p2:block8",
        page_number=2, verification_status="VERIFIED",
    )
    second = SimpleNamespace(
        id="e2", field_path="technical_skills.1",
        source_excerpt=" Java SE/EE   technologies ",
        source_reference="pdf:p2:block8", page_number=2,
        verification_status="VERIFIED",
    )
    separate = SimpleNamespace(
        id="e3", field_path="technical_skills.2",
        source_excerpt="Java SE/EE technologies",
        source_reference="pdf:p3:block7", page_number=3,
        verification_status="VERIFIED",
    )
    payload = {"technical_skills": [
        {"name": "Java"}, {"name": "Spring Boot"}, {"name": "JVM"},
    ]}
    groups = evidence_groups([first, second, separate], payload)
    assert len(groups) == 2
    duplicates = next(group for group in groups if len(group[0]) == 2)
    assert {e.id for e in duplicates[0]} == {"e1", "e2"}
    assert "Java" in duplicates[1][0]
    assert "Spring Boot" in duplicates[1][1]
    assert "linked qualifications" in grouped_evidence_label(duplicates)


def test_identical_unverified_quote_does_not_merge_with_verified_quote():
    verified = SimpleNamespace(
        id="e1", field_path="education.0", source_excerpt="MSc",
        source_reference="pdf:p1:block2", page_number=1,
        verification_status="VERIFIED",
    )
    unverified = SimpleNamespace(
        id="e2", field_path="education.1", source_excerpt="MSc",
        source_reference="pdf:p1:block2", page_number=1,
        verification_status="UNVERIFIED",
    )
    groups = evidence_groups([verified, unverified], {
        "education": [{"degree": "MSc"}, {"degree": "MSc"}],
    })
    assert len(groups) == 2
    assert "Unverified" in grouped_evidence_label(groups[1])
    assert evidence_record_label(verified, {"education": [{"degree": "MSc"}]}) == (
        "Education: MSc"
    )


def test_scoring_evidence_shows_full_quotes_and_pages_without_selecting_rows():
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_string("""
from job_hire_ai.hr_review_ui import _scoring_evidence

quote = {
    "source_reference": "pdf:p2:block4", "page_number": 2,
    "source_excerpt": "Worked with FIX 4.4 " + "for market data and order routing " * 10
    + "<script>unsafe</script> end of the source quotation.",
}
_scoring_evidence(None, 1, 2, [
    {
        "criterion": "FIX", "criterion_id": "fix", "weight": 70, "status": "EVIDENCED",
        "evidence": [
            quote, dict(quote), dict(quote, page_number=3, source_reference="pdf:p3:block4"),
        ],
    },
    {
        "criterion": "Python", "criterion_id": "python", "weight": 30,
        "status": "REVIEW_REQUIRED", "evidence": [],
    },
])
""").run()

    assert not app.exception
    assert not app.dataframe
    assert not app.radio  # Optional corrections stay out of the reading view.
    quotes = [item.value for item in app.get("html") if "ats-scoring-quote" in item.value]
    assert len(quotes) == 2  # Repeated citation removed, distinct pages kept.
    assert "Page 2</figcaption>" in quotes[0] and "Page 3</figcaption>" in quotes[1]
    assert all("end of the source quotation.</blockquote>" in quote for quote in quotes)
    assert all("&lt;script&gt;unsafe&lt;/script&gt;" in quote for quote in quotes)
    assert any("No matching quote" in item.value for item in app.caption)


def test_cv_section_heading_is_not_used_as_primary_evidence():
    from job_hire_ai.hr_review_ui import is_section_heading

    assert is_section_heading("EXPERIENCE")
    assert is_section_heading("Education:")
    assert not is_section_heading("Senior Software Engineer")
    assert not is_section_heading("Experience with Java and PostgreSQL")


def test_requirement_evidence_links_only_exact_verified_saved_quotes():
    from types import SimpleNamespace

    java = SimpleNamespace(
        id="j", verification_status="VERIFIED",
        source_reference="pdf:p2:block4", page_number=2,
        source_excerpt="Java and Kafka",
    )
    wrong_page = SimpleNamespace(
        id="other", verification_status="VERIFIED",
        source_reference="pdf:p2:block4", page_number=3,
        source_excerpt="Java and Kafka",
    )
    unverified = SimpleNamespace(
        id="bad", verification_status="UNVERIFIED",
        source_reference="pdf:p2:block4", page_number=2,
        source_excerpt="Java and Kafka",
    )
    uncited = SimpleNamespace(
        id="u", verification_status="VERIFIED",
        source_reference="pdf:p1:block1", page_number=1,
        source_excerpt="PostgreSQL",
    )
    finding = {
        "criterion": "Java", "evidence": [{
            "source_reference": "pdf:p2:block4",
            "page_number": 2, "source_excerpt": "Java and Kafka",
        }]
    }
    selected = requirement_evidence(finding, [java, wrong_page, unverified, uncited])
    assert [item.id for item in selected] == ["j"]
    assert requirement_evidence({"criterion": "Redis", "evidence": []}, [java]) == []


def test_optional_quote_assessment_keeps_exact_source_and_existing_review_safeguard():
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_string("""
from types import SimpleNamespace
import streamlit as st
from job_hire_ai.hr_review_ui import _review_quote

def record(document, criterion, quote, decision, reviewer, reason, **kwargs):
    st.session_state["recorded"] = (document, criterion, quote, decision, reviewer, reason, kwargs)

quote = {
    "source_reference": "pdf:p2:block4", "page_number": 2, "source_excerpt": "Java and Kafka",
}
latest = SimpleNamespace(id=12, corrected_value={"decision": "APPROVE"}, reviewer="HR",
                         note="Confirmed", created_at="2026-12-17")
reviews = SimpleNamespace(history=lambda *_: [latest], record=record)
_review_quote(SimpleNamespace(jd_reviews=reviews), 8, "java", quote, "test")
""").run()
    app.text_input[0].set_value("HR reviewer")
    next(item for item in app.text_area if item.label == "Reason *").set_value("Source checked")
    app.button[0].click().run()
    assert not app.exception
    document, criterion, quote, decision, reviewer, reason, kwargs = app.session_state["recorded"]
    assert (document, criterion, decision, reviewer, reason) == (
        8, "java", "APPROVE", "HR reviewer", "Source checked",
    )
    assert quote == {
        "source_reference": "pdf:p2:block4", "page_number": 2, "source_excerpt": "Java and Kafka",
    }
    assert kwargs["expected_last_event_id"] == 12
