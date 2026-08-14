"""Shenzhen Stock Exchange listed-company announcement adapter.

This is the second independent official source for the Shenzhen market.  The
endpoint shape below follows the SZSE disclosure page's historical public
``annList`` contract (JSON POST, one-based pagination, ``listedNotice_disc``
channel).  The current frontend request and response shape, one official PDF
download, and native-text parsing were frozen by an explicit low-frequency
LIVE smoke recorded in ``evals/reports/szse-source-contract-*.json``.

Callers must keep network use explicit and low-rate.  No cookies are persisted,
no proxy/identity rotation exists, and redirects are never followed.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.adapters.sources.cninfo import RawSourceResponse, SourceAnnouncement, SourcePage
from app.adapters.sources.resilience import RequestExecutor, SourceRequestError
from app.errors import ErrorCode

SZSE_SOURCE_CONTRACT: dict[str, Any] = {
    "version": "szse_source_contract_v1",
    "verification_status": "live_pdf_parse_smoke_verified",
    "announcement_page": "https://www.szse.cn/disclosure/listed/notice/index.html",
    "legal_statement": "https://www.szse.cn/application/laws/",
    "endpoint": "https://www.szse.cn/api/disc/announcement/annList",
    "method": "POST_JSON",
    "channel_code": "listedNotice_disc",
    "response_records_path": "/data",
    "response_total_path": "/announceCount",
    "record_field_aliases": {
        "id": ("id", "annId", "announcementId"),
        "attach_path": ("attachPath", "psAddress"),
        "title": ("title", "announcementTitle"),
        "publish_time": ("publishTime", "announcementTime", "secPubDate"),
        "issuer_code": ("secCode",),
        "issuer_name": ("secName",),
    },
    "allowed_pdf_hosts": ["disc.static.szse.cn", "docs.static.szse.cn"],
    "tested_at": "2026-08-14T17:22:00+08:00",
    "legal_scope": "noncommercial research sample only",
    "pdf_download_status": "live_download_and_native_parse_verified",
    "notes": (
        "The 2026-08-14 official frontend uses listedNotice_disc and pageSize=50. "
        "A one-day first-page smoke returned 22 records under data with announceCount; "
        "secCode/secName were one-element arrays. One allowlisted official PDF was "
        "downloaded, SHA-256 verified, and parsed as three usable native-text pages. "
        "This remains a noncommercial engineering sample, not an API SLA."
    ),
}

_JSON_CONTENT_TYPES = frozenset({"application/json", "text/json"})
_SAFE_RESPONSE_HEADERS = frozenset({"cache-control", "content-type", "etag", "last-modified"})
_MAX_METADATA_BYTES = 10 * 1024 * 1024
_SHENZHEN = timezone(timedelta(hours=8), name="Asia/Shanghai")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class SzseQuery(BaseModel):
    model_config = ConfigDict(frozen=True)

    start_date: date
    end_date: date
    keyword: str = Field(default="", max_length=80)
    stock_code: str = Field(default="", pattern=r"^(?:|[0-9]{6})$")
    page_size: int = Field(default=50, ge=1, le=50)
    page_limit: int = Field(default=1, ge=1, le=100)

    @field_validator("end_date")
    @classmethod
    def end_not_before_start(cls, value: date, info: Any) -> date:
        start = info.data.get("start_date")
        if start is not None and value < start:
            raise ValueError("end_date must not precede start_date")
        return value

    def request_payload(self, page_number: int) -> dict[str, Any]:
        if page_number < 1:
            raise ValueError("SZSE pages are one-based")
        payload: dict[str, Any] = {
            "seDate": [self.start_date.isoformat(), self.end_date.isoformat()],
            "channelCode": [str(SZSE_SOURCE_CONTRACT["channel_code"])],
            "pageSize": self.page_size,
            "pageNum": page_number,
        }
        if self.stock_code:
            payload["stock"] = [self.stock_code]
        if self.keyword.strip():
            payload["keyword"] = self.keyword.strip()
        return payload

    def request_params(self, page_number: int) -> dict[str, str]:
        # The official frontend appends a JS random cache-buster.  A deterministic
        # per-page token keeps request fingerprints reproducible for audit and tests.
        digest = hashlib.sha256(f"szse:{page_number}".encode()).hexdigest()
        return {"random": f"0.{int(digest[:12], 16)}"}


class SzseDiscoveryResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    query: SzseQuery
    records: tuple[SourceAnnouncement, ...]
    pages: tuple[SourcePage, ...]
    source_total: int | None
    stopped_reason: Literal["empty_page", "short_page", "source_total", "page_limit"]


class SzseAdapter:
    """Synchronous SZSE metadata adapter with an injected resilient executor."""

    def __init__(
        self,
        *,
        client: httpx.Client,
        request_executor: RequestExecutor,
        user_agent: str,
        endpoint: str = str(SZSE_SOURCE_CONTRACT["endpoint"]),
    ) -> None:
        if not user_agent.strip():
            raise ValueError("a stable, identifiable User-Agent is required")
        if client.headers.get("cookie"):
            raise ValueError("source client must not have a default Cookie header")
        client.cookies.clear()
        _validate_exact_endpoint(endpoint)
        self.client = client
        self.request_executor = request_executor
        self.user_agent = user_agent
        self.endpoint = endpoint

    def discover(self, query: SzseQuery) -> SzseDiscoveryResult:
        pages: list[SourcePage] = []
        records: list[SourceAnnouncement] = []
        source_total: int | None = None
        stopped_reason: Literal["empty_page", "short_page", "source_total", "page_limit"] = (
            "page_limit"
        )
        for page_number in range(1, query.page_limit + 1):
            page = self.fetch_page(query, page_number)
            pages.append(page)
            records.extend(page.records)
            if page.source_total is not None:
                source_total = page.source_total
            if not page.records:
                stopped_reason = "empty_page"
                break
            if source_total is not None and len(records) >= source_total:
                stopped_reason = "source_total"
                break
            if len(page.records) < query.page_size:
                stopped_reason = "short_page"
                break
        return SzseDiscoveryResult(
            query=query,
            records=tuple(records),
            pages=tuple(pages),
            source_total=source_total,
            stopped_reason=stopped_reason,
        )

    def fetch_page(self, query: SzseQuery, page_number: int) -> SourcePage:
        payload = query.request_payload(page_number)
        params = query.request_params(page_number)
        fingerprint = _request_fingerprint(self.endpoint, params, payload)

        def send() -> httpx.Response:
            self.client.cookies.clear()
            return self.client.post(
                self.endpoint,
                params=params,
                json=payload,
                headers={
                    "Accept": "application/json, text/plain, */*",
                    "Content-Type": "application/json;charset=utf-8",
                    "Referer": str(SZSE_SOURCE_CONTRACT["announcement_page"]),
                    "X-Request-Type": "ajax",
                    "User-Agent": self.user_agent,
                },
                follow_redirects=False,
            )

        response = self.request_executor.execute(send)
        self.client.cookies.clear()
        if response.status_code in _REDIRECT_STATUSES:
            response.close()
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "SZSE endpoint redirected; redirects are never followed",
            )
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type not in _JSON_CONTENT_TYPES:
            response.close()
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "SZSE response MIME is not allowlisted JSON",
            )
        body = response.content
        if len(body) > _MAX_METADATA_BYTES:
            response.close()
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "SZSE metadata response exceeds the byte budget",
            )
        raw = RawSourceResponse(
            status_code=response.status_code,
            url=str(response.request.url),
            request_fingerprint=fingerprint,
            response_headers=_safe_headers(response.headers),
            fetched_at=self.request_executor.clock.now(),
            body=body,
            body_sha256=hashlib.sha256(body).hexdigest(),
        )
        response.close()
        try:
            decoded = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH, "SZSE response is not UTF-8"
            ) from exc
        try:
            parsed: object = json.loads(decoded)
        except json.JSONDecodeError as exc:
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH, "SZSE response is not JSON"
            ) from exc
        if not isinstance(parsed, dict):
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH, "SZSE response root must be an object"
            )
        if "data" not in parsed:
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH, "SZSE response is missing data"
            )
        raw_records = parsed["data"]
        if raw_records is None:
            raw_records = []
        if not isinstance(raw_records, list):
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH, "SZSE data must be a list"
            )
        source_total = _optional_nonnegative_int(
            parsed.get("announceCount"), field="announceCount"
        )
        records = tuple(
            _map_record(record, query=query, page_number=page_number, record_index=index)
            for index, record in enumerate(raw_records)
        )
        return SourcePage(
            page_number=page_number,
            records=records,
            source_total=source_total,
            raw_response=raw,
            requested_source="szse",
            actual_source="szse",
            circuit_state=self.request_executor.circuit.state,
        )


def _validate_exact_endpoint(endpoint: str) -> None:
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme.lower() != "https"
        or (parsed.hostname or "").lower().rstrip(".") != "www.szse.cn"
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path != "/api/disc/announcement/annList"
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("SZSE endpoint must be the exact allowlisted HTTPS/443 path")


def _request_fingerprint(endpoint: str, params: dict[str, str], payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"endpoint": endpoint, "method": "POST", "params": params, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _safe_headers(headers: httpx.Headers) -> dict[str, str]:
    return {
        name.lower(): value
        for name, value in headers.items()
        if name.lower() in _SAFE_RESPONSE_HEADERS
    }


def _first_of(record: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = record.get(key)
        if value not in (None, ""):
            return value
    return None


def _map_record(
    value: Any, *, query: SzseQuery, page_number: int, record_index: int
) -> SourceAnnouncement:
    if not isinstance(value, dict):
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, f"SZSE record {record_index} is not an object"
        )
    aliases = SZSE_SOURCE_CONTRACT["record_field_aliases"]
    record_id = _optional_scalar_string(_first_of(value, tuple(aliases["id"])))
    attach_path = _optional_string(_first_of(value, tuple(aliases["attach_path"])))
    title = _clean_text(_first_of(value, tuple(aliases["title"])))
    publish_value = _first_of(value, tuple(aliases["publish_time"]))
    if not record_id or not attach_path:
        missing = ", ".join(
            field
            for field, present in (("id", record_id), ("attachPath", attach_path))
            if not present
        )
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH,
            f"SZSE record {record_index} missing required fields: {missing}",
        )
    if publish_value is None:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH,
            f"SZSE record {record_index} missing a publish date",
        )
    return SourceAnnouncement(
        source="szse",
        source_announcement_id=record_id,
        adjunct_url=attach_path,
        pdf_url=_pdf_url(attach_path),
        title=title,
        issuer_code=_optional_scalar_string(_first_of(value, tuple(aliases["issuer_code"]))),
        issuer_name=_optional_scalar_string(_first_of(value, tuple(aliases["issuer_name"]))),
        publish_at_utc=_published_at(publish_value),
        market="sz",
        category="unclassified",
        source_query_category=query.keyword.strip() or "listedNotice_disc",
        raw_record_path=f"/pages/{page_number - 1}/body/data/{record_index}",
    )


def _pdf_url(attach_path: str) -> str:
    # The official contract only ever yields a relative ``disc/...`` path.  Absolute
    # URLs, userinfo smuggling, queries and fragments are rejected before assembly.
    relative = attach_path.lstrip("/")
    if (
        "://" in relative
        or "@" in relative
        or "?" in relative
        or "#" in relative
        or not relative.lower().startswith("disc/")
        or not relative.lower().endswith(".pdf")
    ):
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, "SZSE PDF URL is outside the allowlist"
        )
    candidate = f"https://disc.static.szse.cn/{relative}"
    parsed = urlsplit(candidate)
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError as exc:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, "SZSE PDF URL has an invalid port"
        ) from exc
    if (
        parsed.scheme.lower() != "https"
        or host not in set(SZSE_SOURCE_CONTRACT["allowed_pdf_hosts"])
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, "SZSE PDF URL is outside the allowlist"
        )
    return candidate


def _clean_text(value: Any) -> str | None:
    text = _optional_string(value)
    if text is None:
        return None
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip() or None


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_scalar_string(value: Any) -> str | None:
    if isinstance(value, list):
        if not value:
            return None
        if len(value) != 1:
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "SZSE source metadata contains multiple issuer values for one record",
            )
        value = value[0]
    return _optional_string(value)


def _published_at(value: Any) -> datetime:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value) / 1000.0, tz=UTC)
    text = str(value).strip()
    if text.isdigit():
        return datetime.fromtimestamp(int(text) / 1000.0, tz=UTC)
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, pattern)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_SHENZHEN)
        return parsed.astimezone(UTC)
    raise SourceRequestError(
        ErrorCode.SOURCE_CONTRACT_MISMATCH,
        "SZSE publish time must use YYYY-MM-DD or YYYY-MM-DD HH:MM:SS",
    )


def _optional_nonnegative_int(value: Any, *, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise SourceRequestError(ErrorCode.SOURCE_CONTRACT_MISMATCH, f"{field} is invalid")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, f"{field} is not an integer"
        ) from exc
    if parsed < 0:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH, f"{field} must be nonnegative"
        )
    return parsed
