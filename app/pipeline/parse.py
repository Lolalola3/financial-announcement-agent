"""Native-PDF parsing and per-page quality detection."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import pymupdf
from pydantic import BaseModel, ConfigDict, Field

from app.errors import ErrorCode

_PRINTABLE = re.compile(
    "[\\u4e00-\\u9fffA-Za-z0-9\\uFF0C\\u3002\\uFF1B\\uFF1A\\u3001"
    "\\uFF08\\uFF09()\\u300A\\u300B%\\uFF05\\u00B7\\u2014\\-+/.\\s]"
)


def normalize_text(text: str) -> str:
    text = text.replace("\u3000", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


class PageQuality(BaseModel):
    model_config = ConfigDict(frozen=True)

    effective_characters: int = Field(ge=0)
    printable_ratio: float = Field(ge=0, le=1)
    replacement_ratio: float = Field(ge=0, le=1)
    image_count: int = Field(ge=0)
    usable: bool
    reasons: tuple[str, ...]


class ParsedPage(BaseModel):
    model_config = ConfigDict(frozen=True)

    page: int = Field(ge=1)
    raw_text: str
    normalized_text: str
    text_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    blocks: tuple[tuple[float, float, float, float, str], ...]
    words: tuple[tuple[float, float, float, float, str], ...]
    quality: PageQuality


class ParsedDocument(BaseModel):
    model_config = ConfigDict(frozen=True)

    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    page_count: int = Field(ge=1)
    pages: tuple[ParsedPage, ...]
    coverage_pages: tuple[int, ...]
    omitted_ranges: tuple[str, ...]
    coverage_reason: str
    encrypted: bool = False
    error_codes: tuple[str, ...] = ()
    manual_review_reasons: tuple[str, ...] = ()

    @property
    def full_text(self) -> str:
        return "\n\n".join(
            page.normalized_text for page in self.pages if page.page in self.coverage_pages
        )


class PDFParseError(RuntimeError):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


def assess_page_quality(text: str, image_count: int) -> PageQuality:
    normalized = normalize_text(text)
    compact = re.sub(r"\s+", "", normalized)
    total = len(compact)
    effective = len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", compact))
    printable = sum(1 for char in compact if _PRINTABLE.fullmatch(char))
    replacements = compact.count("\ufffd")
    printable_ratio = printable / total if total else 0.0
    replacement_ratio = replacements / total if total else 0.0
    reasons: list[str] = []
    if effective < 80:
        reasons.append("effective_characters_below_80")
    if printable_ratio < 0.85:
        reasons.append("printable_ratio_below_0_85")
    if replacement_ratio > 0.01:
        reasons.append("replacement_ratio_above_0_01")
    if not compact and image_count:
        reasons.append("image_only_page")
    return PageQuality(
        effective_characters=effective,
        printable_ratio=printable_ratio,
        replacement_ratio=replacement_ratio,
        image_count=image_count,
        usable=not reasons,
        reasons=tuple(reasons),
    )


def _select_pages(pages: tuple[ParsedPage, ...], max_selected_pages: int) -> tuple[int, ...]:
    if len(pages) <= max_selected_pages:
        return tuple(page.page for page in pages)
    keywords = (
        "业绩预告",
        "净利润",
        "重大合同",
        "中标",
        "利润分配",
        "每10股",
        "权益变动",
        "持股比例",
    )
    selected = {1}
    for page in pages:
        if any(keyword in page.normalized_text for keyword in keywords):
            selected.update({page.page - 1, page.page, page.page + 1})
    valid = sorted(number for number in selected if 1 <= number <= len(pages))
    return tuple(valid[:max_selected_pages])


def parse_pdf(
    path: Path,
    *,
    max_pages: int = 500,
    max_selected_pages: int = 80,
) -> ParsedDocument:
    raw = path.read_bytes()
    content_hash = hashlib.sha256(raw).hexdigest()
    if not raw.startswith(b"%PDF-"):
        raise PDFParseError(ErrorCode.PDF_MAGIC_MISMATCH, "file does not start with PDF magic")
    try:
        document: Any = pymupdf.open(stream=raw, filetype="pdf")  # type: ignore[no-untyped-call]
    except Exception as exc:
        raise PDFParseError(ErrorCode.PDF_CORRUPT, "PyMuPDF cannot open document") from exc
    try:
        if document.needs_pass:
            raise PDFParseError(
                ErrorCode.PDF_ENCRYPTED_UNREADABLE, "encrypted PDF requires password"
            )
        if document.page_count < 1:
            raise PDFParseError(ErrorCode.PDF_CORRUPT, "PDF contains no pages")
        if document.page_count > max_pages:
            raise PDFParseError(ErrorCode.PARSER_RESOURCE_LIMIT, "PDF page limit exceeded")
        pages: list[ParsedPage] = []
        for number, page in enumerate(document, start=1):
            raw_text = page.get_text("text")
            normalized = normalize_text(raw_text)
            block_rows = []
            for block in page.get_text("blocks"):
                if len(block) >= 5:
                    block_rows.append(
                        (
                            float(block[0]),
                            float(block[1]),
                            float(block[2]),
                            float(block[3]),
                            str(block[4]),
                        )
                    )
            word_rows = []
            for word in page.get_text("words"):
                if len(word) >= 5:
                    word_rows.append(
                        (
                            float(word[0]),
                            float(word[1]),
                            float(word[2]),
                            float(word[3]),
                            str(word[4]),
                        )
                    )
            quality = assess_page_quality(raw_text, len(page.get_images(full=True)))
            pages.append(
                ParsedPage(
                    page=number,
                    raw_text=raw_text,
                    normalized_text=normalized,
                    text_hash=hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
                    blocks=tuple(block_rows),
                    words=tuple(word_rows),
                    quality=quality,
                )
            )
        parsed_pages = tuple(pages)
        coverage_pages = _select_pages(parsed_pages, max_selected_pages)
        omitted = tuple(
            str(page.page) for page in parsed_pages if page.page not in set(coverage_pages)
        )
        low_quality = [page.page for page in parsed_pages if not page.quality.usable]
        reasons = tuple(f"page_{number}_low_quality" for number in low_quality)
        errors = (
            (ErrorCode.RELEVANT_PAGE_PARSE_FAILED,) if len(low_quality) == len(parsed_pages) else ()
        )
        return ParsedDocument(
            content_sha256=content_hash,
            page_count=len(parsed_pages),
            pages=parsed_pages,
            coverage_pages=coverage_pages,
            omitted_ranges=omitted,
            coverage_reason="all_pages" if not omitted else "versioned_keyword_page_router",
            error_codes=errors,
            manual_review_reasons=reasons,
        )
    finally:
        document.close()


EvidenceLocation = tuple[int, str, tuple[float, float, float, float] | None]


def locate_evidence(
    document: ParsedDocument,
    text: str,
    *,
    usable_only: bool = True,
    covered_only: bool = True,
) -> EvidenceLocation | None:
    needle = normalize_text(text)
    if not needle:
        return None
    for page in document.pages:
        if covered_only and page.page not in document.coverage_pages:
            continue
        if usable_only and not page.quality.usable:
            continue
        compact_needle = re.sub(r"\s+", "", needle)
        compact_page = re.sub(r"\s+", "", page.normalized_text)
        if compact_needle in compact_page:
            bbox = None
            for block in page.blocks:
                compact_block = re.sub(r"\s+", "", normalize_text(block[4]))
                if compact_needle in compact_block:
                    bbox = (block[0], block[1], block[2], block[3])
                    break
            return page.page, page.text_hash, bbox
    return None
