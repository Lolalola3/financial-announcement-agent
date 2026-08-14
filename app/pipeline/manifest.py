"""Deterministic raw-manifest and coverage sampling primitives."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.adapters.sources.cninfo import CninfoQuery, SourceAnnouncement

SAMPLER_VERSION: Literal["coverage_sampler_v1"] = "coverage_sampler_v1"


class ManifestSelection(BaseModel):
    model_config = ConfigDict(frozen=True)

    record: SourceAnnouncement
    selection_rank: int = Field(ge=1)
    selection_reason: Literal["market_rotation", "category_hash_fill"]
    sample_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class CategoryShortfall(BaseModel):
    model_config = ConfigDict(frozen=True)

    category: str
    requested: int = Field(ge=0)
    selected: int = Field(ge=0)
    missing: int = Field(ge=0)
    missing_markets: tuple[str, ...] = ()


class CoverageManifest(BaseModel):
    model_config = ConfigDict(frozen=True)

    manifest_version: Literal["manifest_v1"] = "manifest_v1"
    sampler_version: Literal["coverage_sampler_v1"] = SAMPLER_VERSION
    seed: str
    query_parameters: tuple[dict[str, Any], ...]
    fetched_at: datetime
    pages_fetched: int = Field(ge=0)
    source_total: int = Field(ge=0)
    deduplicated_total: int = Field(ge=0)
    requested_per_category: int = Field(ge=0)
    selections: tuple[ManifestSelection, ...]
    shortfalls: tuple[CategoryShortfall, ...]
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def hash_matches_payload(self) -> CoverageManifest:
        if self.manifest_sha256 != calculate_manifest_hash(self.model_dump(mode="json")):
            raise ValueError("manifest_sha256 does not match canonical manifest payload")
        return self


def stable_records(records: list[SourceAnnouncement]) -> list[SourceAnnouncement]:
    """Deduplicate logical identities and apply the frozen stable ordering."""

    by_identity: dict[tuple[str, str], SourceAnnouncement] = {}
    for record in records:
        key = (record.source, record.source_announcement_id)
        existing = by_identity.get(key)
        if existing is None or _stable_key(record) < _stable_key(existing):
            by_identity[key] = record
    return sorted(by_identity.values(), key=_stable_key)


def build_coverage_manifest(
    *,
    records: list[SourceAnnouncement],
    queries: list[CninfoQuery],
    fetched_at: datetime,
    pages_fetched: int,
    source_total: int,
    seed: str,
    requested_per_category: int = 25,
    issuer_category_limit: int = 2,
) -> CoverageManifest:
    if issuer_category_limit < 1:
        raise ValueError("issuer_category_limit must be positive")
    deduplicated = stable_records(records)
    grouped: dict[str, list[SourceAnnouncement]] = defaultdict(list)
    for record in deduplicated:
        grouped[record.category].append(record)

    selections: list[ManifestSelection] = []
    shortfalls: list[CategoryShortfall] = []
    categories = sorted({query.category for query in queries} | set(grouped))
    for category in categories:
        selected = _sample_category(
            grouped.get(category, []),
            seed=seed,
            quota=requested_per_category,
            issuer_category_limit=issuer_category_limit,
        )
        selections.extend(selected)
        selected_markets = {item.record.market for item in selected}
        available_markets = {record.market for record in grouped.get(category, [])}
        missing = max(0, requested_per_category - len(selected))
        shortfalls.append(
            CategoryShortfall(
                category=category,
                requested=requested_per_category,
                selected=len(selected),
                missing=missing,
                missing_markets=tuple(
                    market
                    for market in ("sz", "sh", "bj")
                    if market not in selected_markets or market not in available_markets
                ),
            )
        )

    selections = sorted(
        selections,
        key=lambda item: (item.record.category, item.selection_rank, item.record.logical_identity),
    )
    payload: dict[str, Any] = {
        "manifest_version": "manifest_v1",
        "sampler_version": SAMPLER_VERSION,
        "seed": seed,
        "query_parameters": [
            query.model_dump(mode="json") for query in sorted(queries, key=_query_key)
        ],
        "fetched_at": _canonical_datetime(fetched_at),
        "pages_fetched": pages_fetched,
        "source_total": source_total,
        "deduplicated_total": len(deduplicated),
        "requested_per_category": requested_per_category,
        "selections": [item.model_dump(mode="json") for item in selections],
        "shortfalls": [item.model_dump(mode="json") for item in shortfalls],
    }
    return CoverageManifest(**payload, manifest_sha256=calculate_manifest_hash(payload))


def calculate_manifest_hash(payload: dict[str, Any]) -> str:
    canonical_payload = dict(payload)
    canonical_payload.pop("manifest_sha256", None)
    canonical = json.dumps(
        canonical_payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _sample_category(
    records: list[SourceAnnouncement],
    *,
    seed: str,
    quota: int,
    issuer_category_limit: int,
) -> list[ManifestSelection]:
    ranked = sorted(
        records,
        key=lambda record: (_sample_hash(seed, record), _stable_key(record)),
    )
    selected: list[tuple[SourceAnnouncement, Literal["market_rotation", "category_hash_fill"]]] = []
    selected_ids: set[str] = set()
    issuer_counts: Counter[str] = Counter()

    # Frozen first pass: one eligible record from every market that actually has data.
    for market in ("sz", "sh", "bj"):
        candidate = next(
            (
                record
                for record in ranked
                if record.market == market
                and record.logical_identity not in selected_ids
                and issuer_counts[_issuer_key(record)] < issuer_category_limit
            ),
            None,
        )
        if candidate is None or len(selected) >= quota:
            continue
        selected.append((candidate, "market_rotation"))
        selected_ids.add(candidate.logical_identity)
        issuer_counts[_issuer_key(candidate)] += 1

    for record in ranked:
        if len(selected) >= quota:
            break
        if record.logical_identity in selected_ids:
            continue
        issuer = _issuer_key(record)
        if issuer_counts[issuer] >= issuer_category_limit:
            continue
        selected.append((record, "category_hash_fill"))
        selected_ids.add(record.logical_identity)
        issuer_counts[issuer] += 1

    return [
        ManifestSelection(
            record=record,
            selection_rank=index,
            selection_reason=reason,
            sample_hash=_sample_hash(seed, record),
        )
        for index, (record, reason) in enumerate(selected, start=1)
    ]


def _stable_key(record: SourceAnnouncement) -> tuple[str, str, str]:
    published = record.publish_at_utc.isoformat() if record.publish_at_utc else ""
    return (published, record.issuer_code or "", record.source_announcement_id)


def _sample_hash(seed: str, record: SourceAnnouncement) -> str:
    return hashlib.sha256(f"{seed}{record.logical_identity}".encode()).hexdigest()


def _issuer_key(record: SourceAnnouncement) -> str:
    return record.issuer_code or f"unknown:{record.logical_identity}"


def _canonical_datetime(value: datetime) -> str:
    encoded = value.isoformat()
    return encoded[:-6] + "Z" if encoded.endswith("+00:00") else encoded


def _query_key(query: CninfoQuery) -> tuple[str, str, str, str, int, int]:
    return (
        query.category,
        query.market,
        query.start_date.isoformat(),
        query.end_date.isoformat(),
        query.page_size,
        query.page_limit,
    )
