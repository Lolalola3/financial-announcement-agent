from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pymupdf
import pytest

from app.adapters.sources.resilience import (
    CircuitBreaker,
    RequestExecutor,
    RetryPolicy,
    TokenBucket,
)
from app.errors import ErrorCode
from app.pipeline.download import PdfDownloadError, SafePdfDownloader


class ManualClock:
    def __init__(self) -> None:
        self.elapsed = 0.0

    def monotonic(self) -> float:
        return self.elapsed

    def now(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC)

    def sleep(self, seconds: float) -> None:
        self.elapsed += seconds


def _downloader(tmp_path, handler) -> tuple[SafePdfDownloader, httpx.Client]:
    clock = ManualClock()
    client = httpx.Client(transport=httpx.MockTransport(handler))
    executor = RequestExecutor(
        limiter=TokenBucket(rate=100, capacity=1, clock=clock),
        circuit=CircuitBreaker(failure_threshold=5, cooldown_seconds=120, clock=clock),
        retry_policy=RetryPolicy(max_retries=0),
        clock=clock,
    )
    return (
        SafePdfDownloader(
            client=client,
            request_executor=executor,
            allowed_hosts=("static.cninfo.com.cn", "www.cninfo.com.cn"),
            cas_dir=tmp_path / "cas",
            max_pdf_bytes=4096,
        ),
        client,
    )


def _valid_pdf_bytes() -> bytes:
    document = pymupdf.open()
    try:
        document.new_page().insert_text((72, 72), "synthetic")
        return document.tobytes()
    finally:
        document.close()


@pytest.mark.parametrize(
    "url",
    [
        "http://static.cninfo.com.cn/a.pdf",
        "https://user:pass@static.cninfo.com.cn/a.pdf",
        "https://static.cninfo.com.cn:444/a.pdf",
        "https://static.cninfo.com.cn:bad/a.pdf",
        "https://evil.example/a.pdf",
        "https://127.0.0.1/a.pdf",
        "https://static.cninfo.com.cn.evil.example/a.pdf",
    ],
)
def test_initial_url_fails_closed_before_transport(tmp_path, url: str) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200)

    downloader, client = _downloader(tmp_path, handler)
    try:
        with pytest.raises(PdfDownloadError) as raised:
            downloader.download(url, run_id="run-1")
    finally:
        client.close()
    assert raised.value.code == ErrorCode.PDF_REDIRECT_NOT_ALLOWED
    assert calls == 0


def test_malicious_redirect_is_rejected_before_follow(tmp_path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://evil.example/steal.pdf"})

    downloader, client = _downloader(tmp_path, handler)
    try:
        with pytest.raises(PdfDownloadError) as raised:
            downloader.download("https://static.cninfo.com.cn/start.pdf", run_id="run-1")
    finally:
        client.close()
    assert raised.value.code == ErrorCode.PDF_REDIRECT_NOT_ALLOWED
    assert seen == ["https://static.cninfo.com.cn/start.pdf"]


def test_html_disguised_as_download_is_rejected(tmp_path) -> None:
    downloader, client = _downloader(
        tmp_path,
        lambda request: httpx.Response(
            200,
            content=b"<html>challenge</html>",
            headers={"Content-Type": "text/html"},
        ),
    )
    try:
        with pytest.raises(PdfDownloadError) as raised:
            downloader.download("https://static.cninfo.com.cn/a.pdf", run_id="run-1")
    finally:
        client.close()
    assert raised.value.code == ErrorCode.PDF_MIME_MISMATCH


def test_pdf_magic_is_required(tmp_path) -> None:
    downloader, client = _downloader(
        tmp_path,
        lambda request: httpx.Response(
            200,
            content=b"not-a-pdf",
            headers={"Content-Type": "application/pdf"},
        ),
    )
    try:
        with pytest.raises(PdfDownloadError) as raised:
            downloader.download("https://static.cninfo.com.cn/a.pdf", run_id="run-1")
    finally:
        client.close()
    assert raised.value.code == ErrorCode.PDF_MAGIC_MISMATCH


def test_declared_and_streamed_oversize_are_rejected(tmp_path) -> None:
    for include_length in (True, False):
        headers = {"Content-Type": "application/pdf"}
        if include_length:
            headers["Content-Length"] = "4097"
        downloader, client = _downloader(
            tmp_path,
            lambda request, headers=headers: httpx.Response(
                200,
                content=b"%PDF-" + (b"x" * 4092),
                headers=headers,
            ),
        )
        try:
            with pytest.raises(PdfDownloadError) as raised:
                downloader.download("https://static.cninfo.com.cn/a.pdf", run_id="run-1")
        finally:
            client.close()
        assert raised.value.code == "PDF_TOO_LARGE"


def test_valid_redirect_commits_to_cas_idempotently(tmp_path) -> None:
    calls = 0
    pdf = _valid_pdf_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path == "/start.pdf":
            return httpx.Response(302, headers={"Location": "/final.pdf"})
        return httpx.Response(
            200,
            content=pdf,
            headers={"Content-Type": "application/pdf"},
        )

    downloader, client = _downloader(tmp_path, handler)
    try:
        first = downloader.download("https://static.cninfo.com.cn/start.pdf", run_id="run-1")
        second = downloader.download("https://static.cninfo.com.cn/start.pdf", run_id="run-2")
    finally:
        client.close()
    assert first.sha256 == second.sha256
    assert first.path == second.path
    assert first.created is True
    assert second.created is False
    assert first.path.read_bytes() == pdf
    assert list((tmp_path / "cas").rglob("*.pdf")) == [first.path]
    assert not list((tmp_path / "cas" / ".partial").rglob("*.partial"))
    assert calls == 4


def test_redirect_does_not_replay_source_cookie(tmp_path) -> None:
    pdf = _valid_pdf_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        assert "cookie" not in request.headers
        if request.url.path == "/start.pdf":
            return httpx.Response(
                302,
                headers={"Location": "/final.pdf", "Set-Cookie": "session=must-not-replay"},
            )
        return httpx.Response(200, content=pdf, headers={"Content-Type": "application/pdf"})

    downloader, client = _downloader(tmp_path, handler)
    try:
        result = downloader.download("https://static.cninfo.com.cn/start.pdf", run_id="run-1")
    finally:
        client.close()
    assert result.path.is_file()


def test_existing_corrupt_cas_object_is_not_accepted(tmp_path) -> None:
    pdf = _valid_pdf_bytes()
    downloader, client = _downloader(
        tmp_path,
        lambda request: httpx.Response(
            200,
            content=pdf,
            headers={"Content-Type": "application/pdf"},
        ),
    )
    try:
        first = downloader.download("https://static.cninfo.com.cn/a.pdf", run_id="run-1")
        first.path.write_bytes(b"corrupt")
        with pytest.raises(PdfDownloadError) as raised:
            downloader.download("https://static.cninfo.com.cn/a.pdf", run_id="run-2")
    finally:
        client.close()
    assert raised.value.code == "PDF_CAS_INTEGRITY_MISMATCH"
