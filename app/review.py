"""Portable review bundles; imports always create a new analysis version."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import uuid4

from app.config import AppSettings
from app.domain.extraction import analysis_output_adapter
from app.pipeline.score import align_analysis_validation, score_analysis
from app.rubric import load_rubric
from app.storage.db import build_engine, upgrade_database
from app.storage.repository import Repository


def _binding_hash(bundle: dict[str, object]) -> str:
    binding = {
        key: bundle[key]
        for key in (
            "bundle_version",
            "review_id",
            "original_analysis_id",
            "bundle_hash",
            "reasons",
        )
    }
    canonical = json.dumps(
        binding, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(canonical).hexdigest()


def _evidence_map(value: object) -> dict[str, object]:
    found: dict[str, object] = {}
    if isinstance(value, dict):
        if "evidence_id" in value and "evidence_text" in value:
            found[str(value["evidence_id"])] = value
        else:
            for child in value.values():
                found.update(_evidence_map(child))
    elif isinstance(value, list):
        for child in value:
            found.update(_evidence_map(child))
    return found


def export_reviews(output: Path, settings: AppSettings | None = None) -> int:
    settings = settings or AppSettings.from_environment()
    upgrade_database(settings.storage.database_path)
    engine = build_engine(settings.storage.database_path)
    try:
        rows = Repository(engine).open_reviews()
        bundles = []
        for row in rows:
            analysis = analysis_output_adapter.validate_json(str(row["payload_json"]))
            bundle: dict[str, object] = {
                "bundle_version": "review_bundle.v1",
                "review_id": row["review_id"],
                "original_analysis_id": row["extraction_id"],
                "bundle_hash": row["bundle_hash"],
                "reasons": json.loads(str(row["reasons_json"])),
                "corrected_analysis": analysis.model_dump(mode="json"),
            }
            bundle["binding_sha256"] = _binding_hash(bundle)
            bundles.append(bundle)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(bundles, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        return len(bundles)
    finally:
        engine.dispose()


def import_reviews(input_path: Path, settings: AppSettings | None = None) -> int:
    settings = settings or AppSettings.from_environment()
    raw = json.loads(input_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("review import root must be a list")
    upgrade_database(settings.storage.database_path)
    engine = build_engine(settings.storage.database_path)
    repository = Repository(engine)
    rubric = load_rubric(settings.rubric_path)
    run_id = repository.start_run(
        "manual_review", hashlib.sha256(input_path.read_bytes()).hexdigest()
    )
    imported = 0
    try:
        for bundle in raw:
            if not isinstance(bundle, dict) or bundle.get("bundle_version") != "review_bundle.v1":
                raise ValueError("unsupported review bundle")
            original_id = str(bundle["original_analysis_id"])
            if bundle.get("binding_sha256") != _binding_hash(bundle):
                raise ValueError("review bundle binding hash mismatch")
            if not repository.review_matches(
                str(bundle["review_id"]), original_id, str(bundle["bundle_hash"])
            ):
                raise ValueError("review bundle is not bound to an open database review")
            original = repository.get_analysis(original_id)
            corrected_raw = bundle.get("corrected_analysis")
            if not isinstance(corrected_raw, dict):
                raise ValueError("corrected_analysis must be an object")
            corrected_raw = dict(corrected_raw)
            corrected_raw["analysis_id"] = str(uuid4())
            corrected = analysis_output_adapter.validate_python(corrected_raw)
            if corrected.announcement_version_id != original.announcement_version_id:
                raise ValueError("review cannot move an analysis to another announcement version")
            if corrected.predicted_category != original.predicted_category:
                raise ValueError("category changes require a specialist reclassification workflow")
            if _evidence_map(corrected.model_dump(mode="json")) != _evidence_map(
                original.model_dump(mode="json")
            ):
                raise ValueError("generic review import cannot alter evidence locations or text")
            inherited_quality = original.validation.quality_score
            score = score_analysis(
                corrected,
                rubric,
                text_quality=inherited_quality,
                page_coverage=inherited_quality,
            )
            corrected = align_analysis_validation(corrected, score)
            repository.persist_analysis_and_score(
                run_id=run_id,
                version_id=corrected.announcement_version_id,
                analysis=corrected,
                score=score,
                source_kind="manual_override",
                parent_extraction_id=original_id,
            )
            repository.resolve_review(str(bundle["review_id"]), corrected.analysis_id)
            imported += 1
        repository.finish_run(run_id)
        return imported
    except Exception:
        repository.finish_run(run_id, "terminal_failed")
        raise
    finally:
        engine.dispose()
