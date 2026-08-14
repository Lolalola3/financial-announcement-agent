"""Typed, environment-aware application configuration."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parents[1]


class StorageSettings(BaseModel):
    """Local single-writer storage locations."""

    model_config = ConfigDict(frozen=True)

    data_dir: Path = PROJECT_ROOT / "data"
    database_path: Path = PROJECT_ROOT / "data" / "announcement_agent.db"
    raw_dir: Path = PROJECT_ROOT / "data" / "raw"
    cas_dir: Path = PROJECT_ROOT / "data" / "cas"
    review_dir: Path = PROJECT_ROOT / "data" / "review"
    retrieval_database: Path = PROJECT_ROOT / "data" / "retrieval" / "retrieval_v1.db"


class SourceSettings(BaseModel):
    """Conservative source defaults; candidate endpoint is not LIVE-verified."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    endpoint: HttpUrl = HttpUrl("https://www.cninfo.com.cn/new/hisAnnouncement/query")
    allowed_hosts: tuple[str, ...] = (
        "www.cninfo.com.cn",
        "static.cninfo.com.cn",
    )
    szse_allowed_hosts: tuple[str, ...] = (
        "www.szse.cn",
        "disc.static.szse.cn",
        "docs.static.szse.cn",
    )
    user_agent: str = "financial-announcement-agent/0.1 (research MVP; contact configurable)"
    metadata_requests_per_second: float = Field(default=1.0, gt=0, le=1.0)
    metadata_burst: int = Field(default=1, ge=1, le=1)
    pdf_concurrency: int = Field(default=2, ge=1, le=2)
    max_retries: int = Field(default=3, ge=0, le=3)
    circuit_failure_threshold: int = Field(default=5, ge=1)
    circuit_cooldown_seconds: int = Field(default=120, ge=1)
    max_pdf_bytes: int = Field(default=50 * 1024 * 1024, ge=1024)
    max_pdf_pages: int = Field(default=500, ge=1)

    @field_validator("allowed_hosts")
    @classmethod
    def normalize_hosts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(host.lower().rstrip(".") for host in value)


class LLMSettings(BaseModel):
    """Provider config without a secret value."""

    model_config = ConfigDict(frozen=True)

    mode: Literal["replay", "live"] = "replay"
    provider: Literal["deepseek"] = "deepseek"
    adapter_kind: Literal["openai-compatible"] = "openai-compatible"
    base_url: HttpUrl = HttpUrl("https://api.deepseek.com")
    chat_path: str = "/chat/completions"
    model: str = "deepseek-v4-flash"
    api_key_env: str = "DEEPSEEK_API_KEY"
    timeout_seconds: float = Field(default=120, ge=5, le=300)
    max_response_bytes: int = Field(default=2 * 1024 * 1024, ge=1024)
    max_output_tokens: int = Field(default=8192, ge=256, le=32768)
    thinking: Literal["enabled", "disabled"] = "disabled"
    exact_model_validated: bool = False
    tested_at: str | None = None

    @property
    def has_api_key(self) -> bool:
        return bool(os.environ.get(self.api_key_env))


class AppSettings(BaseModel):
    """Root configuration."""

    model_config = ConfigDict(frozen=True)

    storage: StorageSettings = StorageSettings()
    source: SourceSettings = SourceSettings()
    llm: LLMSettings = LLMSettings()
    rubric_path: Path = PROJECT_ROOT / "config" / "rubric_v1.yaml"
    schema_version: str = "extraction.v1"
    parser_version: str = "parser_config_v1"

    @classmethod
    def from_environment(cls) -> AppSettings:
        data_dir = Path(os.environ.get("ANNOUNCEMENT_AGENT_DATA_DIR", PROJECT_ROOT / "data"))
        storage = StorageSettings(
            data_dir=data_dir,
            database_path=Path(
                os.environ.get("ANNOUNCEMENT_AGENT_DB", data_dir / "announcement_agent.db")
            ),
            raw_dir=data_dir / "raw",
            cas_dir=data_dir / "cas",
            review_dir=data_dir / "review",
            retrieval_database=Path(
                os.environ.get(
                    "ANNOUNCEMENT_AGENT_RETRIEVAL_DB",
                    data_dir / "retrieval" / "retrieval_v1.db",
                )
            ),
        )
        source_enabled = os.environ.get("ANNOUNCEMENT_AGENT_SOURCE_ENABLED", "0") == "1"
        mode_value = os.environ.get("ANNOUNCEMENT_AGENT_LLM_MODE", "replay").lower()
        if mode_value not in {"replay", "live"}:
            raise ValueError("ANNOUNCEMENT_AGENT_LLM_MODE must be replay or live")
        return cls(
            storage=storage,
            source=SourceSettings(enabled=source_enabled),
            llm=LLMSettings(
                mode=mode_value,
                model=os.environ.get("DEEPSEEK_MODEL", "deepseek-v4-flash"),
                exact_model_validated=False,
                tested_at=os.environ.get("ANNOUNCEMENT_AGENT_LLM_TESTED_AT"),
            ),
        )

    def ensure_local_directories(self) -> None:
        for path in (
            self.storage.data_dir,
            self.storage.raw_dir,
            self.storage.cas_dir,
            self.storage.review_dir,
            self.storage.retrieval_database.parent,
        ):
            path.mkdir(parents=True, exist_ok=True)
