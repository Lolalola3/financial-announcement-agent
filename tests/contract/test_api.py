from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import AppSettings, StorageSettings
from app.storage.db import build_engine, upgrade_database
from app.storage.repository import Repository


def _settings(tmp_path: Path) -> AppSettings:
    return AppSettings(
        storage=StorageSettings(
            data_dir=tmp_path,
            database_path=tmp_path / "api.db",
            raw_dir=tmp_path / "raw",
            cas_dir=tmp_path / "cas",
            review_dir=tmp_path / "review",
        )
    )


def test_openapi_is_typed_and_read_only(tmp_path: Path) -> None:
    with TestClient(create_app(_settings(tmp_path))) as client:
        response = client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert set(schema["paths"]) == {"/health", "/announcements", "/runs/{run_id}", "/reviews"}
    assert all(set(operations) == {"get"} for operations in schema["paths"].values())
    response_schema = schema["paths"]["/announcements"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    assert response_schema["items"]["$ref"].endswith("/AnnouncementSummary")


def test_empty_query_surfaces_and_bounds_are_stable(tmp_path: Path) -> None:
    with TestClient(create_app(_settings(tmp_path))) as client:
        assert client.get("/announcements").json() == []
        assert client.get("/reviews").json() == []
        assert client.get("/announcements", params={"limit": 0}).status_code == 422
        missing = client.get("/runs/missing")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "run not found"}


def test_run_contract_serializes_dates_without_internal_fields(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    upgrade_database(settings.storage.database_path)
    engine = build_engine(settings.storage.database_path)
    try:
        repository = Repository(engine)
        run_id = repository.start_run("replay", "a" * 64)
        repository.finish_run(run_id)
    finally:
        engine.dispose()
    with TestClient(create_app(settings)) as client:
        payload = client.get(f"/runs/{run_id}").json()
    assert set(payload) == {"id", "mode", "status", "started_at", "completed_at"}
    assert payload["id"] == run_id
    assert payload["status"] == "completed"
    assert "config_hash" not in payload


def test_health_contract_never_exposes_paths_or_secrets(tmp_path: Path) -> None:
    with TestClient(create_app(_settings(tmp_path))) as client:
        response = client.get("/health")
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"core_ok", "mode", "api_version"}
    assert payload["mode"] == "localhost_single_writer"
    serialized = response.text.casefold()
    assert "api_key" not in serialized
    assert "cookie" not in serialized
    assert str(tmp_path).casefold() not in serialized
