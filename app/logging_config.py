"""Structured logging that deliberately excludes document and prompt bodies."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from typing import Any

_BLOCKED_KEYS = {
    "authorization",
    "cookie",
    "api_key",
    "prompt",
    "raw_prompt",
    "document_text",
    "full_text",
}
_MESSAGE_PATTERNS = (
    re.compile(r"(?i)(authorization|cookie|api[_-]?key)\s*[:=]\s*(?:bearer\s+)?\S+"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+"),
)


def sanitize_message(message: str) -> str:
    sanitized = message
    for pattern in _MESSAGE_PATTERNS:
        sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized[:2000]


def sanitize_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Remove values that must never enter ordinary logs."""

    sanitized: dict[str, Any] = {}
    for key, value in fields.items():
        if key.lower() in _BLOCKED_KEYS:
            sanitized[key] = "[REDACTED]"
        elif isinstance(value, Mapping):
            sanitized[key] = sanitize_fields(value)
        elif isinstance(value, (list, tuple)):
            sanitized[key] = [
                sanitize_fields(item) if isinstance(item, Mapping) else item for item in value
            ]
        else:
            sanitized[key] = value
    return sanitized


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "level": record.levelname,
            "logger": record.name,
            "message": sanitize_message(record.getMessage()),
        }
        fields = getattr(record, "event_fields", None)
        if isinstance(fields, Mapping):
            payload.update(sanitize_fields(fields))
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
