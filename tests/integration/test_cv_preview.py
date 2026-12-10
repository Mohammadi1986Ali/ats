import pymupdf
from streamlit.testing.v1 import AppTest


def test_pdf_preview_lists_only_real_pages_and_shows_total(tmp_path):
    path = tmp_path / "demo.pdf"
    with pymupdf.open() as pdf:
        for index in range(1, 4):
            pdf.new_page().insert_text((50, 50), f"Demo page {index}")
        pdf.save(path)
    ui = AppTest.from_string(f"""
from pathlib import Path
from job_hire_ai.ui import preview_cv
preview_cv(Path({str(path)!r}).read_bytes(), "pdf", 17)
""").run()

    assert not ui.exception
    picker = ui.selectbox(key="cv_preview_page_17")
    assert picker.options == ["1 of 3", "2 of 3", "3 of 3"]
    assert picker.value == 1
    picker.select(3).run()
    assert not ui.exception
    assert ui.selectbox(key="cv_preview_page_17").value == 3
