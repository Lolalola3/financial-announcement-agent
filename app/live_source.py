"""Explicit, rate-limited CNINFO LIVE acquisition workflow."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import insert, select

from app.adapters.sources.cninfo import (
    CninfoAdapter,
    CninfoQuery,
    SourceAnnouncement,
    SourcePage,
)
from app.adapters.sources.resilience import (
    CircuitBreaker,
    RequestExecutor,
    RetryPolicy,
    SystemClock,
    TokenBucket,
)
from app.adapters.sources.sse import SSE_SOURCE_CONTRACT, SseAdapter, SseQuery
from app.adapters.sources.szse import SZSE_SOURCE_CONTRACT, SzseAdapter, SzseQuery
from app.config import AppSettings
from app.pipeline.classify import classify_announcement
from app.pipeline.download import SafePdfDownloader
from app.pipeline.manifest import build_coverage_manifest
from app.pipeline.parse import parse_pdf
from app.storage.db import build_engine, upgrade_database
from app.storage.models import Artifact, SourceFetch
from app.storage.repository import Repository


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cached_pdf_is_valid(path: Path, expected_sha256: str) -> bool:
    try:
        with path.open("rb") as handle:
            magic = handle.read(5)
        return magic == b"%PDF-" and _sha256_file(path) == expected_sha256
    except OSError:
        return False


def fetch_cninfo_sample(
    *,
    start_date: date,
    end_date: date,
    categories: tuple[str, ...],
    markets: tuple[str, ...],
    requested_per_category: int,
    page_limit: int,
    settings: AppSettings | None = None,
) -> dict[str, Any]:
    """Discover, manifest, download, validate, parse and persist a small public sample."""

    settings = settings or AppSettings.from_environment()
    settings.ensure_local_directories()
    upgrade_database(settings.storage.database_path)
    engine = build_engine(settings.storage.database_path)
    repository = Repository(engine)
    config_hash = hashlib.sha256(
        json.dumps(
            {
                "source": "cninfo",
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "categories": categories,
                "markets": markets,
                "requested_per_category": requested_per_category,
                "page_limit": page_limit,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    run_id = repository.start_run("live_source", config_hash)
    clock = SystemClock()
    executor = _executor(settings, clock)
    queries = [
        CninfoQuery(
            start_date=start_date,
            end_date=end_date,
            category=category,
            market=market,
            page_size=30,
            page_limit=page_limit,
        )
        for category in categories
        for market in markets
    ]
    pages: list[SourcePage] = []
    records: list[SourceAnnouncement] = []
    source_total = 0
    outputs: list[dict[str, Any]] = []
    try:
        with httpx.Client(
            timeout=httpx.Timeout(20.0),
            verify=True,
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": settings.source.user_agent},
        ) as client:
            adapter = CninfoAdapter(
                client=client,
                request_executor=executor,
                user_agent=settings.source.user_agent,
                endpoint=str(settings.source.endpoint),
            )
            for query in queries:
                discovered = adapter.discover(query)
                pages.extend(discovered.pages)
                records.extend(discovered.records)
                source_total += discovered.source_total or 0
                for page in discovered.pages:
                    _persist_raw_page(
                        engine=engine,
                        data_dir=settings.storage.data_dir,
                        run_id=run_id,
                        page=page,
                    )

            fetched_at = max(
                (page.raw_response.fetched_at for page in pages),
                default=datetime.now(UTC),
            )
            manifest = build_coverage_manifest(
                records=records,
                queries=queries,
                fetched_at=fetched_at,
                pages_fetched=len(pages),
                source_total=source_total,
                seed=f"cninfo-live-{start_date.isoformat()}-{end_date.isoformat()}",
                requested_per_category=requested_per_category,
            )
            manifest_path = _write_manifest(settings.storage.data_dir, run_id, manifest)
            downloader = SafePdfDownloader(
                client=client,
                request_executor=_executor(settings, clock),
                allowed_hosts=settings.source.allowed_hosts,
                cas_dir=settings.storage.cas_dir,
                max_pdf_bytes=settings.source.max_pdf_bytes,
                max_pdf_pages=settings.source.max_pdf_pages,
            )
            for selection in manifest.selections:
                record = selection.record
                cached = repository.latest_pdf_registration(
                    record.source, record.source_announcement_id
                )
                cached_path = (
                    settings.storage.data_dir / str(cached["relative_path"])
                    if cached is not None
                    else None
                )
                cache_hit = bool(
                    cached is not None
                    and str(cached["pdf_url"]) == record.pdf_url
                    and cached_path is not None
                    and cached_path.is_file()
                    and _cached_pdf_is_valid(cached_path, str(cached["content_sha256"]))
                )
                if cache_hit:
                    assert cached is not None and cached_path is not None
                    version_id = str(cached["version_id"])
                    content_sha256 = str(cached["content_sha256"])
                    pdf_path = cached_path
                    new_version = False
                    downloaded = False
                else:
                    pdf = downloader.download(record.pdf_url, run_id=run_id.replace("-", "_"))
                    version_id, new_version = repository.register_pdf_version(
                        source=record.source,
                        source_announcement_id=record.source_announcement_id,
                        issuer_code=record.issuer_code or "",
                        source_url=str(settings.source.endpoint),
                        pdf_url=record.pdf_url,
                        content_sha256=pdf.sha256,
                        pdf_path=pdf.path,
                        published_at=record.publish_at_utc or fetched_at,
                    )
                    content_sha256 = pdf.sha256
                    pdf_path = pdf.path
                    downloaded = True
                parsed = parse_pdf(pdf_path)
                repository.persist_document(version_id, parsed)
                repository.record_stage(
                    run_id=run_id,
                    version_id=version_id,
                    stage="downloaded",
                    status="succeeded",
                    input_hash=hashlib.sha256(record.pdf_url.encode()).hexdigest(),
                    output_hash=content_sha256,
                )
                repository.record_stage(
                    run_id=run_id,
                    version_id=version_id,
                    stage="text_extracted",
                    status="succeeded",
                    input_hash=content_sha256,
                    output_hash=hashlib.sha256(parsed.full_text.encode()).hexdigest(),
                )
                category = classify_announcement(record.title or "", parsed.full_text)
                repository.record_stage(
                    run_id=run_id,
                    version_id=version_id,
                    stage="classified",
                    status="succeeded",
                    input_hash=hashlib.sha256(parsed.full_text.encode()).hexdigest(),
                    output_hash=hashlib.sha256(category.value.encode()).hexdigest(),
                )
                outputs.append(
                    {
                        "source_announcement_id": record.source_announcement_id,
                        "issuer_code": record.issuer_code,
                        "title": record.title,
                        "market": record.market,
                        "source_query_category": record.category,
                        "classified_category": category.value,
                        "published_at": record.publish_at_utc,
                        "content_sha256": content_sha256,
                        "pages": parsed.page_count,
                        "usable_pages": sum(page.quality.usable for page in parsed.pages),
                        "downloaded": downloaded,
                        "cache_hit": cache_hit,
                        "new_version": new_version,
                    }
                )
        repository.finish_run(run_id)
    except Exception:
        repository.finish_run(run_id, "terminal_failed")
        raise
    finally:
        engine.dispose()
    return {
        "mode": "live_source",
        "source": "cninfo",
        "run_id": run_id,
        "queries": len(queries),
        "pages_fetched": len(pages),
        "records_discovered": len(records),
        "manifest": str(manifest_path),
        "selected": len(outputs),
        "results": outputs,
    }


def fetch_sse_sample(
    *,
    start_date: date,
    end_date: date,
    stock_type: str = "all",
    security_code: str = "",
    title: str = "",
    bulletin_type: str = "",
    requested_records: int = 1,
    page_limit: int = 1,
    metadata_only: bool = False,
    settings: AppSettings | None = None,
) -> dict[str, Any]:
    """Discover and persist a small noncommercial SSE fallback sample."""

    settings = settings or AppSettings.from_environment()
    settings.ensure_local_directories()
    upgrade_database(settings.storage.database_path)
    engine = build_engine(settings.storage.database_path)
    repository = Repository(engine)
    query = SseQuery(
        start_date=start_date,
        end_date=end_date,
        stock_type=stock_type,
        security_code=security_code,
        title=title,
        bulletin_type=bulletin_type,
        page_size=25,
        page_limit=page_limit,
    )
    config_hash = hashlib.sha256(
        json.dumps(
            {
                "source": "sse",
                "query": query.model_dump(mode="json"),
                "requested_records": requested_records,
                "contract_version": SSE_SOURCE_CONTRACT["version"],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    run_id = repository.start_run("live_source", config_hash)
    clock = SystemClock()
    pages: list[SourcePage] = []
    outputs: list[dict[str, Any]] = []
    try:
        with httpx.Client(
            timeout=httpx.Timeout(20.0),
            verify=True,
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": settings.source.user_agent},
        ) as client:
            adapter = SseAdapter(
                client=client,
                request_executor=_executor(settings, clock),
                user_agent=settings.source.user_agent,
            )
            discovered = adapter.discover(query)
            pages.extend(discovered.pages)
            for page in pages:
                _persist_raw_page(
                    engine=engine,
                    data_dir=settings.storage.data_dir,
                    run_id=run_id,
                    page=page,
                )
            fetched_at = max(
                (page.raw_response.fetched_at for page in pages),
                default=datetime.now(UTC),
            )
            selected = list(discovered.records[:requested_records])
            manifest_path = _write_sse_manifest(
                settings.storage.data_dir,
                run_id,
                query=query,
                records=selected,
                fetched_at=fetched_at,
                source_total=discovered.source_total,
                pages_fetched=len(pages),
            )
            downloader = (
                None
                if metadata_only
                else SafePdfDownloader(
                    client=client,
                    request_executor=_executor(settings, clock),
                    allowed_hosts=tuple(
                        str(host) for host in SSE_SOURCE_CONTRACT["allowed_pdf_hosts"]
                    ),
                    cas_dir=settings.storage.cas_dir,
                    max_pdf_bytes=settings.source.max_pdf_bytes,
                    max_pdf_pages=settings.source.max_pdf_pages,
                )
            )
            for record in selected:
                if downloader is None:
                    outputs.append(
                        {
                            "source_announcement_id": record.source_announcement_id,
                            "issuer_code": record.issuer_code,
                            "title": record.title,
                            "market": "sh",
                            "published_at": record.publish_at_utc,
                            "pdf_url": record.pdf_url,
                            "pdf_status": "not_requested_metadata_only",
                        }
                    )
                    continue
                cached = repository.latest_pdf_registration(
                    record.source, record.source_announcement_id
                )
                cached_path = (
                    settings.storage.data_dir / str(cached["relative_path"])
                    if cached is not None
                    else None
                )
                cache_hit = bool(
                    cached is not None
                    and str(cached["pdf_url"]) == record.pdf_url
                    and cached_path is not None
                    and cached_path.is_file()
                    and _cached_pdf_is_valid(cached_path, str(cached["content_sha256"]))
                )
                if cache_hit:
                    assert cached is not None and cached_path is not None
                    version_id = str(cached["version_id"])
                    content_sha256 = str(cached["content_sha256"])
                    pdf_path = cached_path
                    new_version = False
                    downloaded = False
                else:
                    pdf = downloader.download(record.pdf_url, run_id=run_id.replace("-", "_"))
                    version_id, new_version = repository.register_pdf_version(
                        source=record.source,
                        source_announcement_id=record.source_announcement_id,
                        issuer_code=record.issuer_code or "",
                        source_url=str(SSE_SOURCE_CONTRACT["announcement_page"]),
                        pdf_url=record.pdf_url,
                        content_sha256=pdf.sha256,
                        pdf_path=pdf.path,
                        published_at=record.publish_at_utc or fetched_at,
                    )
                    content_sha256 = pdf.sha256
                    pdf_path = pdf.path
                    downloaded = True
                parsed = parse_pdf(pdf_path)
                repository.persist_document(version_id, parsed)
                repository.record_stage(
                    run_id=run_id,
                    version_id=version_id,
                    stage="downloaded",
                    status="succeeded",
                    input_hash=hashlib.sha256(record.pdf_url.encode()).hexdigest(),
                    output_hash=content_sha256,
                )
                repository.record_stage(
                    run_id=run_id,
                    version_id=version_id,
                    stage="text_extracted",
                    status="succeeded",
                    input_hash=content_sha256,
                    output_hash=hashlib.sha256(parsed.full_text.encode()).hexdigest(),
                )
                category = classify_announcement(record.title or "", parsed.full_text)
                repository.record_stage(
                    run_id=run_id,
                    version_id=version_id,
                    stage="classified",
                    status="succeeded",
                    input_hash=hashlib.sha256(parsed.full_text.encode()).hexdigest(),
                    output_hash=hashlib.sha256(category.value.encode()).hexdigest(),
                )
                outputs.append(
                    {
                        "source_announcement_id": record.source_announcement_id,
                        "issuer_code": record.issuer_code,
                        "title": record.title,
                        "market": "sh",
                        "classified_category": category.value,
                        "published_at": record.publish_at_utc,
                        "content_sha256": content_sha256,
                        "pages": parsed.page_count,
                        "usable_pages": sum(page.quality.usable for page in parsed.pages),
                        "downloaded": downloaded,
                        "cache_hit": cache_hit,
                        "new_version": new_version,
                    }
                )
        repository.finish_run(run_id)
    except Exception:
        repository.finish_run(run_id, "terminal_failed")
        raise
    finally:
        engine.dispose()
    return {
        "mode": "live_source",
        "source": "sse",
        "market_scope": "shanghai_only",
        "metadata_only": metadata_only,
        "run_id": run_id,
        "pages_fetched": len(pages),
        "records_discovered": sum(len(page.records) for page in pages),
        "manifest": str(manifest_path),
        "selected": len(outputs),
        "results": outputs,
    }


def fetch_szse_sample(
    *,
    start_date: date,
    end_date: date,
    keyword: str = "",
    stock_code: str = "",
    requested_records: int = 20,
    page_limit: int = 1,
    metadata_only: bool = False,
    settings: AppSettings | None = None,
) -> dict[str, Any]:
    """Discover, download, parse and persist a small SZSE (Shenzhen) sample.

    This is the second independent official source: it must be able to complete
    discovery -> PDF download -> parse on its own for the Shenzhen market.
    """

    settings = settings or AppSettings.from_environment()
    settings.ensure_local_directories()
    upgrade_database(settings.storage.database_path)
    engine = build_engine(settings.storage.database_path)
    repository = Repository(engine)
    query = SzseQuery(
        start_date=start_date,
        end_date=end_date,
        keyword=keyword,
        stock_code=stock_code,
        page_size=50,
        page_limit=page_limit,
    )
    config_hash = hashlib.sha256(
        json.dumps(
            {
                "source": "szse",
                "query": query.model_dump(mode="json"),
                "requested_records": requested_records,
                "contract_version": SZSE_SOURCE_CONTRACT["version"],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    run_id = repository.start_run("live_source", config_hash)
    clock = SystemClock()
    pages: list[SourcePage] = []
    outputs: list[dict[str, Any]] = []
    try:
        with httpx.Client(
            timeout=httpx.Timeout(20.0),
            verify=True,
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": settings.source.user_agent},
        ) as client:
            adapter = SzseAdapter(
                client=client,
                request_executor=_executor(settings, clock),
                user_agent=settings.source.user_agent,
            )
            discovered = adapter.discover(query)
            pages.extend(discovered.pages)
            for page in pages:
                _persist_raw_page(
                    engine=engine,
                    data_dir=settings.storage.data_dir,
                    run_id=run_id,
                    page=page,
                )
            fetched_at = max(
                (page.raw_response.fetched_at for page in pages),
                default=datetime.now(UTC),
            )
            selected = list(discovered.records[:requested_records])
            manifest_path = _write_szse_manifest(
                settings.storage.data_dir,
                run_id,
                query=query,
                records=selected,
                fetched_at=fetched_at,
                source_total=discovered.source_total,
                pages_fetched=len(pages),
            )
            downloader = (
                None
                if metadata_only
                else SafePdfDownloader(
                    client=client,
                    request_executor=_executor(settings, clock),
                    allowed_hosts=tuple(
                        str(host) for host in SZSE_SOURCE_CONTRACT["allowed_pdf_hosts"]
                    ),
                    cas_dir=settings.storage.cas_dir,
                    max_pdf_bytes=settings.source.max_pdf_bytes,
                    max_pdf_pages=settings.source.max_pdf_pages,
                )
            )
            for record in selected:
                if downloader is None:
                    outputs.append(
                        {
                            "source_announcement_id": record.source_announcement_id,
                            "issuer_code": record.issuer_code,
                            "title": record.title,
                            "market": "sz",
                            "published_at": record.publish_at_utc,
                            "pdf_url": record.pdf_url,
                            "pdf_status": "not_requested_metadata_only",
                        }
                    )
                    continue
                cached = repository.latest_pdf_registration(
                    record.source, record.source_announcement_id
                )
                cached_path = (
                    settings.storage.data_dir / str(cached["relative_path"])
                    if cached is not None
                    else None
                )
                cache_hit = bool(
                    cached is not None
                    and str(cached["pdf_url"]) == record.pdf_url
                    and cached_path is not None
                    and cached_path.is_file()
                    and _cached_pdf_is_valid(cached_path, str(cached["content_sha256"]))
                )
                if cache_hit:
                    assert cached is not None and cached_path is not None
                    version_id = str(cached["version_id"])
                    content_sha256 = str(cached["content_sha256"])
                    pdf_path = cached_path
                    new_version = False
                    downloaded = False
                else:
                    pdf = downloader.download(record.pdf_url, run_id=run_id.replace("-", "_"))
                    version_id, new_version = repository.register_pdf_version(
                        source=record.source,
                        source_announcement_id=record.source_announcement_id,
                        issuer_code=record.issuer_code or "",
                        source_url=str(SZSE_SOURCE_CONTRACT["announcement_page"]),
                        pdf_url=record.pdf_url,
                        content_sha256=pdf.sha256,
                        pdf_path=pdf.path,
                        published_at=record.publish_at_utc or fetched_at,
                    )
                    content_sha256 = pdf.sha256
                    pdf_path = pdf.path
                    downloaded = True
                parsed = parse_pdf(pdf_path)
                repository.persist_document(version_id, parsed)
                repository.record_stage(
                    run_id=run_id,
                    version_id=version_id,
                    stage="downloaded",
                    status="succeeded",
                    input_hash=hashlib.sha256(record.pdf_url.encode()).hexdigest(),
                    output_hash=content_sha256,
                )
                repository.record_stage(
                    run_id=run_id,
                    version_id=version_id,
                    stage="text_extracted",
                    status="succeeded",
                    input_hash=content_sha256,
                    output_hash=hashlib.sha256(parsed.full_text.encode()).hexdigest(),
                )
                category = classify_announcement(record.title or "", parsed.full_text)
                repository.record_stage(
                    run_id=run_id,
                    version_id=version_id,
                    stage="classified",
                    status="succeeded",
                    input_hash=hashlib.sha256(parsed.full_text.encode()).hexdigest(),
                    output_hash=hashlib.sha256(category.value.encode()).hexdigest(),
                )
                outputs.append(
                    {
                        "source_announcement_id": record.source_announcement_id,
                        "issuer_code": record.issuer_code,
                        "title": record.title,
                        "market": "sz",
                        "classified_category": category.value,
                        "published_at": record.publish_at_utc,
                        "content_sha256": content_sha256,
                        "pages": parsed.page_count,
                        "usable_pages": sum(page.quality.usable for page in parsed.pages),
                        "downloaded": downloaded,
                        "cache_hit": cache_hit,
                        "new_version": new_version,
                    }
                )
        repository.finish_run(run_id)
    except Exception:
        repository.finish_run(run_id, "terminal_failed")
        raise
    finally:
        engine.dispose()
    return {
        "mode": "live_source",
        "source": "szse",
        "market_scope": "shenzhen_only",
        "metadata_only": metadata_only,
        "run_id": run_id,
        "pages_fetched": len(pages),
        "records_discovered": sum(len(page.records) for page in pages),
        "manifest": str(manifest_path),
        "selected": len(outputs),
        "results": outputs,
    }


def _executor(settings: AppSettings, clock: SystemClock) -> RequestExecutor:
    return RequestExecutor(
        limiter=TokenBucket(
            rate=settings.source.metadata_requests_per_second,
            capacity=settings.source.metadata_burst,
            clock=clock,
        ),
        circuit=CircuitBreaker(
            failure_threshold=settings.source.circuit_failure_threshold,
            cooldown_seconds=settings.source.circuit_cooldown_seconds,
            clock=clock,
        ),
        retry_policy=RetryPolicy(max_retries=settings.source.max_retries),
        clock=clock,
    )


def _persist_raw_page(*, engine: Any, data_dir: Path, run_id: str, page: SourcePage) -> None:
    raw = page.raw_response
    suffix = ".json" if page.actual_source in {"cninfo", "szse"} else ".jsonp"
    relative_path = (
        Path("raw")
        / "source"
        / page.actual_source
        / raw.body_sha256[:2]
        / f"{raw.body_sha256}{suffix}"
    )
    destination = data_dir / relative_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists():
        partial = destination.with_name(f".{destination.name}.{uuid4().hex}.partial")
        try:
            with partial.open("xb") as handle:
                handle.write(raw.body)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(partial, destination)
        finally:
            partial.unlink(missing_ok=True)
    now = raw.fetched_at
    with engine.begin() as connection:
        artifact_id = connection.execute(
            select(Artifact.id).where(Artifact.sha256 == raw.body_sha256)
        ).scalar_one_or_none()
        if artifact_id is None:
            artifact_id = str(uuid4())
            connection.execute(
                insert(Artifact).values(
                    id=artifact_id,
                    kind="source_response",
                    sha256=raw.body_sha256,
                    relative_path=str(relative_path),
                    byte_size=len(raw.body),
                    mime_type=raw.response_headers.get("content-type"),
                    created_at=now,
                )
            )
        connection.execute(
            insert(SourceFetch).values(
                id=str(uuid4()),
                run_id=run_id,
                requested_source=page.requested_source,
                actual_source=page.actual_source,
                fallback_reason=page.fallback_reason,
                circuit_state=page.circuit_state,
                request_fingerprint=raw.request_fingerprint,
                response_artifact_id=artifact_id,
                http_status=raw.status_code,
                response_headers_json=json.dumps(raw.response_headers, sort_keys=True),
                fetched_at=now,
            )
        )


def _write_manifest(data_dir: Path, run_id: str, manifest: Any) -> Path:
    path = data_dir / "manifests" / f"cninfo-{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = manifest.model_dump_json(indent=2).encode("utf-8")
    with path.open("xb") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    return path


def _write_sse_manifest(
    data_dir: Path,
    run_id: str,
    *,
    query: SseQuery,
    records: list[SourceAnnouncement],
    fetched_at: datetime,
    source_total: int | None,
    pages_fetched: int,
) -> Path:
    payload: dict[str, Any] = {
        "manifest_version": "sse_manifest_v1",
        "contract_version": SSE_SOURCE_CONTRACT["version"],
        "market_scope": "shanghai_only",
        "query": query.model_dump(mode="json"),
        "fetched_at": fetched_at.isoformat(),
        "source_total": source_total,
        "pages_fetched": pages_fetched,
        "records": [record.model_dump(mode="json") for record in records],
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    payload["manifest_sha256"] = hashlib.sha256(canonical).hexdigest()
    path = data_dir / "manifests" / f"sse-{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode()
    with path.open("xb") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    return path


def _write_szse_manifest(
    data_dir: Path,
    run_id: str,
    *,
    query: SzseQuery,
    records: list[SourceAnnouncement],
    fetched_at: datetime,
    source_total: int | None,
    pages_fetched: int,
) -> Path:
    payload: dict[str, Any] = {
        "manifest_version": "szse_manifest_v1",
        "contract_version": SZSE_SOURCE_CONTRACT["version"],
        "market_scope": "shenzhen_only",
        "query": query.model_dump(mode="json"),
        "fetched_at": fetched_at.isoformat(),
        "source_total": source_total,
        "pages_fetched": pages_fetched,
        "records": [record.model_dump(mode="json") for record in records],
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    payload["manifest_sha256"] = hashlib.sha256(canonical).hexdigest()
    path = data_dir / "manifests" / f"szse-{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode()
    with path.open("xb") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    return path
