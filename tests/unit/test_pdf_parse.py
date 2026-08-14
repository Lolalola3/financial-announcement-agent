from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

from app.errors import ErrorCode
from app.pipeline.parse import PDFParseError, assess_page_quality, locate_evidence, parse_pdf


def test_image_only_or_empty_page_is_manual_review_candidate() -> None:
    quality = assess_page_quality("", image_count=1)
    assert not quality.usable
    assert "image_only_page" in quality.reasons


def test_corrupt_pdf_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "corrupt.pdf"
    path.write_bytes(b"%PDF-not-a-real-document")
    with pytest.raises(PDFParseError) as caught:
        parse_pdf(path)
    assert caught.value.code == ErrorCode.PDF_CORRUPT


def test_low_text_native_pdf_is_routed_not_ocr_executed(tmp_path: Path) -> None:
    path = tmp_path / "short.pdf"
    document = pymupdf.open()
    try:
        page = document.new_page()
        page.insert_text((72, 72), "short")
        document.save(path)
    finally:
        document.close()
    parsed = parse_pdf(path)
    assert not parsed.pages[0].quality.usable
    assert parsed.manual_review_reasons == ("page_1_low_quality",)
    assert parsed.error_codes == (ErrorCode.RELEVANT_PAGE_PARSE_FAILED,)
    assert locate_evidence(parsed, "short") is None
    assert locate_evidence(parsed, "short", usable_only=False) is not None
