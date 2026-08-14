from __future__ import annotations

import hashlib

from app.live_pipeline import parse_sign_date
from app.pipeline.parse import PageQuality, ParsedDocument, ParsedPage


def _document(*texts: str) -> ParsedDocument:
    pages = tuple(
        ParsedPage(
            page=index,
            raw_text=value,
            normalized_text=value,
            text_hash=hashlib.sha256(value.encode()).hexdigest(),
            blocks=(),
            words=(),
            quality=PageQuality(
                effective_characters=len(value),
                printable_ratio=1,
                replacement_ratio=0,
                image_count=0,
                usable=True,
                reasons=(),
            ),
        )
        for index, value in enumerate(texts, start=1)
    )
    return ParsedDocument(
        content_sha256="a" * 64,
        page_count=len(pages),
        pages=pages,
        coverage_pages=tuple(range(1, len(pages) + 1)),
        omitted_ranges=(),
        coverage_reason="unit test",
    )


def test_sign_date_prefers_last_locatable_arabic_or_chinese_date() -> None:
    document = _document(
        "报告期为2026年6月25日。",
        "公司落款: 二〇二六年八月六日",
    )

    parsed, raw = parse_sign_date(document)

    assert parsed is not None and parsed.isoformat() == "2026-08-06"
    assert raw == "二〇二六年八月六日"


def test_sign_date_accepts_spacing_observed_in_real_pdf() -> None:
    parsed, raw = parse_sign_date(_document("董事会\n2026 年8 月7 日"))

    assert parsed is not None and parsed.isoformat() == "2026-08-07"
    assert raw == "2026 年8 月7 日"
