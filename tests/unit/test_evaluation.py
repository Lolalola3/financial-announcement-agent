from __future__ import annotations

from app.evaluation import wilson_interval


def test_wilson_interval_reports_counts_without_false_precision() -> None:
    low, high = wilson_interval(90, 100)
    assert 0.82 < low < 0.84
    assert 0.94 < high < 0.96
    assert wilson_interval(0, 0) == (0.0, 0.0)
