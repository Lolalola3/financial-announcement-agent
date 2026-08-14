"""Four frozen category payloads."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, model_validator

from app.domain.facts import DerivedValue, Fact


class PrimaryMetric(StrEnum):
    ATTRIBUTABLE_NET_PROFIT = "attributable_net_profit"
    NET_PROFIT_AFTER_NON_RECURRING_ITEMS = "net_profit_after_non_recurring_items"
    OPERATING_REVENUE = "operating_revenue"
    OTHER = "other"


class ChangeState(StrEnum):
    INCREASE = "increase"
    DECREASE = "decrease"
    TURN_TO_PROFIT = "turn_to_profit"
    FIRST_LOSS = "first_loss"
    TURN_TO_LOSS = "turn_to_loss"
    LOSS_REDUCTION = "loss_reduction"
    CONTINUED_LOSS = "continued_loss"
    MIXED = "mixed"
    UNCERTAIN = "uncertain"


class AccountingStatus(StrEnum):
    PRELIMINARY = "preliminary"
    UNAUDITED = "unaudited"
    AUDITED = "audited"
    UNKNOWN = "unknown"


class EarningsForecastPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    period: Fact[str]
    primary_metric: Fact[PrimaryMetric]
    forecast_lower: Fact[Decimal]
    forecast_upper: Fact[Decimal]
    currency_unit: Fact[str]
    yoy_lower: Fact[Decimal]
    yoy_upper: Fact[Decimal]
    change_state: Fact[ChangeState]
    change_reason: Fact[str]
    accounting_status: Fact[AccountingStatus]
    prior_period_value: Fact[Decimal]
    small_base_guard_reason: DerivedValue[str] | None = None

    @model_validator(mode="after")
    def valid_intervals(self) -> EarningsForecastPayload:
        pairs = (
            (self.forecast_lower, self.forecast_upper, "forecast"),
            (self.yoy_lower, self.yoy_upper, "yoy"),
        )
        for lower, upper, label in pairs:
            if (
                lower.value_normalized is not None
                and upper.value_normalized is not None
                and lower.value_normalized > upper.value_normalized
            ):
                raise ValueError(f"{label} lower bound exceeds upper bound")
        for fact in (self.yoy_lower, self.yoy_upper):
            value = fact.value_normalized
            if value is not None and (value < Decimal("-100") or value > Decimal("100")):
                raise ValueError("yoy ratio exceeds conservative resource bounds")
            if value is not None and fact.unit != "ratio":
                raise ValueError("yoy values require ratio unit")
        for fact in (self.forecast_lower, self.forecast_upper, self.prior_period_value):
            if fact.value_normalized is not None and fact.unit != "CNY_yuan":
                raise ValueError("earnings monetary values require CNY_yuan unit")
        return self


class IssuerRole(StrEnum):
    SELLER = "seller"
    BUYER = "buyer"
    PARTNER = "partner"
    UNCLEAR = "unclear"


class BindingStatus(StrEnum):
    INTENTION = "intention"
    FRAMEWORK = "framework"
    SIGNED_PENDING = "signed_pending"
    CONDITIONALLY_EFFECTIVE = "conditionally_effective"
    EFFECTIVE = "effective"
    IN_PERFORMANCE = "in_performance"
    COMPLETED = "completed"
    UNCLEAR = "unclear"


class BindingStatusV2(StrEnum):
    """Lifecycle used by extraction.v2 without changing the frozen v1 enum."""

    INTENTION = "intention"
    FRAMEWORK = "framework"
    SIGNED_PENDING = "signed_pending"
    CONDITIONALLY_EFFECTIVE = "conditionally_effective"
    EFFECTIVE = "effective"
    IN_PERFORMANCE = "in_performance"
    COMPLETED = "completed"
    TERMINATED = "terminated"
    UNCLEAR = "unclear"


class ContractScope(StrEnum):
    SINGLE_CONTRACT = "single_contract"
    EXPLICIT_AGGREGATE = "explicit_aggregate"
    MULTI_CONTRACT_UNRESOLVED = "multi_contract_unresolved"
    AMBIGUOUS = "ambiguous"


class Ternary(StrEnum):
    YES = "yes"
    NO = "no"
    UNCLEAR = "unclear"


class Uncertainty(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    UNCLEAR = "unclear"


class MajorContractPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    @model_validator(mode="after")
    def financial_values_are_valid(self) -> MajorContractPayload:
        if self.amount.value_normalized is not None and self.amount.value_normalized < 0:
            raise ValueError("contract amount cannot be negative")
        ratio = self.revenue_ratio.value_normalized
        if ratio is not None and not (Decimal(0) <= ratio <= Decimal(1)):
            raise ValueError("revenue ratio must be in 0..1")
        if self.amount.value_normalized is not None and self.currency.value_normalized is None:
            raise ValueError("contract amount requires currency")
        if self.revenue_ratio.value_normalized is not None and self.revenue_ratio.unit != "ratio":
            raise ValueError("revenue ratio requires ratio unit")
        return self

    issuer_role: Fact[IssuerRole]
    counterparty: Fact[str]
    subject: Fact[str]
    amount: Fact[Decimal]
    currency: Fact[str]
    revenue_ratio: Fact[Decimal]
    binding_status: Fact[BindingStatus]
    effective_conditions: Fact[list[str]]
    term: Fact[str]
    related_party: Fact[Ternary]
    performance_uncertainty: Fact[Uncertainty]
    materiality_basis: DerivedValue[str] | None = None


class MajorContractPayloadV2(BaseModel):
    """Backward-incompatible major-contract additions isolated under extraction.v2."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    issuer_role: Fact[IssuerRole]
    counterparty: Fact[str]
    subject: Fact[str]
    amount: Fact[Decimal]
    currency: Fact[str]
    revenue_ratio: Fact[Decimal]
    binding_status: Fact[BindingStatusV2]
    effective_conditions: Fact[list[str]]
    term: Fact[str]
    related_party: Fact[Ternary]
    performance_uncertainty: Fact[Uncertainty]
    contract_scope: DerivedValue[ContractScope]
    materiality_basis: DerivedValue[str] | None = None

    @model_validator(mode="after")
    def financial_values_are_valid(self) -> MajorContractPayloadV2:
        if self.amount.value_normalized is not None and self.amount.value_normalized < 0:
            raise ValueError("contract amount cannot be negative")
        ratio = self.revenue_ratio.value_normalized
        if ratio is not None and not (Decimal(0) <= ratio <= Decimal(1)):
            raise ValueError("revenue ratio must be in 0..1")
        if self.amount.value_normalized is not None and self.currency.value_normalized is None:
            raise ValueError("contract amount requires currency")
        if self.revenue_ratio.value_normalized is not None and self.revenue_ratio.unit != "ratio":
            raise ValueError("revenue ratio requires ratio unit")
        if (
            self.contract_scope.value == ContractScope.MULTI_CONTRACT_UNRESOLVED
            and any(
                fact.value_normalized is not None
                for fact in (self.counterparty, self.subject, self.amount)
            )
        ):
            raise ValueError(
                "unresolved multi-contract announcements cannot emit scalar party, subject, "
                "or amount"
            )
        return self


class DistributionStage(StrEnum):
    PROPOSAL = "proposal"
    BOARD_APPROVED = "board_approved"
    SHAREHOLDER_APPROVED = "shareholder_approved"
    IMPLEMENTATION_ANNOUNCED = "implementation_announced"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    UNCLEAR = "unclear"


class KeyDates(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    record_date: Fact[date]
    ex_date: Fact[date]
    payment_date: Fact[date]


class DividendDistributionPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    @model_validator(mode="after")
    def distributions_are_nonnegative(self) -> DividendDistributionPayload:
        for name in ("base_shares", "cash_per_10", "bonus_per_10", "conversion_per_10"):
            value = getattr(self, name).value_normalized
            if value is not None and value < 0:
                raise ValueError(f"{name} cannot be negative")
        expected_units = {
            "base_shares": "share",
            "cash_per_10": "CNY_per_10_shares",
            "bonus_per_10": "share_per_10",
            "conversion_per_10": "share_per_10",
        }
        for name, unit in expected_units.items():
            fact = getattr(self, name)
            if fact.value_normalized is not None and fact.unit != unit:
                raise ValueError(f"{name} requires {unit} unit")
        return self

    record_year: Fact[str]
    base_shares: Fact[Decimal]
    cash_per_10: Fact[Decimal]
    bonus_per_10: Fact[Decimal]
    conversion_per_10: Fact[Decimal]
    stage: Fact[DistributionStage]
    key_dates: KeyDates
    tax_note: Fact[str]
    distribution_scope: Fact[str]


class HolderRole(StrEnum):
    CONTROLLER = "controller"
    DIRECTOR_SUPERVISOR_EXECUTIVE = "director_supervisor_executive"
    MAJOR_SHAREHOLDER = "major_shareholder"
    OTHER = "other"
    UNCLEAR = "unclear"


class OwnershipAction(StrEnum):
    INCREASE = "increase"
    DECREASE = "decrease"
    EQUITY_RATIO_CHANGE = "equity_ratio_change"
    UNCLEAR = "unclear"


class ChangeMethod(StrEnum):
    CENTRALIZED_BIDDING = "centralized_bidding"
    BLOCK_TRADE = "block_trade"
    AGREEMENT_TRANSFER = "agreement_transfer"
    OTHER = "other"
    UNCLEAR = "unclear"


class CompletionStatus(StrEnum):
    PLANNED = "planned"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    TERMINATED = "terminated"
    UNCLEAR = "unclear"


class ThresholdCrossing(StrEnum):
    NONE = "none"
    CROSSES_5_PERCENT = "crosses_5_percent"
    CONTROL_CHANGE_POSSIBLE = "control_change_possible"
    UNCLEAR = "unclear"


class PriceRange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    lower: Fact[Decimal]
    upper: Fact[Decimal]
    currency: Fact[str]

    @model_validator(mode="after")
    def valid_interval(self) -> PriceRange:
        if (
            self.lower.value_normalized is not None
            and self.upper.value_normalized is not None
            and self.lower.value_normalized > self.upper.value_normalized
        ):
            raise ValueError("price lower bound exceeds upper bound")
        for value in (self.lower.value_normalized, self.upper.value_normalized):
            if value is not None and value < 0:
                raise ValueError("price cannot be negative")
        return self


class OwnershipChangePayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    holder: Fact[str]
    holder_role: Fact[HolderRole]
    action: Fact[OwnershipAction]
    shares: Fact[Decimal]
    ratio_before: Fact[Decimal]
    ratio_after: Fact[Decimal]
    change_ratio: Fact[Decimal]
    method: Fact[ChangeMethod]
    price_or_range: PriceRange
    completion_status: Fact[CompletionStatus]
    threshold_crossing: Fact[ThresholdCrossing]
    purpose_or_reason: Fact[str]

    @model_validator(mode="after")
    def ownership_values_are_valid(self) -> OwnershipChangePayload:
        if self.shares.value_normalized is not None and self.shares.value_normalized < 0:
            raise ValueError("shares cannot be negative")
        for name in ("ratio_before", "ratio_after", "change_ratio"):
            value = getattr(self, name).value_normalized
            if value is not None and not (Decimal(0) <= value <= Decimal(1)):
                raise ValueError(f"{name} must be in 0..1")
            if value is not None and getattr(self, name).unit != "ratio":
                raise ValueError(f"{name} requires ratio unit")
        before = self.ratio_before.value_normalized
        after = self.ratio_after.value_normalized
        change = self.change_ratio.value_normalized
        if (
            before is not None
            and after is not None
            and change is not None
            and abs(abs(after - before) - change) > Decimal("0.0001")
        ):
            raise ValueError("ownership before/after values conflict with change_ratio")
        return self
