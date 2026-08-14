"""Fail-closed PDF downloader with validated redirects and same-volume CAS commit."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
import pymupdf
from pydantic import BaseModel, ConfigDict, Field

from app.adapters.sources.resilience import RequestExecutor
from app.errors import ErrorCode


class PdfDownloadError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class DownloadedPdf(BaseModel):
    model_config = ConfigDict(frozen=True)

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    path: Path
    byte_size: int = Field(ge=0)
    mime_type: str
    final_url: str
    redirects: tuple[str, ...] = ()
    created: bool


class SafePdfDownloader:
    def __init__(
        self,
        *,
        client: httpx.Client,
        request_executor: RequestExecutor,
        allowed_hosts: tuple[str, ...],
        cas_dir: Path,
        max_pdf_bytes: int,
        max_pdf_pages: int = 500,
        max_redirects: int = 5,
    ) -> None:
        if max_pdf_bytes < 1:
            raise ValueError("max_pdf_bytes must be positive")
        if client.headers.get("cookie"):
            raise ValueError("PDF client must not have a default Cookie header")
        client.cookies.clear()
        self.client = client
        self.request_executor = request_executor
        self.allowed_hosts = frozenset(host.lower().rstrip(".") for host in allowed_hosts)
        self.cas_dir = cas_dir
        self.max_pdf_bytes = max_pdf_bytes
        self.max_pdf_pages = max_pdf_pages
        self.max_redirects = max_redirects

    def download(self, url: str, *, run_id: str) -> DownloadedPdf:
        self.cas_dir.mkdir(parents=True, exist_ok=True)
        partial_dir = self.cas_dir / ".partial" / _safe_run_component(run_id)
        partial_dir.mkdir(parents=True, exist_ok=True)
        if os.stat(self.cas_dir).st_dev != os.stat(partial_dir).st_dev:
            raise PdfDownloadError(
                "PDF_PARTIAL_CROSS_VOLUME",
                "partial and CAS must share a volume",
            )
        partial_path = partial_dir / f"{uuid.uuid4().hex}.partial"
        redirects: list[str] = []
        current_url = url
        try:
            for _ in range(self.max_redirects + 1):
                _validate_public_pdf_url(current_url, self.allowed_hosts)
                request_url = current_url

                def send(url: str = request_url) -> httpx.Response:
                    self.client.cookies.clear()
                    request = self.client.build_request("GET", url)
                    return self.client.send(request, stream=True, follow_redirects=False)

                response = self.request_executor.execute(send)
                self.client.cookies.clear()
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location or len(redirects) >= self.max_redirects:
                        response.close()
                        raise PdfDownloadError(
                            ErrorCode.PDF_REDIRECT_NOT_ALLOWED,
                            "PDF redirect is missing a location or exceeds the redirect budget",
                        )
                    target = urljoin(current_url, location)
                    try:
                        _validate_public_pdf_url(target, self.allowed_hosts)
                    finally:
                        response.close()
                    redirects.append(target)
                    current_url = target
                    continue
                try:
                    return self._validate_write_commit(
                        response,
                        partial_path=partial_path,
                        final_url=current_url,
                        redirects=tuple(redirects),
                    )
                finally:
                    response.close()
            raise PdfDownloadError(
                ErrorCode.PDF_REDIRECT_NOT_ALLOWED,
                "PDF redirect budget exhausted",
            )
        finally:
            partial_path.unlink(missing_ok=True)

    def _validate_write_commit(
        self,
        response: httpx.Response,
        *,
        partial_path: Path,
        final_url: str,
        redirects: tuple[str, ...],
    ) -> DownloadedPdf:
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/pdf":
            raise PdfDownloadError(
                ErrorCode.PDF_MIME_MISMATCH,
                f"expected application/pdf, got {content_type or 'missing'}",
            )
        content_length = response.headers.get("content-length")
        if content_length:
            try:
                declared_size = int(content_length)
            except ValueError as exc:
                raise PdfDownloadError(
                    "PDF_INVALID_CONTENT_LENGTH",
                    "invalid content-length",
                ) from exc
            if declared_size > self.max_pdf_bytes:
                raise PdfDownloadError(
                    "PDF_TOO_LARGE",
                    "PDF exceeds the configured byte budget",
                )

        digest = hashlib.sha256()
        byte_size = 0
        prefix = bytearray()
        with partial_path.open("xb") as handle:
            for chunk in response.iter_bytes():
                if not chunk:
                    continue
                byte_size += len(chunk)
                if byte_size > self.max_pdf_bytes:
                    raise PdfDownloadError(
                        "PDF_TOO_LARGE",
                        "PDF exceeds the configured byte budget",
                    )
                if len(prefix) < 5:
                    prefix.extend(chunk[: 5 - len(prefix)])
                digest.update(chunk)
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        if bytes(prefix) != b"%PDF-":
            raise PdfDownloadError(ErrorCode.PDF_MAGIC_MISMATCH, "PDF magic bytes are invalid")

        _validate_pdf_structure(partial_path, self.max_pdf_pages)

        sha256 = digest.hexdigest()
        destination = self.cas_dir / "sha256" / sha256[:2] / f"{sha256}.pdf"
        destination.parent.mkdir(parents=True, exist_ok=True)
        if os.stat(partial_path).st_dev != os.stat(destination.parent).st_dev:
            raise PdfDownloadError(
                "PDF_PARTIAL_CROSS_VOLUME",
                "partial and CAS must share a volume",
            )
        created = not destination.exists()
        if created:
            os.replace(partial_path, destination)
        else:
            partial_path.unlink()
            if destination.stat().st_size != byte_size or _sha256_file(destination) != sha256:
                raise PdfDownloadError(
                    "PDF_CAS_INTEGRITY_MISMATCH",
                    "existing CAS object does not match its content address",
                )
        return DownloadedPdf(
            sha256=sha256,
            path=destination,
            byte_size=byte_size,
            mime_type=content_type,
            final_url=final_url,
            redirects=redirects,
            created=created,
        )


def _validate_public_pdf_url(url: str, allowed_hosts: frozenset[str]) -> None:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError as exc:
        raise PdfDownloadError(
            ErrorCode.PDF_REDIRECT_NOT_ALLOWED,
            "PDF URL contains an invalid port",
        ) from exc
    if (
        parsed.scheme.lower() != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or host not in allowed_hosts
    ):
        raise PdfDownloadError(
            ErrorCode.PDF_REDIRECT_NOT_ALLOWED,
            "PDF URL must be HTTPS/443 with no userinfo and an exact allowlisted host",
        )
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise PdfDownloadError(
            ErrorCode.PDF_REDIRECT_NOT_ALLOWED,
            "IP-literal PDF hosts are forbidden",
        )


def _safe_run_component(run_id: str) -> str:
    safe_characters = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
    if not run_id or any(char not in safe_characters for char in run_id):
        raise ValueError("run_id must contain only ASCII letters, digits, '-' or '_'")
    return run_id


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_pdf_structure(path: Path, max_pdf_pages: int) -> None:
    try:
        document: Any = pymupdf.open(path)  # type: ignore[no-untyped-call]
    except Exception as exc:
        raise PdfDownloadError(ErrorCode.PDF_CORRUPT, "PDF cannot be opened safely") from exc
    try:
        if document.needs_pass:
            raise PdfDownloadError(
                ErrorCode.PDF_ENCRYPTED_UNREADABLE, "encrypted PDF requires a password"
            )
        if document.page_count < 1:
            raise PdfDownloadError(ErrorCode.PDF_CORRUPT, "PDF contains no pages")
        if document.page_count > max_pdf_pages:
            raise PdfDownloadError(
                ErrorCode.PARSER_RESOURCE_LIMIT, "PDF exceeds the configured page budget"
            )
    finally:
        document.close()
