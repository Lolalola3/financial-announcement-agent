from __future__ import annotations

import pytest

from app.config import AppSettings
from app.doctor import _check_live_profiles


def test_doctor_reports_frozen_source_and_full_llm_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.doctor.load_valid_contract_report",
        lambda *_args, **_kwargs: {"tested_at": "2026-08-12T00:00:00+00:00"},
    )
    monkeypatch.setattr("app.doctor.is_full_contract_report", lambda _value: True)
    source, llm = _check_live_profiles(AppSettings())
    assert source.status == "available"
    assert "first-page" in source.detail
    assert llm.status == "available"
    assert "full mixed exact provider/model contract suite passed" in llm.detail
    assert "refusal remains explicitly unverified" in llm.detail
