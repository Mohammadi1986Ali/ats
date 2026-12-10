import pymupdf
from streamlit.testing.v1 import AppTest


def test_pdf_preview_steps_one_page_per_click_and_stops_at_bounds(tmp_path):
    path = tmp_path / "demo.pdf"
    with pymupdf.open() as pdf:
        for index in range(1, 4):
            pdf.new_page().insert_text((50, 50), f"Demo page {index}")
        pdf.save(path)
    ui = AppTest.from_string(f"""
from pathlib import Path
from job_hire_ai.ui import preview_cv
preview_cv(Path({str(path)!r}).read_bytes(), "pdf", 17, filename="demo.pdf")
""").run()

    def counter():
        return ui.markdown[0].value

    def previous():
        return ui.button(key="cv_preview_page_17_previous")

    def following():
        return ui.button(key="cv_preview_page_17_next")

    assert not ui.exception
    assert not ui.selectbox
    assert [button.proto.label for button in ui.get("download_button")] == ["Download CV"]
    assert counter() == "**1 of 3**"
    assert previous().disabled
    following().click().run()
    assert counter() == "**2 of 3**"
    following().click().run()
    assert not ui.exception
    assert counter() == "**3 of 3**"
    assert following().disabled
    previous().click().run()
    assert counter() == "**2 of 3**"
