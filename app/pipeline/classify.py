"""High-precision title/body classification without source-query label leakage."""

from __future__ import annotations

import re

from app.domain.enums import AnnouncementCategory

_RULES: tuple[tuple[AnnouncementCategory, tuple[str, ...]], ...] = (
    (AnnouncementCategory.EARNINGS_FORECAST, ("业绩预告", "业绩预增", "业绩预亏", "业绩修正")),
    (AnnouncementCategory.MAJOR_CONTRACT, ("重大合同", "中标公告", "项目中标", "签订合同")),
    (AnnouncementCategory.DIVIDEND_DISTRIBUTION, ("利润分配", "权益分派", "分红派息", "每10股")),
    (AnnouncementCategory.OWNERSHIP_CHANGE, ("权益变动", "减持", "增持", "协议转让", "持股比例")),
)


def classify_announcement(title: str, body: str) -> AnnouncementCategory:
    title_compact = re.sub(r"\s+", "", title)
    title_matches = {
        category for category, keywords in _RULES if any(word in title_compact for word in keywords)
    }
    if len(title_matches) == 1:
        return next(iter(title_matches))
    evidence_matches = {
        category for category, keywords in _RULES if sum(body.count(word) for word in keywords) >= 2
    }
    combined = title_matches | evidence_matches
    if len(combined) == 1:
        return next(iter(combined))
    if len(combined) > 1:
        return AnnouncementCategory.AMBIGUOUS
    return AnnouncementCategory.OTHER
