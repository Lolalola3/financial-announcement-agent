"""Versioned domain enumerations."""

from enum import StrEnum


class AnnouncementCategory(StrEnum):
    EARNINGS_FORECAST = "earnings_forecast"
    MAJOR_CONTRACT = "major_contract"
    DIVIDEND_DISTRIBUTION = "dividend_distribution"
    OWNERSHIP_CHANGE = "ownership_change"
    OTHER = "other"
    AMBIGUOUS = "ambiguous"


class MissingReason(StrEnum):
    SOURCE_MISSING = "source_missing"
    NOT_APPLICABLE = "not_applicable"
    AMBIGUOUS = "ambiguous"
    PARSER_MISSING = "parser_missing"
    MODEL_MISSING = "model_missing"
    OUT_OF_SCOPE = "out_of_scope"


class ExtractionMethod(StrEnum):
    NATIVE_TEXT = "native_text"
    NATIVE_WORDS = "native_words"
    OCR_REPLAY = "ocr_replay"
    OCR_EXTRA = "ocr_extra"


class RevisionRelation(StrEnum):
    NONE = "none"
    CONFIRMED_SUPERSEDES = "confirmed_supersedes"
    CANDIDATE_SUPERSEDES = "candidate_supersedes"
    CANCELLED = "cancelled"


class ScoreStatus(StrEnum):
    ELIGIBLE = "eligible"
    MANUAL_REVIEW = "manual_review"
    INSUFFICIENT_DATA = "insufficient_data"
    TERMINAL_FAILED = "terminal_failed"


class Direction(StrEnum):
    POSITIVE = "positive"
    NEGATIVE = "negative"
    NEUTRAL = "neutral"
    MIXED = "mixed"
    UNCERTAIN = "uncertain"


class TargetDimension(StrEnum):
    EARNINGS = "earnings"
    ORDERS = "orders"
    SHAREHOLDER_RETURN = "shareholder_return"
    OWNERSHIP_RISK = "ownership_risk"


class DecisionSource(StrEnum):
    CODE_RULE = "code_rule"
    LLM_SEMANTIC_WITH_EVIDENCE = "llm_semantic_with_evidence"
    MANUAL_OVERRIDE = "manual_override"


class StageStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    RETRYABLE_FAILED = "retryable_failed"
    TERMINAL_FAILED = "terminal_failed"
    MANUAL_REVIEW = "manual_review"
    SKIPPED = "skipped"
