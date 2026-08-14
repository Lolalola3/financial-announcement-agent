"""CNINFO all-market adapter against a frozen synthetic candidate contract.

Nothing in this module claims that the current public website accepts these
parameters.  Promotion from ``unverified_candidate`` requires the explicit,
rate-limited LIVE smoke described in the project design.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from datetime import UTC, date, datetime
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.adapters.sources.resilience import RequestExecutor, SourceRequestError
from app.errors import ErrorCode

CNINFO_SOURCE_CONTRACT: dict[str, Any] = {
    "version": "source_contract_v1",
    "verification_status": "live_smoke_verified",
    "endpoint": "https://www.cninfo.com.cn/new/hisAnnouncement/query",
    "method": "POST",
    "response_records_field": "announcements",
    "response_total_field": "totalAnnouncement",
    "required_record_fields": ["announcementId", "adjunctUrl"],
    "pdf_base_url": "https://static.cninfo.com.cn/",
    "tested_at": "2026-08-12T00:00:00+08:00",
    "notes": (
        "Low-frequency LIVE smoke returned HTTP 200 JSON for an earnings-forecast query; "
        "a no-result page may encode announcements as null. Commercial authorization remains "
        "outside this technical contract."
    ),
}

CANDIDATE_MARKET_PARAMETERS: dict[str, dict[str, str]] = {
    "sz": {"plate": "sz", "column": "szse"},
    "sh": {"plate": "sh", "column": "sse"},
    "bj": {"plate": "bj", "column": "bjse"},
}

CANDIDATE_CATEGORY_CODES: dict[str, str] = {
    "earnings_forecast": "category_yjygjxz_szsh",
    "dividend_distribution": "category_qyfpxzcs_szsh",
    "major_contract": "category_rcjy_szsh",
    "ownership_change": "category_gqbd_szsh",
}

CANDIDATE_SEARCH_KEYS: dict[str, str] = {
    "earnings_forecast": "",
    "dividend_distribution": "",
    # LIVE verification showed category_rcjy is broader than the frozen
    # major-contract type. The public full-text keyword narrows candidates;
    # title/body classification remains the independent acceptance gate.
    "major_contract": "重大合同",
    "ownership_change": "",
}

SAFE_RESPONSE_HEADERS = frozenset({"cache-control", "content-type", "etag", "last-modified"})
MAX_METADATA_BYTES = 10 * 1024 * 1024
JSON_CONTENT_TYPES = frozenset({"application/json", "text/json"})


class CninfoQuery(BaseModel):
    model_config = ConfigDict(frozen=True)

    start_date: date
    end_date: date
    category: Literal[
        "earnings_forecast",
        "major_contract",
        "dividend_distribution",
        "ownership_change",
    ]
    market: Literal["sz", "sh", "bj"]
    page_size: int = Field(default=30, ge=1, le=30)
    page_limit: int = Field(default=100, ge=1)

    @field_validator("end_date")
    @classmethod
    def end_not_before_start(cls, value: date, info: Any) -> date:
        start = info.data.get("start_date")
        if start is not None and value < start:
            raise ValueError("end_date must not precede start_date")
        return value

    def candidate_form(self, page_number: int) -> dict[str, str]:
        market = CANDIDATE_MARKET_PARAMETERS[self.market]
        return {
            "pageNum": str(page_number),
            "pageSize": str(self.page_size),
            "column": market["column"],
            "tabName": "fulltext",
            "plate": market["plate"],
            "category": CANDIDATE_CATEGORY_CODES[self.category],
            "seDate": f"{self.start_date.isoformat()}~{self.end_date.isoformat()}",
            "searchkey": CANDIDATE_SEARCH_KEYS[self.category],
            "secid": "",
            "sortName": "",
            "sortType": "",
            "isHLtitle": "true",
        }


class SourceAnnouncement(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: Literal["cninfo", "sse", "szse"] = "cninfo"
    source_announcement_id: str = Field(min_length=1)
    adjunct_url: str = Field(min_length=1)
    pdf_url: str
    title: str | None = None
    issuer_code: str | None = None
    issuer_name: str | None = None
    publish_at_utc: datetime | None = None
    market: Literal["sz", "sh", "bj"]
    category: str
    source_query_category: str
    raw_record_path: str

    @property
    def logical_identity(self) -> str:
        return f"{self.source}:{self.source_announcement_id}"


class RawSourceResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    status_code: int
    url: str
    request_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    response_headers: dict[str, str]
    fetched_at: datetime
    body: bytes
    body_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SourcePage(BaseModel):
    model_config = ConfigDict(frozen=True)

    page_number: int
    records: tuple[SourceAnnouncement, ...]
    source_total: int | None
    raw_response: RawSourceResponse
    requested_source: Literal["cninfo", "sse", "szse"] = "cninfo"
    actual_source: Literal["cninfo", "sse", "szse"] = "cninfo"
    fallback_reason: None = None
    circuit_state: str


class DiscoveryResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    query: CninfoQuery
    records: tuple[SourceAnnouncement, ...]
    pages: tuple[SourcePage, ...]
    source_total: int | None
    stopped_reason: Literal["empty_page", "short_page", "source_total", "page_limit"]


class CninfoAdapter:
    """Synchronous metadata adapter; callers provide a TLS-verifying httpx client."""

    def __init__(
        self,
        *,
        client: httpx.Client,
        request_executor: RequestExecutor,
        user_agent: str,
        endpoint: str = str(CNINFO_SOURCE_CONTRACT["endpoint"]),
    ) -> None:
        if not user_agent.strip():
            raise ValueError("a stable, identifiable User-Agent is required")
        if client.headers.get("cookie"):
            raise ValueError("source client must not have a default Cookie header")
        client.cookies.clear()
        self.client = client
        self.request_executor = request_executor
        self.user_agent = user_agent
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme.lower() != "https"
            or (parsed.hostname or "").lower().rstrip(".") != "www.cninfo.com.cn"
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("CNINFO endpoint must be exact allowlisted HTTPS/443 without userinfo")
        self.endpoint = endpoint

    def discover(self, query: CninfoQuery) -> DiscoveryResult:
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
        return DiscoveryResult(
            query=query,
            records=tuple(records),
            pages=tuple(pages),
            source_total=source_total,
            stopped_reason=stopped_reason,
        )

    def fetch_page(self, query: CninfoQuery, page_number: int) -> SourcePage:
        form = query.candidate_form(page_number)
        fingerprint = _request_fingerprint(self.endpoint, form)

        def send() -> httpx.Response:
            self.client.cookies.clear()
            return self.client.post(
                self.endpoint,
                data=form,
                headers={
                    "Accept": "application/json",
                    "User-Agent": self.user_agent,
                },
                follow_redirects=False,
            )

        response = self.request_executor.execute(send)
        self.client.cookies.clear()
        body = response.content
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type not in JSON_CONTENT_TYPES:
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "CNINFO response MIME is not allowlisted JSON",
            )
        if len(body) > MAX_METADATA_BYTES:
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "CNINFO metadata response exceeds the byte budget",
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
        try:
            payload = response.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "CNINFO candidate response is not JSON",
            ) from exc
        if not isinstance(payload, dict):
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "CNINFO candidate response root must be an object",
            )
        if "announcements" not in payload:
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "CNINFO candidate response is missing announcements",
            )
        raw_records = payload["announcements"]
        # LIVE CNINFO encodes an empty result page as JSON null, while populated
        # pages use an array. Normalize only this observed empty-page variant.
        if raw_records is None:
            raw_records = []
        if not isinstance(raw_records, list):
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "CNINFO candidate announcements must be a list",
            )
        total = payload.get("totalAnnouncement")
        if total is not None and (isinstance(total, bool) or not isinstance(total, (int, str))):
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "CNINFO candidate totalAnnouncement has an invalid type",
            )
        try:
            source_total = int(total) if total is not None else None
        except ValueError as exc:
            raise SourceRequestError(
                ErrorCode.SOURCE_CONTRACT_MISMATCH,
                "CNINFO candidate totalAnnouncement is not an integer",
            ) from exc
        records = tuple(
            _map_record(
                record,
                query=query,
                page_number=page_number,
                record_index=index,
            )
            for index, record in enumerate(raw_records)
        )
        return SourcePage(
            page_number=page_number,
            records=records,
            source_total=source_total,
            raw_response=raw,
            circuit_state=self.request_executor.circuit.state,
        )


def _request_fingerprint(endpoint: str, form: dict[str, str]) -> str:
    canonical = json.dumps(
        {"endpoint": endpoint, "method": "POST", "form": form},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _safe_headers(headers: httpx.Headers) -> dict[str, str]:
    return {
        name.lower(): value
        for name, value in headers.items()
        if name.lower() in SAFE_RESPONSE_HEADERS
    }


def _map_record(
    value: Any,
    *,
    query: CninfoQuery,
    page_number: int,
    record_index: int,
) -> SourceAnnouncement:
    if not isinstance(value, dict):
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH,
            f"CNINFO record {record_index} is not an object",
        )
    missing = [field for field in ("announcementId", "adjunctUrl") if value.get(field) is None]
    if missing:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH,
            f"CNINFO record {record_index} missing required fields: {','.join(missing)}",
        )
    announcement_id = str(value["announcementId"])
    adjunct_url = str(value["adjunctUrl"])
    if not announcement_id or not adjunct_url:
        raise SourceRequestError(
            ErrorCode.SOURCE_CONTRACT_MISMATCH,
            f"CNINFO record {record_index} has blank identity/PDF fields",
        )
    return SourceAnnouncement(
        source_announcement_id=announcement_id,
        adjunct_url=adjunct_url,
        pdf_url=_candidate_pdf_url(adjunct_url),
        title=_clean_source_title(value.get("announcementTitle")),
        issuer_code=_optional_string(value.get("secCode")),
        issuer_name=_optional_string(value.get("secName")),
        publish_at_utc=_candidate_datetime(value.get("announcementTime")),
        market=query.market,
        category=query.category,
        source_query_category=CANDIDATE_CATEGORY_CODES[query.category],
        raw_record_path=f"/pages/{page_number - 1}/body/announcements/{record_index}",
    )


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _clean_source_title(value: Any) -> str | None:
    text = _optional_string(value)
    if text is None:
        return None
    without_tags = re.sub(r"<[^>]+>", "", text)
    cleaned = html.unescape(without_tags).strip()
    return cleaned or None


def _candidate_pdf_url(adjunct_url: str) -> str:
    if adjunct_url.startswith(("https://", "http://")):
        return adjunct_url
    return urljoin(str(CNINFO_SOURCE_CONTRACT["pdf_base_url"]), adjunct_url.lstrip("/"))


def _candidate_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value) / 1000.0, tz=UTC)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return datetime.fromtimestamp(int(stripped) / 1000.0, tz=UTC)
        try:
            parsed = datetime.fromisoformat(stripped.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None
