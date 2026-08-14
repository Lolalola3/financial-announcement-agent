"""Core/extra environment diagnostics."""

from __future__ import annotations

import importlib.util
import os
import platform
import sqlite3
import sys
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from app.adapters.sources.cninfo import CNINFO_SOURCE_CONTRACT
from app.config import PROJECT_ROOT, AppSettings
from app.live_llm import is_full_contract_report, load_valid_contract_report
from app.live_reports import load_valid_cninfo_report
from app.rubric import load_rubric
from app.storage.db import build_engine, upgrade_database


class DoctorCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    status: str
    blocking: bool
    detail: str


class DoctorReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    core_ok: bool
    checks: tuple[DoctorCheck, ...]


def _check_python() -> DoctorCheck:
    ok = sys.version_info[:2] == (3, 11)
    return DoctorCheck(
        name="python",
        status="pass" if ok else "fail",
        blocking=True,
        detail=f"{platform.python_implementation()} {platform.python_version()}; requires 3.11.x",
    )


def _check_sqlite() -> tuple[DoctorCheck, DoctorCheck]:
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("select json_valid('{\"ok\":true}')").fetchone()
        core = DoctorCheck(
            name="sqlite_core",
            status="pass",
            blocking=True,
            detail=f"SQLite {sqlite3.sqlite_version}; JSON functions available",
        )
        try:
            connection.execute("create virtual table probe_fts using fts5(text)")
            retrieval_report = PROJECT_ROOT / "evals" / "reports" / "retrieval-v4.json"
            if retrieval_report.is_file():
                fts_detail = (
                    "FTS5 available; optional Chinese hybrid page retrieval has a frozen "
                    "20-query evaluation report"
                )
                fts_status = "available"
            else:
                fts_detail = "FTS5 available; optional retrieval evaluation is not present"
                fts_status = "info"
        except sqlite3.OperationalError as exc:
            fts_detail = f"FTS5 unavailable (allowed for Core): {exc}"
            fts_status = "unavailable"
        fts = DoctorCheck(
            name="fts5_extra",
            status=fts_status,
            blocking=False,
            detail=fts_detail,
        )
        return core, fts
    finally:
        connection.close()


def _check_paths(settings: AppSettings) -> DoctorCheck:
    try:
        settings.ensure_local_directories()
        with tempfile.NamedTemporaryFile(
            prefix="doctor-", suffix=".tmp", dir=settings.storage.data_dir, delete=True
        ) as handle:
            handle.write(b"ok")
            handle.flush()
            os.fsync(handle.fileno())
        return DoctorCheck(
            name="local_storage",
            status="pass",
            blocking=True,
            detail=f"writable local data directory: {settings.storage.data_dir}",
        )
    except OSError as exc:
        return DoctorCheck(
            name="local_storage", status="fail", blocking=True, detail=f"not writable: {exc}"
        )


def _check_rubric(settings: AppSettings) -> DoctorCheck:
    try:
        rubric = load_rubric(settings.rubric_path)
        return DoctorCheck(
            name="rubric",
            status="pass",
            blocking=True,
            detail=f"{rubric.version}; 4 categories and executable scoring invariants validated",
        )
    except (OSError, ValueError) as exc:
        return DoctorCheck(name="rubric", status="fail", blocking=True, detail=str(exc))


def _check_migration(settings: AppSettings) -> DoctorCheck:
    try:
        settings.storage.data_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="doctor-migration-", dir=settings.storage.data_dir
        ) as tmp:
            database_path = Path(tmp) / "probe.db"
            upgrade_database(database_path)
            engine = build_engine(database_path)
            try:
                with engine.connect() as connection:
                    revision = connection.execute(
                        text("select version_num from alembic_version")
                    ).scalar_one()
            finally:
                engine.dispose()
        return DoctorCheck(
            name="database_migration",
            status="pass",
            blocking=True,
            detail=f"empty database upgraded to {revision}",
        )
    except Exception as exc:  # doctor must report third-party/migration failures coherently
        return DoctorCheck(
            name="database_migration", status="fail", blocking=True, detail=type(exc).__name__
        )


def _extra_probe(module: str, name: str, note: str) -> DoctorCheck:
    available = importlib.util.find_spec(module) is not None
    return DoctorCheck(
        name=name,
        status="available" if available else "unavailable",
        blocking=False,
        detail=note,
    )


def _check_live_profiles(settings: AppSettings) -> tuple[DoctorCheck, DoctorCheck]:
    source_report = load_valid_cninfo_report(
        PROJECT_ROOT / "evals" / "reports" / "cninfo-live-engineering-summary.json"
    )
    source_verified = (
        CNINFO_SOURCE_CONTRACT["verification_status"] == "live_smoke_verified"
        and source_report is not None
    )
    source = DoctorCheck(
        name="source_live",
        status="available" if source_verified else "unverified",
        blocking=False,
        detail=(
            "CNINFO three-market first-page/PDF contract has tracked LIVE evidence; "
            "multi-page rules use frozen fixtures and network fetch remains explicit"
            if source_verified
            else "candidate CNINFO contract has no LIVE verification record"
        ),
    )
    contract = load_valid_contract_report(
        PROJECT_ROOT / "evals" / "reports" / "deepseek-contract-live-v6.json",
        expected_settings=settings.llm,
    )
    llm_ready = is_full_contract_report(contract)
    if llm_ready and contract is not None:
        llm_detail = (
            "full mixed exact provider/model contract suite passed at "
            f"{contract['tested_at']}; refusal remains explicitly unverified"
        )
    elif contract is not None:
        llm_detail = (
            f"exact model minimum JSON contract passed at {contract['tested_at']}; "
            "full typed extraction/repair suite remains blocked"
        )
    else:
        llm_detail = (
            "DeepSeek exact contract is not enabled in this process; Replay remains available"
        )
    llm = DoctorCheck(
        name="llm_live",
        status="available" if llm_ready else ("partial" if contract is not None else "blocked"),
        blocking=False,
        detail=llm_detail,
    )
    return source, llm


def run_doctor(settings: AppSettings | None = None) -> DoctorReport:
    settings = settings or AppSettings.from_environment()
    sqlite_core, fts = _check_sqlite()
    source, llm = _check_live_profiles(settings)
    checks = (
        _check_python(),
        sqlite_core,
        _check_paths(settings),
        _check_rubric(settings),
        _check_migration(settings),
        fts,
        _extra_probe("fastapi", "fastapi_extra", "Day 5+ extra; never blocks Core"),
        _extra_probe("streamlit", "streamlit_extra", "local read-only UI; never blocks Core"),
        _extra_probe(
            "sentence_transformers",
            "rag_embedding_extra",
            "optional CPU hybrid retrieval; never blocks Core",
        ),
        _extra_probe("paddleocr", "ocr_extra", "optional OCR execution; never blocks Core"),
        source,
        llm,
    )
    core_ok = all(check.status == "pass" for check in checks if check.blocking)
    return DoctorReport(core_ok=core_ok, checks=checks)
