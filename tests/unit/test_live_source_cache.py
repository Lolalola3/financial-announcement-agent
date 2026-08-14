from __future__ import annotations

import hashlib
from pathlib import Path

from app.live_source import _cached_pdf_is_valid


def test_cached_pdf_requires_magic_and_matching_sha256(tmp_path: Path) -> None:
    path = tmp_path / "cached.pdf"
    content = b"%PDF-1.7\nminimal cached test"
    path.write_bytes(content)
    expected = hashlib.sha256(content).hexdigest()
    assert _cached_pdf_is_valid(path, expected)

    path.write_bytes(b"tampered")
    assert not _cached_pdf_is_valid(path, expected)
    assert not _cached_pdf_is_valid(tmp_path / "missing.pdf", expected)
