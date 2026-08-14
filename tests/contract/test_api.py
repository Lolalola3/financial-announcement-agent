from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import AppSettings, StorageSettings
from app.demo import run_offline_demo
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
            retrieval_database=tmp_path / "retrieval.db",
        )
    )


def test_openapi_is_typed_and_read_only(tmp_path: Path) -> None:
    with TestClient(create_app(_settings(tmp_path))) as client:
        response = client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert set(schema["paths"]) == {
        "/health",
        "/announcements",
        "/announcements/{analysis_id}",
        "/pages/{version_id}/{page_number}",
        "/runs",
        "/runs/{run_id}",
        "/model-stats",
        "/reviews",
        "/retrieval/search",
        "/retrieval/ask",
    }
    assert all(set(operations) == {"get"} for operations in schema["paths"].values())
    response_schema = schema["paths"]["/announcements"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    assert response_schema["$ref"].endswith("/AnnouncementPage")


def test_empty_query_surfaces_and_bounds_are_stable(tmp_path: Path) -> None:
    with TestClient(create_app(_settings(tmp_path))) as client:
        assert client.get("/announcements").json() == {"total": 0, "items": []}
        assert client.get("/reviews").json() == []
        assert client.get("/runs").json() == []
        assert client.get("/announcements", params={"limit": 0}).status_code == 422
        assert client.get("/pages/version/0").status_code == 422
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
    assert set(payload) == {
        "id",
        "mode",
        "status",
        "started_at",
        "completed_at",
        "stage_events",
        "failure_reasons",
    }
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


def test_missing_retrieval_index_fails_closed_without_internal_paths(tmp_path: Path) -> None:
    with TestClient(create_app(_settings(tmp_path))) as client:
        search = client.get("/retrieval/search", params={"query": "重大合同"})
        ask = client.get("/retrieval/ask", params={"question": "合同金额是多少?"})
    assert search.status_code == 200
    assert search.json() == {
        "mode": "fts",
        "query": "重大合同",
        "hits": [],
        "index_available": False,
        "refused": True,
        "refusal_code": "index_or_model_unavailable",
    }
    assert ask.status_code == 200
    payload = ask.json()
    assert payload["refused"] is True
    assert payload["index_available"] is False
    assert payload["refusal_code"] == "index_or_model_unavailable"
    assert str(tmp_path).casefold() not in ask.text.casefold()


def test_offline_demo_results_are_queryable_page_by_page(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    result = run_offline_demo(settings)
    assert result["processed"] == 4
    with TestClient(create_app(settings)) as client:
        listing = client.get("/announcements", params={"limit": 10}).json()
        assert listing["total"] == 4
        selected = listing["items"][0]
        detail_response = client.get(f"/announcements/{selected['analysis_id']}")
        assert detail_response.status_code == 200
        detail = detail_response.json()
        assert detail["analysis_id"] == selected["analysis_id"]
        assert detail["version_id"] == selected["version_id"]
        assert detail["payload"]
        assert detail["evidence"]
        page_number = detail["evidence"][0]["page_number"]
        page_response = client.get(f"/pages/{detail['version_id']}/{page_number}")
        assert page_response.status_code == 200
        page = page_response.json()
        assert page["version_id"] == detail["version_id"]
        assert page["blocks"]
        assert client.get("/runs").json()
        stats = client.get("/model-stats").json()
    serialized = json.dumps(
        {"detail": detail, "page": page, "stats": stats}, ensure_ascii=False
    ).casefold()
    assert "api_key" not in serialized
    assert "authorization" not in serialized
    assert "raw_prompt" not in serialized
    assert str(tmp_path).casefold() not in serialized
