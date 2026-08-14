from __future__ import annotations

from app.pipeline.revision import decide_revision_relation, normalize_title


def test_revision_requires_same_issuer_and_explicit_reference_for_confirmation() -> None:
    confirmed = decide_revision_relation(
        issuer_code="000001",
        candidate_issuer_code="000001",
        title="关于业绩预告的更正公告",
        body="现对2026-01-01发布的业绩预告进行更正",
        original_title="业绩预告",
        original_announcement_number=None,
        original_date="2026-01-01",
    )
    assert confirmed.relation == "confirmed_supersedes"

    candidate = decide_revision_relation(
        issuer_code="000001",
        candidate_issuer_code="000001",
        title="业绩预告更正公告",
        body="现作更正",
        original_title="业绩预告",
        original_announcement_number=None,
        original_date=None,
    )
    assert candidate.relation == "candidate_supersedes"


def test_revision_never_links_across_issuers() -> None:
    decision = decide_revision_relation(
        issuer_code="000001",
        candidate_issuer_code="600001",
        title="重大合同更正公告",
        body="更正原公告2026-01-01",
        original_title="重大合同公告",
        original_announcement_number=None,
        original_date="2026-01-01",
    )
    assert decision.relation == "none"
    assert normalize_title(" 关于重大合同公告的修订公告 ")
