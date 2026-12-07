"""Validated local API request contracts."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RequestModel(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")


class PortfolioCreateRequest(RequestModel):
    name: str = Field(min_length=1, max_length=120)
    base_currency: str = Field(default="CNY", min_length=3, max_length=3)
    actor_ref: str = Field(default="local-user", min_length=1, max_length=120)


class AccountCreateRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=120)
    platform: str = Field(min_length=1, max_length=120)
    currency: str = Field(default="CNY", min_length=3, max_length=3)
    actor_ref: str = Field(default="local-user", min_length=1, max_length=120)


class InvestmentContextSetRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    account_id: str = Field(min_length=1, max_length=80)
    actor_ref: str = Field(default="local-user", min_length=1, max_length=120)


class InstrumentCreateRequest(RequestModel):
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=200)
    asset_type: Literal["FUND", "ETF", "STOCK", "INDEX", "CASH"] = "FUND"
    currency: str = Field(default="CNY", min_length=3, max_length=3)
    actor_ref: str = Field(default="local-user", min_length=1, max_length=120)


class InstrumentRoleUpdateRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    role: Literal["CORE", "SATELLITE", "CASH", "WATCH", "UNASSIGNED"]
    expected_current_role: Literal["CORE", "SATELLITE", "CASH", "WATCH", "UNASSIGNED"]
    reason: str = Field(min_length=1, max_length=500)
    actor_ref: str = Field(default="local-user", min_length=1, max_length=120)


class StrategyInstrumentRoleDraftRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    strategy_role: Literal["CORE", "SATELLITE", "CASH", "WATCH", "UNASSIGNED"]
    expected_current_strategy_role: Literal["CORE", "SATELLITE", "CASH", "WATCH", "UNASSIGNED"]
    reason: str = Field(min_length=1, max_length=500)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class StrategyInstrumentConfigDraftRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    instrument_code: str = Field(min_length=1, max_length=40)
    contribution_eligible: bool
    reason: str = Field(min_length=1, max_length=500)
    role: Literal["CORE", "SATELLITE", "CASH", "WATCH", "UNASSIGNED"] | None = None
    target_weight_bps: int | None = Field(default=None, ge=0, le=10000)
    priority: int | None = Field(default=None, ge=0)
    minimum_amount_minor: int | None = Field(default=None, ge=0)
    maximum_amount_minor: int | None = Field(default=None, gt=0)
    benchmark_code: str | None = Field(default=None, min_length=1, max_length=40)
    proxy_suitability: Literal["STRONG", "WEAK", "NOT_APPLICABLE"] | None = None
    thesis_status: Literal["ACTIVE", "REVIEW_REQUIRED", "INVALID"] | None = None
    hard_stop_return_bps: int | None = Field(default=None, ge=-10000, lt=0)
    maximum_position_weight_bps: int | None = Field(default=None, gt=0, le=10000)
    lifecycle_rules: dict[str, Any] | None = None
    redemption_policy: dict[str, Any] | None = None
    exposure_profile: dict[str, Any] | None = None
    fund_destination: str | None = Field(default=None, max_length=200)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class TransactionDraftCreateRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    account_id: str = Field(min_length=1, max_length=80)
    instrument_code: str = Field(min_length=1, max_length=40)
    side: Literal["BUY", "SELL"]
    trade_date: date
    amount: Decimal = Field(gt=0)
    nav: Decimal = Field(gt=0)
    shares: Decimal = Field(gt=0)
    platform: str = Field(min_length=1, max_length=120)
    idempotency_key: str = Field(min_length=1, max_length=200)
    note: str | None = Field(default=None, max_length=1000)
    sell_proposal_id: str | None = Field(default=None, min_length=1, max_length=80)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)

    @model_validator(mode="after")
    def validate_sell_proposal_link(self) -> Self:
        if self.sell_proposal_id is not None and self.side != "SELL":
            raise ValueError("sell_proposal_id is only valid for SELL drafts")
        return self


class OpeningPositionDraftCreateRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    account_id: str = Field(min_length=1, max_length=80)
    instrument_code: str = Field(min_length=1, max_length=40)
    as_of_date: date
    total_shares: Decimal = Field(gt=0)
    cost_amount: Decimal | None = Field(default=None, gt=0)
    average_cost_nav: Decimal | None = Field(default=None, gt=0)
    platform: str = Field(min_length=1, max_length=120)
    idempotency_key: str = Field(min_length=1, max_length=200)
    note: str | None = Field(default=None, max_length=1000)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)

    @model_validator(mode="after")
    def validate_cost_basis(self) -> Self:
        if (self.cost_amount is None) == (self.average_cost_nav is None):
            raise ValueError("provide exactly one of cost_amount or average_cost_nav")
        return self


class TransactionReversalDraftCreateRequest(RequestModel):
    transaction_id: str = Field(min_length=1, max_length=80)
    idempotency_key: str = Field(min_length=1, max_length=200)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class TransactionDraftCommitRequest(RequestModel):
    confirmation_token: str = Field(min_length=1, max_length=200)
    confirmed_by: str = Field(min_length=1, max_length=120)


class MarketNavSnapshotCreateRequest(RequestModel):
    instrument_code: str = Field(min_length=1, max_length=40)
    nav_date: date
    nav: Decimal = Field(gt=0)
    currency: str = Field(default="CNY", min_length=3, max_length=3)
    source_type: Literal["OFFICIAL", "PLATFORM", "AGGREGATOR", "USER"]
    source_name: str = Field(min_length=1, max_length=200)
    source_ref: str | None = Field(default=None, max_length=1000)
    source_lineage: Literal["EASTMONEY", "WIND", "FUND_MANAGER_OFFICIAL", "ALIPAY"] | None = None
    verification_status: Literal["VERIFIED", "UNVERIFIED"] = "UNVERIFIED"
    observed_at: datetime
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class MarketDataCanaryRequest(RequestModel):
    provider_id: Literal["AKSHARE_OPEN_FUND"] = "AKSHARE_OPEN_FUND"
    instrument_code: str | None = Field(default=None, min_length=1, max_length=40)
    as_of_date: date | None = None


class MarketDataSyncRequest(RequestModel):
    provider_id: Literal["AKSHARE_OPEN_FUND"] = "AKSHARE_OPEN_FUND"
    instrument_codes: list[str] = Field(min_length=1, max_length=100)
    as_of_date: date | None = None
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class MarketNavVerificationCreateRequest(RequestModel):
    instrument_code: str = Field(min_length=1, max_length=40)
    nav_date: date
    nav: Decimal = Field(gt=0)
    currency: str = Field(default="CNY", min_length=3, max_length=3)
    source_type: Literal["OFFICIAL", "PLATFORM"]
    source_name: str = Field(min_length=1, max_length=200)
    source_ref: str = Field(min_length=1, max_length=1000)
    source_lineage: Literal["EASTMONEY", "WIND", "FUND_MANAGER_OFFICIAL", "ALIPAY"]
    observed_at: datetime
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class ValuationObservationCreateRequest(RequestModel):
    instrument_code: str = Field(min_length=1, max_length=40)
    metric: Literal["PE", "PB"]
    observation_date: date
    value: Decimal = Field(gt=0)
    source_type: Literal["OFFICIAL", "PROFESSIONAL", "AGGREGATOR", "USER"]
    source_name: str = Field(min_length=1, max_length=200)
    source_ref: str | None = Field(default=None, max_length=1000)
    verification_status: Literal["VERIFIED", "UNVERIFIED"] = "UNVERIFIED"
    observed_at: datetime
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class SatelliteSignalPolicyDraftRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    metric: Literal["PE", "PB"] = "PE"
    entry_max_percentile_bps: int = Field(default=3000, ge=0, le=10000)
    lookback_days: int = Field(default=1826, ge=30, le=7305)
    minimum_sample_count: int = Field(default=30, ge=1, le=10000)
    maximum_observation_age_days: int = Field(default=10, ge=0, le=365)
    allow_warning_data: bool = False
    reason: str = Field(min_length=1, max_length=500)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class SatelliteSignalSnapshotRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    as_of_date: date | None = None
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class LifecycleObservationCreateRequest(RequestModel):
    instrument_code: str = Field(min_length=1, max_length=40)
    observation_type: Literal[
        "RELATIVE_PERFORMANCE",
        "REPLACEMENT_CANDIDATE",
        "OBJECTIVE_STATUS",
        "TOOL_QUALITY",
        "REDEMPTION_TERMS",
        "EXPOSURE_PROFILE",
    ]
    observation_date: date
    facts: dict[str, Any]
    source_type: Literal["OFFICIAL", "PROFESSIONAL", "AGGREGATOR", "PLATFORM", "USER"]
    source_name: str = Field(min_length=1, max_length=200)
    source_ref: str | None = Field(default=None, max_length=1000)
    verification_status: Literal["VERIFIED", "UNVERIFIED"] = "UNVERIFIED"
    observed_at: datetime
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class RiskScanRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    account_id: str = Field(min_length=1, max_length=80)
    as_of_date: date | None = None
    liquidity_amount: Decimal | None = Field(default=None, gt=0)
    liquidity_destination: str | None = Field(default=None, min_length=1, max_length=200)
    include_rule_hits: bool = False


class SellDecisionDraftCreateRequest(RequestModel):
    decision: Literal["APPROVE", "DEFER", "REJECT"]
    user_reason: str | None = Field(default=None, max_length=1000)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class SellFollowupEvaluateRequest(RequestModel):
    as_of_date: date | None = None
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class AutomationPolicyDraftCreateRequest(RequestModel):
    portfolio_id: str | None = Field(default=None, min_length=1, max_length=80)
    job_name: Literal[
        "DAILY_MARKET_SYNC",
        "DAILY_RISK_SCAN",
        "WEEKLY_PLAN_PREPARE",
        "SELL_FOLLOWUP_DUE",
        "SYSTEM_DOCTOR",
        "MONTHLY_REVIEW",
        "QUARTERLY_REVIEW",
        "ANNUAL_REVIEW",
        "WEEKLY_REPORT",
        "WEEKLY_MARKET_DISCOVERY",
        "WATCHLIST_REVIEW_DUE",
        "REVIEW_QUALITY_SNAPSHOT",
        "RESEARCH_COVERAGE_AUDIT",
    ]
    enabled: bool
    schedule: str = Field(min_length=1, max_length=120)
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=80)
    config: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1, max_length=500)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class AutomationJobRunRequest(RequestModel):
    portfolio_id: str | None = Field(default=None, min_length=1, max_length=80)
    job_name: Literal[
        "DAILY_MARKET_SYNC",
        "DAILY_RISK_SCAN",
        "WEEKLY_PLAN_PREPARE",
        "SELL_FOLLOWUP_DUE",
        "SYSTEM_DOCTOR",
        "MONTHLY_REVIEW",
        "QUARTERLY_REVIEW",
        "ANNUAL_REVIEW",
        "WEEKLY_REPORT",
        "WEEKLY_MARKET_DISCOVERY",
        "WATCHLIST_REVIEW_DUE",
        "REVIEW_QUALITY_SNAPSHOT",
        "RESEARCH_COVERAGE_AUDIT",
    ]
    scheduled_for: str | None = Field(default=None, min_length=1, max_length=80)
    actor_ref: str = Field(default="operations-runner", min_length=1, max_length=120)


class AutomationSchedulerJobSnapshot(RequestModel):
    managed_name: str = Field(min_length=1, max_length=120)
    schedule: str = Field(min_length=1, max_length=120)
    enabled: bool
    no_agent: bool
    script: str = Field(min_length=1, max_length=240)
    delivery_target: str = Field(min_length=1, max_length=200)
    last_status: str | None = Field(default=None, max_length=80)
    last_run_at: str | None = Field(default=None, max_length=80)
    next_run_at: str | None = Field(default=None, max_length=80)


class AutomationSchedulerSnapshotRequest(RequestModel):
    profile: str = Field(min_length=1, max_length=80)
    gateway_status: Literal["RUNNING", "STOPPED", "UNKNOWN"]
    jobs: list[AutomationSchedulerJobSnapshot] = Field(max_length=100)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class NotificationDeliveryReceiptRequest(RequestModel):
    outbox_id: str = Field(min_length=1, max_length=80)
    attempt_id: str = Field(min_length=1, max_length=80)
    receipt_token: str = Field(min_length=20, max_length=200)
    outcome: Literal["DELIVERED", "FAILED"]
    provider: str = Field(min_length=1, max_length=120)
    provider_message_id: str | None = Field(default=None, max_length=240)
    evidence: dict[str, Any] = Field(default_factory=dict)
    error_code: str | None = Field(default=None, max_length=120)
    actor_ref: str = Field(
        default="hermes-delivery-adapter",
        min_length=1,
        max_length=120,
    )


class NotificationTestCreateRequest(RequestModel):
    idempotency_key: str = Field(min_length=1, max_length=200)
    confirmation: Literal["SEND_TEST_NOTIFICATION"]
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class CashEventDraftCreateRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    account_id: str = Field(min_length=1, max_length=80)
    event_type: Literal["DEPOSIT", "WITHDRAWAL", "DIVIDEND", "INTEREST", "FEE"]
    event_date: date
    amount: Decimal = Field(gt=0)
    currency: str = Field(default="CNY", min_length=3, max_length=3)
    source: str = Field(min_length=1, max_length=200)
    idempotency_key: str = Field(min_length=1, max_length=200)
    note: str | None = Field(default=None, max_length=1000)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class OfficialNavBackfillObservation(RequestModel):
    instrument_code: str = Field(min_length=1, max_length=40)
    nav_date: date
    nav: Decimal = Field(gt=0)
    observed_at: datetime


class OfficialNavBackfillRequest(RequestModel):
    source_name: str = Field(min_length=1, max_length=200)
    source_ref: str = Field(min_length=1, max_length=1000)
    source_lineage: Literal["FUND_MANAGER_OFFICIAL", "WIND"]
    observations: list[OfficialNavBackfillObservation] = Field(min_length=1, max_length=1000)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class MarketResearchEvidenceRequest(RequestModel):
    instrument_code: str = Field(min_length=1, max_length=40)
    evidence_date: date
    evidence_type: Literal[
        "FUND_PROFILE",
        "HOLDINGS",
        "MANAGER",
        "FEES",
        "BENCHMARK",
        "MARKET_REGIME",
        "OTHER",
    ]
    source_name: str = Field(min_length=1, max_length=200)
    source_ref: str = Field(min_length=1, max_length=1000)
    source_lineage: str = Field(min_length=1, max_length=120)
    facts: dict[str, Any] = Field(min_length=1)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class ResearchCollectionItemRequest(RequestModel):
    instrument_code: str = Field(min_length=1, max_length=40)
    evidence_date: date
    evidence_type: Literal[
        "FUND_PROFILE",
        "HOLDINGS",
        "MANAGER",
        "FEES",
        "BENCHMARK",
        "MARKET_REGIME",
        "OTHER",
    ]
    source_ref: str = Field(min_length=1, max_length=1000)
    facts: dict[str, Any] = Field(min_length=1)


class ResearchCollectionRunRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    connector_key: str = Field(min_length=1, max_length=120)
    adapter_version: str = Field(min_length=1, max_length=120)
    source_name: str = Field(min_length=1, max_length=200)
    source_lineage: str = Field(min_length=1, max_length=120)
    started_at: datetime
    finished_at: datetime
    items: list[ResearchCollectionItemRequest] = Field(min_length=1, max_length=100)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)

    @model_validator(mode="after")
    def validate_collection_times(self) -> Self:
        if self.started_at.utcoffset() is None or self.finished_at.utcoffset() is None:
            raise ValueError("research collection timestamps must include a timezone")
        if self.finished_at < self.started_at:
            raise ValueError("finished_at must not be earlier than started_at")
        return self


class ResearchSourceConfigDraftRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    connector_key: str = Field(min_length=1, max_length=120)
    display_name: str = Field(min_length=1, max_length=200)
    enabled: bool
    evidence_types: list[
        Literal[
            "FUND_PROFILE",
            "HOLDINGS",
            "MANAGER",
            "FEES",
            "BENCHMARK",
            "MARKET_REGIME",
            "OTHER",
        ]
    ] = Field(min_length=1, max_length=7)
    source_lineages: list[str] = Field(min_length=1, max_length=20)
    credential_ref: str | None = Field(default=None, min_length=3, max_length=120)
    reason: str = Field(min_length=1, max_length=1000)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class ResearchCoverageSnapshotRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    instrument_codes: list[str] = Field(min_length=1, max_length=200)
    as_of_date: date
    required_evidence_types: list[
        Literal[
            "FUND_PROFILE",
            "HOLDINGS",
            "MANAGER",
            "FEES",
            "BENCHMARK",
            "MARKET_REGIME",
            "OTHER",
        ]
    ] = Field(min_length=1, max_length=7)
    max_age_days: int = Field(default=120, ge=1, le=730)


class ResearchCollectionTaskClaimRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    connector_key: str = Field(min_length=1, max_length=120)
    adapter_version: str = Field(min_length=1, max_length=120)
    max_tasks: int = Field(default=20, ge=1, le=100)
    lease_seconds: int = Field(default=300, ge=30, le=3600)


class ResearchCollectionTaskCompleteRequest(RequestModel):
    claim_token: str = Field(min_length=20, max_length=200)
    collection_run_id: str = Field(min_length=1, max_length=80)


class ResearchConnectorHealthRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    connector_key: str = Field(min_length=1, max_length=120)
    adapter_version: str = Field(min_length=1, max_length=120)
    observed_at: datetime
    state: Literal["HEALTHY", "DEGRADED", "UNAVAILABLE"]
    reason_code: str = Field(min_length=1, max_length=120)
    latency_ms: int | None = Field(default=None, ge=0, le=3_600_000)

    @model_validator(mode="after")
    def validate_connector_health_time(self) -> Self:
        if self.observed_at.utcoffset() is None:
            raise ValueError("connector health observed_at must include a timezone")
        return self


class MarketDiscoveryScanRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    instrument_codes: list[str] = Field(min_length=1, max_length=200)
    as_of_date: date
    lookback_days: int = Field(default=180, ge=30, le=730)


class ReviewTrendSnapshotRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    as_of_date: date
    review_type: Literal["ALL", "MONTHLY", "QUARTERLY", "ANNUAL"] = "ALL"
    lookback_reviews: int = Field(default=12, ge=1, le=120)


class ReviewQualitySnapshotRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    as_of_date: date
    lookback_reviews: int = Field(default=12, ge=1, le=120)


class ReviewActionDecisionDraftRequest(RequestModel):
    decision: Literal["ACKNOWLEDGE", "RESOLVE"]
    reason: str = Field(min_length=1, max_length=1000)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class ResearchWatchlistTransitionDraftRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    instrument_code: str = Field(min_length=1, max_length=40)
    new_state: Literal[
        "CANDIDATE",
        "OBSERVING",
        "REVIEW_DUE",
        "ADOPTED",
        "REJECTED",
        "ARCHIVED",
    ]
    reason: str = Field(min_length=1, max_length=1000)
    review_due_date: date | None = None
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class ResearchWatchlistReviewSnapshotRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    as_of_date: date


class ReviewActionOutcomeDraftRequest(RequestModel):
    outcome: Literal["COMPLETED", "PARTIAL", "NOT_COMPLETED", "NOT_APPLICABLE"]
    evidence_quality: Literal["VERIFIED", "USER_REPORTED", "UNVERIFIED"]
    evidence_ref: str | None = Field(default=None, max_length=1000)
    note: str = Field(min_length=1, max_length=2000)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class WeeklyPlanDraftCreateRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    account_id: str = Field(min_length=1, max_length=80)
    contribution_amount: Decimal = Field(gt=0)
    plan_date: date
    as_of_date: date | None = None
    idempotency_key: str = Field(min_length=1, max_length=200)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class WeeklyPlanConfirmRequest(RequestModel):
    confirmation_token: str = Field(min_length=1, max_length=200)
    confirmed_by: str = Field(min_length=1, max_length=120)


class WeeklyPlanSkipRequest(WeeklyPlanConfirmRequest):
    reason: str = Field(min_length=1, max_length=500)


class WeeklyPlanSkipDraftCreateRequest(RequestModel):
    reason: str = Field(min_length=1, max_length=500)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class WeeklyNoInvestmentDraftCreateRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    account_id: str = Field(min_length=1, max_length=80)
    period_start: date
    weekly_budget: Decimal = Field(gt=0)
    reason_code: Literal[
        "USER_CHOSE_NO_INVESTMENT",
        "BUDGET_PAUSED_FOR_WEEK",
        "OTHER_EXPLICIT_SKIP",
    ]
    note: str = Field(min_length=1, max_length=1000)
    idempotency_key: str = Field(min_length=1, max_length=200)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class WeeklyNoInvestmentDraftRenewRequest(RequestModel):
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class WeeklyPlanPartialCloseDraftCreateRequest(RequestModel):
    closure_business_date: date
    closure_reason_code: Literal[
        "PLATFORM_LIMIT_REMAINDER_ABANDONED",
        "PERIOD_ENDED_REMAINDER_ABANDONED",
        "USER_DECLINED_REMAINDER",
    ]
    closure_note: str = Field(min_length=1, max_length=1000)
    carry_forward: Literal[False] = False
    idempotency_key: str = Field(min_length=1, max_length=200)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class WeeklyPlanPartialCloseDraftRenewRequest(RequestModel):
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class WeeklyPlanExecutedRequest(RequestModel):
    transaction_ids: list[str] = Field(min_length=1, max_length=100)
    confirmed_by: str = Field(min_length=1, max_length=120)


class WeeklyPlanTransactionLinkRequest(RequestModel):
    transaction_id: str = Field(min_length=1, max_length=80)
    confirmed_by: str = Field(min_length=1, max_length=120)


class WeeklyReportDraftCreateRequest(RequestModel):
    idempotency_key: str = Field(min_length=1, max_length=200)
    regeneration_reason: str | None = Field(default=None, min_length=1, max_length=1000)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class ExternalSubscriptionSubmissionDraftRequest(RequestModel):
    portfolio_id: str = Field(min_length=1, max_length=80)
    account_id: str = Field(min_length=1, max_length=80)
    weekly_plan_id: str | None = Field(default=None, min_length=1, max_length=80)
    instrument_code: str = Field(min_length=1, max_length=40)
    requested_amount: Decimal = Field(gt=0)
    submitted_at: datetime
    submitted_business_date: date
    external_platform: str = Field(min_length=1, max_length=120)
    idempotency_key: str = Field(min_length=1, max_length=200)
    external_reference: str | None = Field(default=None, max_length=200)
    reconcile_subscription_id: str | None = Field(default=None, min_length=1, max_length=80)
    expected_confirmation_date: date | None = None
    source: Literal["USER_REPORTED", "PLATFORM_RECEIPT"] = "USER_REPORTED"
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)

    @model_validator(mode="after")
    def validate_submission_time(self) -> Self:
        if self.submitted_at.utcoffset() is None:
            raise ValueError("submitted_at must include a timezone")
        return self


class ExternalSubscriptionStatusDraftRequest(RequestModel):
    target_status: Literal["PENDING_CONFIRMATION", "CANCELLED", "REJECTED"]
    reason: str = Field(min_length=1, max_length=1000)
    idempotency_key: str = Field(min_length=1, max_length=200)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class ExternalSubscriptionConfirmationDraftRequest(RequestModel):
    confirmed_at: datetime | None = None
    confirmed_at_precision: Literal["EXACT", "DATE_ONLY"] = "EXACT"
    confirmation_business_date: date
    nav_date: date
    nav: Decimal = Field(gt=0)
    confirmed_shares: Decimal = Field(gt=0)
    confirmed_amount: Decimal = Field(gt=0)
    fee: Decimal = Field(default=Decimal("0"), ge=0)
    refunded_amount: Decimal = Field(default=Decimal("0"), ge=0)
    idempotency_key: str = Field(min_length=1, max_length=200)
    external_reference: str | None = Field(default=None, max_length=200)
    order_reference: str | None = Field(default=None, max_length=200)
    reversal_of_confirmation_id: str | None = Field(default=None, max_length=80)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)

    @model_validator(mode="after")
    def validate_confirmation_time(self) -> Self:
        if self.confirmed_at_precision == "EXACT" and self.confirmed_at is None:
            raise ValueError("confirmed_at is required when precision is EXACT")
        if self.confirmed_at is not None and self.confirmed_at.utcoffset() is None:
            raise ValueError("confirmed_at must include a timezone")
        return self


class ExternalSubscriptionDraftCommitRequest(RequestModel):
    confirmation_token: str = Field(min_length=1, max_length=200)
    confirmed_by: str = Field(min_length=1, max_length=120)


class ExternalSubscriptionDraftRenewRequest(RequestModel):
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class ExternalSubscriptionConfirmationDraftReviseRequest(RequestModel):
    expected_payload_hash: str = Field(min_length=64, max_length=64)
    confirmed_at_precision: Literal["EXACT", "DATE_ONLY"]
    confirmed_at: datetime | None = None
    confirmation_business_date: date | None = None
    nav_date: date | None = None
    nav: Decimal | None = Field(default=None, gt=0)
    confirmed_shares: Decimal | None = Field(default=None, gt=0)
    confirmed_amount: Decimal | None = Field(default=None, gt=0)
    fee: Decimal | None = Field(default=None, ge=0)
    refunded_amount: Decimal | None = Field(default=None, ge=0)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)

    @model_validator(mode="after")
    def validate_revised_confirmation_time(self) -> Self:
        if self.confirmed_at is not None and self.confirmed_at.utcoffset() is None:
            raise ValueError("confirmed_at must include a timezone")
        return self


class ExternalSubscriptionConfirmationReversalDraftRequest(RequestModel):
    confirmation_id: str = Field(min_length=1, max_length=80)
    reason: str = Field(min_length=1, max_length=1000)
    idempotency_key: str = Field(min_length=1, max_length=200)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class ExternalSubscriptionTransactionDraftRequest(RequestModel):
    idempotency_key: str = Field(min_length=1, max_length=200)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class ExternalSubscriptionTransactionDraftReviseRequest(RequestModel):
    expected_payload_hash: str = Field(min_length=64, max_length=64)
    expected_gross_amount: Decimal = Field(gt=0)
    actor_ref: str = Field(default="hermes", min_length=1, max_length=120)


class ExternalSubscriptionTransactionCommitRequest(RequestModel):
    confirmation_token: str = Field(min_length=1, max_length=200)
    confirmed_by: str = Field(min_length=1, max_length=120)


class BackgroundRunRequest(AutomationJobRunRequest):
    scheduler_generation: str = Field(min_length=1, max_length=80)
    scheduler_policy_hash: str = Field(min_length=1, max_length=80)


class SchedulerChangeRequest(RequestModel):
    target: Literal["WINDOWS", "HERMES", "PAUSED"]
    actor_ref: str = Field(default="local-user", min_length=1, max_length=120)


class SchedulerHeartbeatRequest(RequestModel):
    generation: str = Field(min_length=1, max_length=80)
    failures: list[dict[str, Any]] = Field(default_factory=list, max_length=30)
    pending_count: int = Field(ge=0)
