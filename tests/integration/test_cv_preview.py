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


def test_pdf_preview_preserves_original_vector_font_and_page_dimensions():
    from xml.etree import ElementTree

    from job_hire_ai.ui import _pdf_page_preview

    with pymupdf.open() as pdf:
        page = pdf.new_page(width=595, height=842)
        page.insert_text((50, 50), "Original serif text", fontname="Times-Roman")
        preview = _pdf_page_preview(page)
        svg = ElementTree.fromstring(preview)
        assert svg.attrib["viewBox"] == "0 0 595 842"
        assert svg.findall(".//{http://www.w3.org/2000/svg}path")
        assert not svg.findall(".//{http://www.w3.org/2000/svg}text")
        assert page.get_text().strip() == "Original serif text"


def test_pdf_preview_fallback_is_high_resolution(monkeypatch):
    import base64

    from job_hire_ai.ui import _pdf_page_preview

    def unavailable(*args, **kwargs):
        raise RuntimeError("Vector rendering unavailable")

    monkeypatch.setattr(pymupdf.Page, "get_svg_image", unavailable)
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=595, height=842)
        page.insert_text((50, 50), "Original text")
        preview = _pdf_page_preview(page)
        assert preview.startswith("data:image/png;base64,")
        pixmap = pymupdf.Pixmap(base64.b64decode(preview.split(",", 1)[1]))
        assert pixmap.width == 2380
        assert pixmap.height == 3368
