"""Conservative revision links; uncertain matches remain candidates."""

from __future__ import annotations

import re
from dataclasses import dataclass

_REVISION_WORDS = ("更正", "补充", "修订", "取消")


@dataclass(frozen=True)
class RevisionDecision:
    relation: str
    confidence: str
    reason: str


def normalize_title(title: str) -> str:
    compact = re.sub(r"\s+", "", title)
    compact = re.sub(r"^(?:关于)?", "", compact)
    compact = re.sub(r"(?:更正|补充|修订|取消)(?:公告)?$", "", compact)
    return compact.strip("《》()\uff08\uff09")


def decide_revision_relation(
    *,
    issuer_code: str,
    candidate_issuer_code: str,
    title: str,
    body: str,
    original_title: str,
    original_announcement_number: str | None,
    original_date: str | None,
) -> RevisionDecision:
    if issuer_code != candidate_issuer_code:
        return RevisionDecision("none", "high", "issuer_mismatch")
    if not any(word in title or word in body for word in _REVISION_WORDS):
        return RevisionDecision("none", "high", "no_revision_language")
    explicit_reference = bool(
        (original_announcement_number and original_announcement_number in body)
        or (original_date and original_date in body)
    )
    title_matches = normalize_title(title) == normalize_title(original_title)
    cancelled = "取消" in title or "取消" in body
    if explicit_reference:
        return RevisionDecision(
            "cancelled" if cancelled else "confirmed_supersedes",
            "high",
            "same_issuer_and_explicit_number_or_date_reference",
        )
    if title_matches:
        return RevisionDecision(
            "candidate_supersedes",
            "medium",
            "same_issuer_and_normalized_title_only",
        )
    return RevisionDecision("none", "high", "insufficient_link_evidence")
