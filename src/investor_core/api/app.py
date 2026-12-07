"""Core HTTP API entry point."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from investor_core.api.schemas import (
    AccountCreateRequest,
    AutomationJobRunRequest,
    AutomationPolicyDraftCreateRequest,
    AutomationSchedulerSnapshotRequest,
    BackgroundRunRequest,
    CashEventDraftCreateRequest,
    ExternalSubscriptionConfirmationDraftRequest,
    ExternalSubscriptionConfirmationDraftReviseRequest,
    ExternalSubscriptionConfirmationReversalDraftRequest,
    ExternalSubscriptionDraftCommitRequest,
    ExternalSubscriptionDraftRenewRequest,
    ExternalSubscriptionStatusDraftRequest,
    ExternalSubscriptionSubmissionDraftRequest,
    ExternalSubscriptionTransactionCommitRequest,
    ExternalSubscriptionTransactionDraftRequest,
    ExternalSubscriptionTransactionDraftReviseRequest,
    InstrumentCreateRequest,
    InstrumentRoleUpdateRequest,
    InvestmentContextSetRequest,
    LifecycleObservationCreateRequest,
    MarketDataCanaryRequest,
    MarketDataSyncRequest,
    MarketDiscoveryScanRequest,
    MarketNavSnapshotCreateRequest,
    MarketNavVerificationCreateRequest,
    MarketResearchEvidenceRequest,
    NotificationDeliveryReceiptRequest,
    NotificationTestCreateRequest,
    OfficialNavBackfillRequest,
    OpeningPositionDraftCreateRequest,
    PortfolioCreateRequest,
    ResearchCollectionRunRequest,
    ResearchCollectionTaskClaimRequest,
    ResearchCollectionTaskCompleteRequest,
    ResearchConnectorHealthRequest,
    ResearchCoverageSnapshotRequest,
    ResearchSourceConfigDraftRequest,
    ResearchWatchlistReviewSnapshotRequest,
    ResearchWatchlistTransitionDraftRequest,
    ReviewActionDecisionDraftRequest,
    ReviewActionOutcomeDraftRequest,
    ReviewQualitySnapshotRequest,
    ReviewTrendSnapshotRequest,
    RiskScanRequest,
    SatelliteSignalPolicyDraftRequest,
    SatelliteSignalSnapshotRequest,
    SchedulerChangeRequest,
    SchedulerHeartbeatRequest,
    SellDecisionDraftCreateRequest,
    SellFollowupEvaluateRequest,
    StrategyInstrumentConfigDraftRequest,
    StrategyInstrumentRoleDraftRequest,
    TransactionDraftCommitRequest,
    TransactionDraftCreateRequest,
    TransactionReversalDraftCreateRequest,
    ValuationObservationCreateRequest,
    WeeklyNoInvestmentDraftCreateRequest,
    WeeklyNoInvestmentDraftRenewRequest,
    WeeklyPlanConfirmRequest,
    WeeklyPlanDraftCreateRequest,
    WeeklyPlanExecutedRequest,
    WeeklyPlanPartialCloseDraftCreateRequest,
    WeeklyPlanPartialCloseDraftRenewRequest,
    WeeklyPlanSkipDraftCreateRequest,
    WeeklyPlanSkipRequest,
    WeeklyPlanTransactionLinkRequest,
    WeeklyReportDraftCreateRequest,
)
from investor_core.api.shadow import register_shadow_routes
from investor_core.benchmarks import (
    BenchmarkService,
    DiagnosticInput,
    MappingApproval,
    MappingDraft,
)
from investor_core.capital import CapitalService
from investor_core.config import Settings, get_settings
from investor_core.decision_context import execution_context, research_context
from investor_core.delta_review_service import ObservationSave, ReviewService, SnapshotService
from investor_core.execution import ConstraintDraft, ExecutionService, QuotaCapture, SourceArchive
from investor_core.health import build_doctor_report
from investor_core.holding_review import HoldingReviewService, ReviewCapture, ReviewHandling
from investor_core.ledger import LedgerError, LedgerService
from investor_core.logging_config import build_uvicorn_log_config
from investor_core.manual_decisions import ManualDecisionDraft, ManualDecisionService
from investor_core.market_data import MarketDataService
from investor_core.market_sync import MarketSyncService
from investor_core.notebook import CaseDraft, JournalEntry, NotebookService, risk_coverage
from investor_core.operations import OperationsService
from investor_core.peer_models import PeerStudy
from investor_core.peer_research import PeerResearchService
from investor_core.performance import PerformanceService
from investor_core.planning import PlanningService
from investor_core.research import ResearchService
from investor_core.research_summary import notification_status, portfolio_summary
from investor_core.research_updates import ResearchUpdates, UpdateRequest
from investor_core.risk import RiskService
from investor_core.scheduler import SchedulerService
from investor_core.signals import SignalService
from investor_core.strategy import StrategyService
from investor_core.subscriptions import SubscriptionService
from investor_core.thesis import ThesisConfirmation, ThesisDraft, ThesisObservation, ThesisService
from investor_core.version import __version__
from investor_core.weekly_reports import WeeklyReportService
from investor_core.workspace import WorkspaceService


def success(
    data: Any,
    *,
    warnings: list[str] | None = None,
    data_quality: str = "PASS",
) -> dict[str, Any]:
    return {
        "ok": True,
        "data": data,
        "meta": {"schema_version": "1.0", "data_quality": data_quality},
        "warnings": warnings or [],
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    runtime_settings = settings or get_settings()
    ledger = LedgerService(runtime_settings)
    market_data = MarketDataService(runtime_settings)
    market_sync = MarketSyncService(runtime_settings)
    strategies = StrategyService(runtime_settings)
    planning = PlanningService(runtime_settings)
    risk = RiskService(runtime_settings)
    signals = SignalService(runtime_settings)
    operations = OperationsService(runtime_settings)
    scheduler = SchedulerService(operations)
    performance = PerformanceService(runtime_settings)
    capital = CapitalService(runtime_settings)
    research = ResearchService(runtime_settings)
    execution = ExecutionService(research)
    notebook = NotebookService(research)
    theses = ThesisService(notebook)
    benchmarks = BenchmarkService(notebook)
    holding_reviews = HoldingReviewService(benchmarks, theses, market_data)
    workspace = WorkspaceService(runtime_settings)
    subscriptions = SubscriptionService(runtime_settings)
    weekly_reports = WeeklyReportService(runtime_settings)
    manual_decisions = ManualDecisionService(notebook, planning, weekly_reports)
    app = FastAPI(
        title="Value DCA Investor Core",
        version=__version__,
        docs_url=None if runtime_settings.environment == "production" else "/docs",
        redoc_url=None,
    )

    @app.exception_handler(LedgerError)
    async def ledger_error_handler(_request: Request, exc: LedgerError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "ok": False,
                "data": {},
                "meta": {"schema_version": "1.0", "data_quality": "PASS"},
                "warnings": [],
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                },
            },
        )

    register_shadow_routes(app, research)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": runtime_settings.app_name, "version": __version__}

    @app.get("/ready")
    def ready() -> dict[str, object]:
        report = build_doctor_report(runtime_settings)
        if report.status == "FAIL":
            raise HTTPException(status_code=503, detail=report.model_dump(mode="json"))
        return report.model_dump(mode="json")

    @app.get("/v1/background-scheduler")
    def background_status() -> dict[str, Any]:
        return success(scheduler.status())

    @app.get("/v1/background-scheduler/preview")
    def background_preview(target: str = "WINDOWS") -> dict[str, Any]:
        return success(scheduler.preview(target=target))

    @app.post("/v1/background-scheduler/drafts")
    def background_draft(request: SchedulerChangeRequest) -> dict[str, Any]:
        return success(scheduler.create_draft(**request.model_dump()))

    @app.post("/v1/background-scheduler/drafts/{draft_id}/commit")
    def background_commit(draft_id: str, request: TransactionDraftCommitRequest) -> dict[str, Any]:
        return success(scheduler.commit(draft_id=draft_id, **request.model_dump()))

    @app.post("/v1/background-scheduler/heartbeat")
    def background_heartbeat(request: SchedulerHeartbeatRequest) -> dict[str, Any]:
        return success(scheduler.heartbeat(**request.model_dump()))

    @app.post("/v1/background-scheduler/run")
    def background_run(request: BackgroundRunRequest) -> dict[str, Any]:
        return automation_run(request)

    @app.post("/v1/automation-policy-drafts")
    def automation_policy_draft_create(
        request: AutomationPolicyDraftCreateRequest,
    ) -> dict[str, Any]:
        return success(operations.create_policy_draft(**request.model_dump()))

    @app.get("/v1/automation-policy-drafts/{draft_id}")
    def automation_policy_draft_get(draft_id: str) -> dict[str, Any]:
        return success(operations.get_policy_draft(draft_id=draft_id))

    @app.post("/v1/automation-policy-drafts/{draft_id}/commit")
    def automation_policy_draft_commit(
        draft_id: str,
        request: TransactionDraftCommitRequest,
    ) -> dict[str, Any]:
        return success(
            operations.commit_policy_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.get("/v1/automation-policies")
    def automation_policy_list(
        portfolio_id: str | None = None,
        active_only: bool = True,
    ) -> dict[str, Any]:
        return success(
            {
                "items": operations.list_policies(
                    portfolio_id=portfolio_id,
                    active_only=active_only,
                )
            }
        )

    @app.post("/v1/automation-runs")
    def automation_run(request: AutomationJobRunRequest) -> dict[str, Any]:
        result = operations.run_job(**request.model_dump())
        quality = (
            "SOURCE_ERROR"
            if result["job_run"]["status"] == "FAILED"
            else ("WARNING" if result["job_run"]["status"] == "DEGRADED" else "PASS")
        )
        return success(
            result,
            warnings=(
                ["Automation run failed or produced degraded facts"] if quality != "PASS" else []
            ),
            data_quality=quality,
        )

    @app.get("/v1/automation-runs")
    def automation_run_list(
        job_name: str | None = None,
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": operations.list_runs(
                    job_name=job_name,
                    status=status,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/automation-status")
    def automation_status() -> dict[str, Any]:
        return success(operations.status_summary())

    @app.get("/v1/automation-scheduler-manifest")
    def automation_scheduler_manifest(profile: str = "investor") -> dict[str, Any]:
        return success(operations.scheduler_manifest(profile=profile))

    @app.post("/v1/automation-scheduler-snapshots")
    def automation_scheduler_snapshot_record(
        request: AutomationSchedulerSnapshotRequest,
    ) -> dict[str, Any]:
        return success(
            operations.record_scheduler_snapshot(
                **request.model_dump(),
            )
        )

    @app.post("/v1/automation-retries/run")
    def automation_retries_run(
        limit: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        return success(operations.retry_due(limit=limit))

    @app.get("/v1/automation-missed-runs")
    def automation_missed_run_list(
        grace_minutes: int = Query(default=10, ge=1, le=1440),
        lookback_days: int = Query(default=7, ge=1, le=31),
        limit: int = Query(default=100, ge=1, le=100),
    ) -> dict[str, Any]:
        return success(
            {
                "items": operations.list_missed_runs(
                    grace_minutes=grace_minutes,
                    lookback_days=lookback_days,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/automation-recovery/run")
    def automation_recovery_run(
        limit: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        return success(operations.recover_due(limit=limit))

    @app.get("/v1/report-bundles")
    def report_bundle_list(
        portfolio_id: str | None = None,
        bundle_type: str | None = None,
        delivery_action: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": operations.list_report_bundles(
                    portfolio_id=portfolio_id,
                    bundle_type=bundle_type,
                    delivery_action=delivery_action,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/alerts")
    def alert_list(
        portfolio_id: str | None = None,
        status: str | None = "OPEN",
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": operations.list_alerts(
                    portfolio_id=portfolio_id,
                    status=status,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/notification-outbox")
    def notification_outbox_list(
        status: str | None = "PENDING",
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success({"items": operations.list_outbox(status=status, limit=limit)})

    @app.post("/v1/notification-tests")
    def notification_test_create(
        request: NotificationTestCreateRequest,
    ) -> dict[str, Any]:
        return success(operations.create_notification_test(**request.model_dump()))

    @app.get("/v1/notification-tests/{test_request_id}")
    def notification_test_get(test_request_id: str) -> dict[str, Any]:
        return success(operations.get_notification_test(test_request_id=test_request_id))

    @app.post("/v1/notification-deliveries/claim")
    def notification_delivery_claim(
        delivery_target: str | None = None,
        limit: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        return success(
            operations.claim_delivery_attempts(
                delivery_target=delivery_target,
                limit=limit,
            )
        )

    @app.post("/v1/notification-deliveries/receipt")
    def notification_delivery_receipt(
        request: NotificationDeliveryReceiptRequest,
    ) -> dict[str, Any]:
        return success(
            operations.record_delivery_receipt(
                **request.model_dump(),
            )
        )

    @app.get("/v1/notification-delivery-attempts")
    def notification_delivery_attempt_list(
        outbox_id: str | None = None,
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": operations.list_delivery_attempts(
                    outbox_id=outbox_id,
                    status=status,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/portfolio-performance")
    def portfolio_performance_get(
        portfolio_id: str,
        period_start: date,
        period_end: date,
        period_type: str = "CUSTOM",
    ) -> dict[str, Any]:
        result = performance.calculate(
            portfolio_id=portfolio_id,
            period_start=period_start,
            period_end=period_end,
            period_type=period_type,
            persist=False,
        )
        quality = str(result["data_quality"])
        return success(
            result,
            warnings=list(result["warnings"]),
            data_quality=quality,
        )

    @app.get("/v1/periodic-reviews")
    def periodic_review_list(
        portfolio_id: str,
        review_type: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": performance.list_reviews(
                    portfolio_id=portfolio_id,
                    review_type=review_type,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/review-trend-snapshots")
    def review_trend_snapshot_build(
        request: ReviewTrendSnapshotRequest,
    ) -> dict[str, Any]:
        result = performance.build_review_trend(**request.model_dump())
        return success(
            result,
            warnings=(
                ["Review trend contains incomplete or limited source facts"]
                if result["data_quality"] != "PASS"
                else []
            ),
            data_quality=str(result["data_quality"]),
        )

    @app.get("/v1/review-trend-snapshots")
    def review_trend_snapshot_list(
        portfolio_id: str,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": performance.list_review_trends(
                    portfolio_id=portfolio_id,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/review-quality-snapshots")
    def review_quality_snapshot_build(
        request: ReviewQualitySnapshotRequest,
    ) -> dict[str, Any]:
        result = performance.build_review_quality_snapshot(**request.model_dump())
        return success(
            result,
            warnings=(
                ["Review-process quality contains incomplete or limited facts"]
                if result["data_quality"] != "PASS"
                else []
            ),
            data_quality=str(result["data_quality"]),
        )

    @app.get("/v1/review-quality-snapshots")
    def review_quality_snapshot_list(
        portfolio_id: str,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": performance.list_review_quality_snapshots(
                    portfolio_id=portfolio_id,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/market-research-evidence")
    def market_research_evidence_record(
        request: MarketResearchEvidenceRequest,
    ) -> dict[str, Any]:
        return success(research.record_evidence(**request.model_dump()))

    @app.get("/v1/market-research-evidence")
    def market_research_evidence_list(
        instrument_code: str | None = None,
        evidence_type: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_evidence(
                    instrument_code=instrument_code,
                    evidence_type=evidence_type,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/research-source-contract")
    def research_source_contract_get(
        portfolio_id: str | None = None,
    ) -> dict[str, Any]:
        return success(research.source_contract(portfolio_id=portfolio_id))

    @app.post("/v1/research-source-config-drafts")
    def research_source_config_draft_create(
        request: ResearchSourceConfigDraftRequest,
    ) -> dict[str, Any]:
        return success(research.create_source_config_draft(**request.model_dump()))

    @app.get("/v1/research-source-config-drafts/{draft_id}")
    def research_source_config_draft_get(draft_id: str) -> dict[str, Any]:
        return success(research.get_source_config_draft(draft_id=draft_id))

    @app.post("/v1/research-source-config-drafts/{draft_id}/commit")
    def research_source_config_draft_commit(
        draft_id: str,
        request: TransactionDraftCommitRequest,
    ) -> dict[str, Any]:
        return success(
            research.commit_source_config_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.get("/v1/research-source-configs")
    def research_source_config_list(
        portfolio_id: str,
        include_disabled: bool = True,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_source_configs(
                    portfolio_id=portfolio_id,
                    include_disabled=include_disabled,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/research-collection-runs")
    def research_collection_run_record(
        request: ResearchCollectionRunRequest,
    ) -> dict[str, Any]:
        payload = request.model_dump(exclude={"items"})
        payload["items"] = [item.model_dump(mode="json") for item in request.items]
        result = research.record_collection_run(**payload)
        quality = {
            "SUCCESS": "PASS",
            "PARTIAL": "WARNING",
            "FAILED": "SOURCE_ERROR",
        }[str(result["execution_status"])]
        return success(
            result,
            warnings=(
                [] if quality == "PASS" else ["One or more sourced research items were rejected"]
            ),
            data_quality=quality,
        )

    @app.get("/v1/research-collection-runs")
    def research_collection_run_list(
        portfolio_id: str,
        connector_key: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_collection_runs(
                    portfolio_id=portfolio_id,
                    connector_key=connector_key,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/research-coverage-snapshots")
    def research_coverage_snapshot_build(
        request: ResearchCoverageSnapshotRequest,
    ) -> dict[str, Any]:
        result = research.build_coverage_snapshot(**request.model_dump())
        return success(
            result,
            warnings=(
                []
                if result["data_quality"] == "PASS"
                else ["Research evidence coverage contains missing or stale facts"]
            ),
            data_quality=str(result["data_quality"]),
        )

    @app.get("/v1/research-coverage-snapshots")
    def research_coverage_snapshot_list(
        portfolio_id: str,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_coverage_snapshots(
                    portfolio_id=portfolio_id,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/research-collection-task-claims")
    def research_collection_task_claim(
        request: ResearchCollectionTaskClaimRequest,
    ) -> dict[str, Any]:
        return success(research.claim_collection_tasks(**request.model_dump()))

    @app.post("/v1/research-collection-task-claims/{claim_id}/complete")
    def research_collection_task_complete(
        claim_id: str,
        request: ResearchCollectionTaskCompleteRequest,
    ) -> dict[str, Any]:
        return success(
            research.complete_collection_claim(
                claim_id=claim_id,
                **request.model_dump(),
            )
        )

    @app.get("/v1/research-collection-tasks")
    def research_collection_task_list(
        portfolio_id: str,
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_collection_tasks(
                    portfolio_id=portfolio_id,
                    status=status,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/research-collection-task-claims")
    def research_collection_task_claim_list(
        portfolio_id: str,
        connector_key: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_collection_claims(
                    portfolio_id=portfolio_id,
                    connector_key=connector_key,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/research-connector-health-receipts")
    def research_connector_health_record(
        request: ResearchConnectorHealthRequest,
    ) -> dict[str, Any]:
        result = research.record_connector_health(**request.model_dump())
        return success(
            result,
            warnings=(
                []
                if result["state"] == "HEALTHY"
                else ["Research connector reported a non-healthy runtime state"]
            ),
            data_quality=("PASS" if result["state"] == "HEALTHY" else "WARNING"),
        )

    @app.get("/v1/research-connector-health")
    def research_connector_health_list(
        portfolio_id: str,
        stale_after_seconds: int = Query(default=900, ge=60, le=86_400),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_connector_health(
                    portfolio_id=portfolio_id,
                    stale_after_seconds=stale_after_seconds,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/research-coverage-changes")
    def research_coverage_change_list(
        portfolio_id: str,
        instrument_code: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_coverage_changes(
                    portfolio_id=portfolio_id,
                    instrument_code=instrument_code,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/market-research-evidence-changes")
    def market_research_evidence_change_list(
        instrument_code: str | None = None,
        change_type: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_evidence_changes(
                    instrument_code=instrument_code,
                    change_type=change_type,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/market-discovery-runs")
    def market_discovery_run(request: MarketDiscoveryScanRequest) -> dict[str, Any]:
        result = research.scan(**request.model_dump())
        return success(
            result,
            warnings=(
                ["Market discovery contains incomplete or limited source facts"]
                if result["data_quality"] != "PASS"
                else []
            ),
            data_quality=str(result["data_quality"]),
        )

    @app.get("/v1/market-discovery-runs")
    def market_discovery_run_list(
        portfolio_id: str,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success({"items": research.list_runs(portfolio_id=portfolio_id, limit=limit)})

    @app.get("/v1/market-discovery-changes")
    def market_discovery_change_list(
        portfolio_id: str,
        run_id: str | None = None,
        attention_only: bool = False,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_changes(
                    portfolio_id=portfolio_id,
                    run_id=run_id,
                    attention_only=attention_only,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/review-action-items/{action_item_id}/decision-drafts")
    def review_action_decision_draft_create(
        action_item_id: str,
        request: ReviewActionDecisionDraftRequest,
    ) -> dict[str, Any]:
        return success(
            research.create_action_decision_draft(
                action_item_id=action_item_id,
                **request.model_dump(),
            )
        )

    @app.post("/v1/review-action-decision-drafts/{draft_id}/commit")
    def review_action_decision_draft_commit(
        draft_id: str,
        request: TransactionDraftCommitRequest,
    ) -> dict[str, Any]:
        return success(
            research.commit_action_decision(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.post("/v1/research-watchlist-transition-drafts")
    def research_watchlist_transition_draft_create(
        request: ResearchWatchlistTransitionDraftRequest,
    ) -> dict[str, Any]:
        return success(research.create_watchlist_transition_draft(**request.model_dump()))

    @app.post("/v1/research-watchlist-transition-drafts/{draft_id}/commit")
    def research_watchlist_transition_draft_commit(
        draft_id: str,
        request: TransactionDraftCommitRequest,
    ) -> dict[str, Any]:
        return success(
            research.commit_watchlist_transition(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.get("/v1/research-watchlist")
    def research_watchlist_list(
        portfolio_id: str,
        state: str | None = None,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_watchlist(
                    portfolio_id=portfolio_id,
                    state=state,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/research-watchlist-review-snapshots")
    def research_watchlist_review_snapshot_build(
        request: ResearchWatchlistReviewSnapshotRequest,
    ) -> dict[str, Any]:
        return success(research.build_watchlist_review_snapshot(**request.model_dump()))

    @app.get("/v1/research-watchlist-review-snapshots")
    def research_watchlist_review_snapshot_list(
        portfolio_id: str,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_watchlist_review_snapshots(
                    portfolio_id=portfolio_id,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/review-action-items/{action_item_id}/outcome-drafts")
    def review_action_outcome_draft_create(
        action_item_id: str,
        request: ReviewActionOutcomeDraftRequest,
    ) -> dict[str, Any]:
        return success(
            research.create_action_outcome_draft(
                action_item_id=action_item_id,
                **request.model_dump(),
            )
        )

    @app.post("/v1/review-action-outcome-drafts/{draft_id}/commit")
    def review_action_outcome_draft_commit(
        draft_id: str,
        request: TransactionDraftCommitRequest,
    ) -> dict[str, Any]:
        return success(
            research.commit_action_outcome(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.get("/v1/review-action-outcomes")
    def review_action_outcome_list(
        portfolio_id: str,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        return success(
            {
                "items": research.list_action_outcomes(
                    portfolio_id=portfolio_id,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/cash-event-drafts")
    def cash_event_draft_create(
        request: CashEventDraftCreateRequest,
    ) -> dict[str, Any]:
        payload = request.model_dump()
        payload["amount"] = str(payload["amount"])
        return success(capital.create_cash_event_draft(**payload))

    @app.post("/v1/cash-event-drafts/{draft_id}/commit")
    def cash_event_draft_commit(
        draft_id: str,
        request: TransactionDraftCommitRequest,
    ) -> dict[str, Any]:
        return success(
            capital.commit_cash_event_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.get("/v1/cash-ledger-events")
    def cash_ledger_event_list(
        portfolio_id: str,
        account_id: str | None = None,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        return success(
            capital.list_cash_events(
                portfolio_id=portfolio_id,
                account_id=account_id,
                limit=limit,
            )
        )

    @app.post("/v1/official-nav-backfills")
    def official_nav_backfill_create(
        request: OfficialNavBackfillRequest,
    ) -> dict[str, Any]:
        payload = request.model_dump(mode="json")
        result = capital.record_official_nav_backfill(**payload)
        quality = "SOURCE_ERROR" if result["status"] == "CONFLICT" else "PASS"
        warnings = (
            ["Conflicting official NAV observations require manual review"]
            if quality == "SOURCE_ERROR"
            else []
        )
        return success(result, warnings=warnings, data_quality=quality)

    @app.get("/v1/official-nav-backfills")
    def official_nav_backfill_list(
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success({"items": capital.list_official_nav_backfills(limit=limit)})

    @app.get("/v1/runtime-mode")
    def runtime_mode_get(
        as_of_date: date,
        portfolio_id: str | None = None,
    ) -> dict[str, Any]:
        result = capital.runtime_mode(
            portfolio_id=portfolio_id,
            as_of_date=as_of_date,
        )
        quality = {
            "L0": "PASS",
            "L1": "WARNING",
            "L2": "SOURCE_ERROR",
            "L3": "SOURCE_ERROR",
        }[str(result["level"])]
        return success(
            result,
            warnings=[] if quality == "PASS" else [str(result["reason_code"])],
            data_quality=quality,
        )

    @app.post("/v1/portfolios")
    def portfolio_create(request: PortfolioCreateRequest) -> dict[str, Any]:
        return success(
            ledger.create_portfolio(
                name=request.name,
                base_currency=request.base_currency,
                actor_ref=request.actor_ref,
            )
        )

    @app.get("/v1/portfolios")
    def portfolio_list() -> dict[str, Any]:
        return success({"items": ledger.list_portfolios()})

    @app.post("/v1/accounts")
    def account_create(request: AccountCreateRequest) -> dict[str, Any]:
        return success(
            ledger.create_account(
                portfolio_id=request.portfolio_id,
                name=request.name,
                platform=request.platform,
                currency=request.currency,
                actor_ref=request.actor_ref,
            )
        )

    @app.get("/v1/accounts")
    def account_list(portfolio_id: str | None = None) -> dict[str, Any]:
        return success({"items": ledger.list_accounts(portfolio_id)})

    @app.get("/v1/investment-context")
    def investment_context_get() -> dict[str, Any]:
        return success(ledger.get_investment_context())

    @app.get("/v1/investment-context/resolve")
    def investment_context_resolve() -> dict[str, Any]:
        return success(ledger.get_investment_context(persist_if_missing=False))

    @app.post("/v1/investment-context")
    def investment_context_set(request: InvestmentContextSetRequest) -> dict[str, Any]:
        return success(
            ledger.set_investment_context(
                portfolio_id=request.portfolio_id,
                account_id=request.account_id,
                actor_ref=request.actor_ref,
            )
        )

    @app.get("/v1/allocation-policy")
    def allocation_policy_get(portfolio_id: str) -> dict[str, Any]:
        return success(ledger.get_allocation_policy(portfolio_id=portfolio_id))

    @app.get("/v1/strategies")
    def strategy_definition_list() -> dict[str, Any]:
        return success({"items": strategies.list_definitions()})

    @app.get("/v1/strategy-assignment")
    def strategy_assignment_get(portfolio_id: str) -> dict[str, Any]:
        return success(strategies.get_assignment(portfolio_id=portfolio_id))

    @app.post("/v1/instruments")
    def instrument_create(request: InstrumentCreateRequest) -> dict[str, Any]:
        return success(
            ledger.create_instrument(
                code=request.code,
                name=request.name,
                asset_type=request.asset_type,
                currency=request.currency,
                actor_ref=request.actor_ref,
            )
        )

    @app.get("/v1/instruments")
    def instrument_list(portfolio_id: str | None = None) -> dict[str, Any]:
        return success(
            {
                "items": ledger.list_instruments(portfolio_id=portfolio_id),
                "role_contract": {
                    "registration_role": "classification saved when the instrument is registered",
                    "strategy_role": "authoritative role in the active portfolio strategy",
                    "role": "deprecated alias of registration_role",
                },
            }
        )

    @app.post("/v1/strategy-instruments/{instrument_code}/role-drafts")
    def strategy_instrument_role_draft_create(
        instrument_code: str,
        request: StrategyInstrumentRoleDraftRequest,
    ) -> dict[str, Any]:
        return success(
            strategies.create_instrument_role_draft(
                portfolio_id=request.portfolio_id,
                instrument_code=instrument_code,
                strategy_role=request.strategy_role,
                expected_current_strategy_role=request.expected_current_strategy_role,
                reason=request.reason,
                actor_ref=request.actor_ref,
            )
        )

    @app.patch(
        "/v1/strategy-instruments/{instrument_code}/role",
        deprecated=True,
        summary="Deprecated: create a governed strategy-role draft",
    )
    def instrument_role_update(
        instrument_code: str, request: InstrumentRoleUpdateRequest
    ) -> dict[str, Any]:
        """Deprecated compatibility route; creates a draft and applies nothing."""
        return success(
            strategies.update_instrument_role(
                portfolio_id=request.portfolio_id,
                instrument_code=instrument_code,
                role=request.role,
                expected_current_role=request.expected_current_role,
                reason=request.reason,
                actor_ref=request.actor_ref,
            )
        )

    @app.post("/v1/strategy-instrument-config-drafts")
    def strategy_instrument_config_draft_create(
        request: StrategyInstrumentConfigDraftRequest,
    ) -> dict[str, Any]:
        result = strategies.create_config_draft(**request.model_dump(exclude_unset=True))
        return success(result, warnings=result["warnings"])

    @app.get("/v1/strategy-instrument-config-drafts/{draft_id}")
    def strategy_instrument_config_draft_get(draft_id: str) -> dict[str, Any]:
        return success(strategies.get_config_draft(draft_id=draft_id))

    @app.post("/v1/strategy-instrument-config-drafts/{draft_id}/commit")
    def strategy_instrument_config_draft_commit(
        draft_id: str,
        request: TransactionDraftCommitRequest,
    ) -> dict[str, Any]:
        return success(
            strategies.commit_config_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.post("/v1/transaction-drafts")
    def transaction_draft_create(request: TransactionDraftCreateRequest) -> dict[str, Any]:
        result = ledger.create_transaction_draft(
            portfolio_id=request.portfolio_id,
            account_id=request.account_id,
            instrument_code=request.instrument_code,
            side=request.side,
            trade_date_value=request.trade_date.isoformat(),
            amount=str(request.amount),
            nav=str(request.nav),
            shares=str(request.shares),
            platform=request.platform,
            idempotency_key=request.idempotency_key,
            note=request.note,
            sell_proposal_id=request.sell_proposal_id,
            actor_ref=request.actor_ref,
        )
        return success(result, warnings=result.pop("warnings"))

    @app.post("/v1/opening-position-drafts")
    def opening_position_draft_create(
        request: OpeningPositionDraftCreateRequest,
    ) -> dict[str, Any]:
        result = ledger.create_opening_position_draft(
            portfolio_id=request.portfolio_id,
            account_id=request.account_id,
            instrument_code=request.instrument_code,
            as_of_date_value=request.as_of_date.isoformat(),
            total_shares=str(request.total_shares),
            platform=request.platform,
            idempotency_key=request.idempotency_key,
            cost_amount=(str(request.cost_amount) if request.cost_amount is not None else None),
            average_cost_nav=(
                str(request.average_cost_nav) if request.average_cost_nav is not None else None
            ),
            note=request.note,
            actor_ref=request.actor_ref,
        )
        return success(result, warnings=result.pop("warnings"))

    @app.post("/v1/transaction-reversal-drafts")
    def transaction_reversal_draft_create(
        request: TransactionReversalDraftCreateRequest,
    ) -> dict[str, Any]:
        result = ledger.create_reversal_draft(
            transaction_id=request.transaction_id,
            idempotency_key=request.idempotency_key,
            actor_ref=request.actor_ref,
        )
        return success(result, warnings=result.pop("warnings"))

    @app.get("/v1/transaction-drafts/{draft_id}")
    def transaction_draft_get(draft_id: str) -> dict[str, Any]:
        return success(ledger.get_transaction_draft(draft_id))

    @app.post("/v1/transaction-drafts/{draft_id}/commit")
    def transaction_draft_commit(
        draft_id: str, request: TransactionDraftCommitRequest
    ) -> dict[str, Any]:
        return success(
            ledger.commit_transaction_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.post("/v1/opening-position-drafts/{draft_id}/commit")
    def opening_position_draft_commit(
        draft_id: str, request: TransactionDraftCommitRequest
    ) -> dict[str, Any]:
        return success(
            ledger.commit_opening_position_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.get("/v1/holdings")
    def holding_list(
        portfolio_id: str | None = None,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        return success(
            {"items": ledger.list_holdings(portfolio_id=portfolio_id, account_id=account_id)}
        )

    @app.get("/v1/transactions")
    def transaction_list(
        portfolio_id: str | None = None,
        account_id: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": ledger.list_transactions(
                    portfolio_id=portfolio_id,
                    account_id=account_id,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/market-nav-snapshots")
    def market_nav_snapshot_create(
        request: MarketNavSnapshotCreateRequest,
    ) -> dict[str, Any]:
        result = market_data.record_nav_snapshot(
            instrument_code=request.instrument_code,
            nav_date_value=request.nav_date.isoformat(),
            nav=str(request.nav),
            currency=request.currency,
            source_type=request.source_type,
            source_name=request.source_name,
            source_ref=request.source_ref,
            source_lineage=request.source_lineage,
            verification_status=request.verification_status,
            observed_at_value=request.observed_at.isoformat(),
            actor_ref=request.actor_ref,
        )
        warnings = result.pop("warnings")
        quality = result["snapshot"]["data_quality"]
        return success(result, warnings=warnings, data_quality=quality)

    @app.get("/v1/market-nav-snapshots")
    def market_nav_snapshot_list(
        instrument_code: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        items = market_data.list_nav_snapshots(instrument_code=instrument_code, limit=limit)
        quality = "WARNING" if any(i["data_quality"] == "WARNING" for i in items) else "PASS"
        warnings = list(dict.fromkeys(warning for item in items for warning in item["warnings"]))
        return success({"items": items}, warnings=warnings, data_quality=quality)

    @app.get("/v1/portfolio-valuation")
    def portfolio_valuation_get(
        portfolio_id: str,
        account_id: str,
        as_of_date: str | None = None,
    ) -> dict[str, Any]:
        result = market_data.portfolio_valuation(
            portfolio_id=portfolio_id,
            account_id=account_id,
            as_of_date_value=as_of_date,
        )
        return success(
            result,
            warnings=result["warnings"],
            data_quality=result["data_quality"],
        )

    @app.get("/v1/portfolio-brief")
    def portfolio_brief_get(
        portfolio_id: str,
        account_id: str,
        as_of_date: str | None = None,
    ) -> dict[str, Any]:
        result = market_data.portfolio_brief(
            portfolio_id=portfolio_id,
            account_id=account_id,
            as_of_date_value=as_of_date,
        )
        return success(
            result,
            warnings=result["valuation"]["warnings"],
            data_quality=result["valuation"]["data_quality"],
        )

    @app.get("/v1/investment-workspace")
    def investment_workspace_get(
        portfolio_id: str,
        account_id: str,
        view: str = "DAILY",
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        business_date = as_of_date or datetime.now(ZoneInfo(runtime_settings.timezone)).date()
        result = workspace.get(
            portfolio_id=portfolio_id,
            account_id=account_id,
            as_of_date=business_date,
            view=view,
        )
        quality = str(result["valuation_summary"]["data_quality"])
        return success(
            result,
            warnings=list(result["valuation_summary"]["warnings"]),
            data_quality=quality,
        )

    @app.post("/v1/execution-evidence")
    def execution_archive(request: SourceArchive) -> dict[str, Any]:
        return success(execution.archive(request))

    @app.get("/v1/execution-evidence")
    def execution_evidence_list(
        instrument_code: str, limit: int = Query(100, ge=1, le=500)
    ) -> dict[str, Any]:
        records = research.list_evidence(instrument_code=instrument_code, limit=limit)
        return success(
            {"items": [r for r in records if r["facts"].get("kind") == "EXECUTION_SOURCE_V1"]}
        )

    @app.post("/v1/execution-quota-observations")
    def execution_quota_record(request: QuotaCapture) -> dict[str, Any]:
        return success(execution.record_quota(request))

    @app.get("/v1/execution-quota-observations")
    def execution_quotas_get(account_id: str) -> dict[str, Any]:
        return success({"items": execution.list_quotas(account_id)})

    @app.get("/v1/execution-constraints")
    def execution_list(account_id: str) -> dict[str, Any]:
        return success({"items": execution.list_constraints(account_id)})

    @app.get("/v1/execution-constraint-drafts")
    def execution_drafts_list(account_id: str) -> dict[str, Any]:
        return success({"items": execution.list_drafts(account_id)})

    @app.post("/v1/execution-constraint-drafts")
    def execution_draft(request: ConstraintDraft) -> dict[str, Any]:
        return success(execution.create_draft(request))

    @app.post("/v1/execution-constraint-drafts/{draft_id}/commit")
    def execution_commit(draft_id: str, request: TransactionDraftCommitRequest) -> dict[str, Any]:
        return success(execution.commit(draft_id=draft_id, **request.model_dump()))

    @app.get("/v1/weekly-plan-preview")
    def weekly_plan_preview_get(
        portfolio_id: str,
        account_id: str,
        contribution_amount: str,
        as_of_date: str | None = None,
        period_start: datetime | None = None,
        period_end: datetime | None = None,
        channel: str | None = None,
    ) -> dict[str, Any]:
        result = market_data.weekly_plan_preview(
            portfolio_id=portfolio_id,
            account_id=account_id,
            contribution_amount=contribution_amount,
            as_of_date_value=as_of_date,
        )
        result = execution_context(result, strategies.get_assignment(portfolio_id=portfolio_id))
        if (period_start is None) != (period_end is None):
            raise LedgerError("EXECUTION_PERIOD_INVALID", "Provide both exact period boundaries")
        if period_start is None:
            plan_day = date.fromisoformat(result["as_of_date"])
            period_start = datetime.combine(
                plan_day, datetime.min.time(), ZoneInfo("Asia/Shanghai")
            )
            period_end = period_start + timedelta(days=7)
        assert period_end is not None
        result = execution.assess(
            result, account_id=account_id, start=period_start, end=period_end, channel=channel
        )
        return success(result, warnings=result["warnings"], data_quality=result["data_quality"])

    @app.post("/v1/benchmark-mapping-drafts")
    def benchmark_draft(request: MappingDraft) -> dict[str, Any]:
        return success(benchmarks.create(request), data_quality="WARNING")

    @app.post("/v1/benchmark-mapping-drafts/{mapping_id}/confirm")
    def benchmark_confirm(mapping_id: str, request: MappingApproval) -> dict[str, Any]:
        return success(benchmarks.approve(mapping_id, request), data_quality="WARNING")

    def current_research_notices(
        data: dict[str, Any], portfolio_id: str, account_id: str, code: str | None = None
    ) -> dict[str, Any]:
        from investor_core.research_read_notices import attach_peer_limitations

        brief = market_data.portfolio_brief(portfolio_id=portfolio_id, account_id=account_id)
        codes = {p["holding"]["instrument_code"] for p in brief["valuation"]["positions"]}
        return attach_peer_limitations(research, data, codes & {code} if code else codes)

    @app.get("/v1/holding-review")
    def holding_review_get(
        portfolio_id: str, account_id: str, view: Literal["SUMMARY", "DETAIL"] = "SUMMARY"
    ) -> dict[str, Any]:
        data = holding_reviews.preview(portfolio_id, account_id)
        if view == "DETAIL":
            data["display_text"] = data["detail_text"]
        return success(
            current_research_notices(data, portfolio_id, account_id), data_quality="WARNING"
        )

    @app.get("/v1/holding-review-delta")
    def holding_review_delta(
        portfolio_id: str,
        account_id: str,
        status: Literal["UNCHANGED", "NEW", "RESOLVED", "CHANGED", "REGRESSED", "STALE"]
        | None = None,
        instrument_code: str | None = None,
        view: Literal["SUMMARY", "DETAIL"] = "SUMMARY",
    ) -> dict[str, Any]:
        return success(
            current_research_notices(
                ReviewService(holding_reviews).read(
                    portfolio_id,
                    account_id,
                    status=status,
                    code=instrument_code,
                    details=view == "DETAIL",
                ),
                portfolio_id,
                account_id,
                instrument_code,
            ),
            data_quality="WARNING",
        )

    @app.post("/v1/holding-review-observations")
    def holding_review_observation(request: ObservationSave) -> dict[str, Any]:
        return success(SnapshotService(holding_reviews).save(request), data_quality="WARNING")

    @app.get("/v1/holding-review-observations/{snapshot_id}/delta")
    def holding_review_saved_delta(
        snapshot_id: str, portfolio_id: str, account_id: str
    ) -> dict[str, Any]:
        return success(
            SnapshotService(holding_reviews).recompute(portfolio_id, account_id, snapshot_id),
            data_quality="WARNING",
        )

    @app.get("/v1/holding-review-baseline-preview")
    def holding_review_baseline_preview(portfolio_id: str, account_id: str) -> dict[str, Any]:
        return success(
            holding_reviews.baseline_preview(portfolio_id, account_id), data_quality="WARNING"
        )

    @app.get("/v1/holding-review-history")
    def holding_review_history(portfolio_id: str, account_id: str) -> dict[str, Any]:
        return success(holding_reviews.history(portfolio_id, account_id), data_quality="WARNING")

    @app.post("/v1/holding-review-captures")
    def holding_review_capture(request: ReviewCapture) -> dict[str, Any]:
        return success(holding_reviews.capture(request), data_quality="WARNING")

    @app.post("/v1/holding-review-tasks/{task_id}/handling")
    def holding_review_handle(task_id: str, request: ReviewHandling) -> dict[str, Any]:
        return success(holding_reviews.handle(task_id, request), data_quality="WARNING")

    @app.get("/v1/portfolio-research-coverage")
    def research_coverage_get(
        portfolio_id: str,
        account_id: str,
        instrument_code: str | None = None,
        view: Literal["SUMMARY", "DETAIL"] = "SUMMARY",
    ) -> dict[str, Any]:
        from investor_core.research_coverage import CoverageService

        return success(
            current_research_notices(
                CoverageService(holding_reviews).read(
                    portfolio_id, account_id, code=instrument_code, details=view == "DETAIL"
                ),
                portfolio_id,
                account_id,
                instrument_code,
            ),
            data_quality="WARNING",
        )

    @app.get("/v1/portfolio-research-summary")
    def portfolio_research_get(portfolio_id: str, account_id: str) -> dict[str, Any]:
        brief = market_data.portfolio_brief(portfolio_id=portfolio_id, account_id=account_id)
        positions = brief["valuation"]["positions"]
        records = {
            p["holding"]["instrument_code"]: benchmarks.read(
                portfolio_id, p["holding"]["instrument_code"]
            )
            for p in positions
        }
        for code, record in records.items():
            record["evidence"] = research.list_evidence(instrument_code=code, limit=1000)
            record["thesis"] = theses.read(portfolio_id, code)
        result = portfolio_summary(
            positions,
            records,
            today=research._now().astimezone(ZoneInfo(runtime_settings.timezone)).date(),
        )
        return success(
            current_research_notices(result, portfolio_id, account_id), data_quality="WARNING"
        )

    @app.get("/v1/notification-status")
    def notification_status_get() -> dict[str, Any]:
        return success(
            notification_status(
                operations.list_outbox(status=None, limit=500),
                operations.list_delivery_attempts(limit=500),
            ),
            data_quality="WARNING",
        )

    @app.get("/v1/research-update-check")
    def research_update_check() -> dict[str, Any]:
        return success(ResearchUpdates(research).check(), data_quality="WARNING")

    @app.get("/v1/research-updates/latest")
    def research_update_latest() -> dict[str, Any]:
        return success(
            ResearchUpdates(research).latest() or {"display_text": "尚无研究更新记录"},
            data_quality="WARNING",
        )

    @app.get("/v1/research-updates/{key}")
    def research_update_read(key: str) -> dict[str, Any]:
        return success(ResearchUpdates(research).read(key), data_quality="WARNING")

    @app.get("/v1/research-update-evidence/{key}")
    def research_update_evidence(key: str) -> dict[str, Any]:
        return success(ResearchUpdates(research).evidence(key), data_quality="WARNING")

    @app.post("/v1/research-updates")
    def research_update_run(request: UpdateRequest) -> dict[str, Any]:
        return success(ResearchUpdates(research).run(request), data_quality="WARNING")

    @app.post("/v1/peer-research-runs")
    def peer_archive(request: PeerStudy) -> dict[str, Any]:
        return success(PeerResearchService(research).archive(request), data_quality="WARNING")

    @app.get("/v1/peer-comparison-validation")
    def peer_validate_read(
        anchor_code: str,
        cohort_key: str | None = None,
        run_id: str | None = None,
        as_of: date | None = None,
        view: Literal["SUMMARY", "DETAIL"] = "SUMMARY",
    ) -> dict[str, Any]:
        from investor_core.research_read_notices import attach_peer_limitations

        return success(
            attach_peer_limitations(
                research,
                PeerResearchService(research).read(
                    anchor_code,
                    cohort_key=cohort_key,
                    run_id=run_id,
                    as_of=as_of,
                    details=view == "DETAIL",
                    validation_only=True,
                ),
                {anchor_code},
                historical=run_id is not None or as_of is not None,
            ),
            data_quality="WARNING",
        )

    @app.get("/v1/peer-research")
    def peer_read(
        anchor_code: str,
        cohort_key: str | None = None,
        run_id: str | None = None,
        as_of: date | None = None,
        instrument_code: str | None = None,
        view: Literal["SUMMARY", "DETAIL"] = "SUMMARY",
    ) -> dict[str, Any]:
        from investor_core.research_read_notices import attach_peer_limitations

        return success(
            attach_peer_limitations(
                research,
                PeerResearchService(research).read(
                    anchor_code,
                    cohort_key=cohort_key,
                    run_id=run_id,
                    as_of=as_of,
                    code=instrument_code,
                    details=view == "DETAIL",
                ),
                {anchor_code},
                historical=run_id is not None or as_of is not None,
            ),
            data_quality="WARNING",
        )

    @app.get("/v1/benchmark-research")
    def benchmark_read(portfolio_id: str, instrument_code: str) -> dict[str, Any]:
        from investor_core.research_read_notices import attach_peer_limitations

        return success(
            attach_peer_limitations(
                research, benchmarks.read(portfolio_id, instrument_code), {instrument_code}
            ),
            data_quality="WARNING",
        )

    @app.post("/v1/benchmark-research-preview")
    def benchmark_preview(request: DiagnosticInput) -> dict[str, Any]:
        return success(benchmarks.run(request, persist=False), data_quality="WARNING")

    @app.post("/v1/benchmark-research-runs")
    def benchmark_run(request: DiagnosticInput) -> dict[str, Any]:
        return success(benchmarks.run(request), data_quality="WARNING")

    @app.post("/v1/research-case-drafts")
    def research_case_create(request: CaseDraft) -> dict[str, Any]:
        return success(notebook.create(request), data_quality="WARNING")

    @app.post("/v1/manual-decision-drafts")
    def manual_decision_create(request: ManualDecisionDraft) -> dict[str, Any]:
        return success(manual_decisions.create(request), data_quality="WARNING")

    @app.post("/v1/manual-decisions/{decision_id}/confirm")
    def manual_decision_confirm(decision_id: str, request: ThesisConfirmation) -> dict[str, Any]:
        return success(manual_decisions.confirm(decision_id, request), data_quality="WARNING")

    @app.get("/v1/manual-decisions")
    def manual_decision_list(
        portfolio_id: str, account_id: str, plan_id: str | None = None
    ) -> dict[str, Any]:
        return success(
            manual_decisions.list(portfolio_id, account_id, plan_id), data_quality="WARNING"
        )

    @app.get("/v1/manual-decisions/{decision_id}")
    def manual_decision_get(decision_id: str) -> dict[str, Any]:
        return success(manual_decisions.read(decision_id), data_quality="WARNING")

    @app.post("/v1/decision-journal")
    def decision_journal_create(request: JournalEntry) -> dict[str, Any]:
        return success(notebook.journal(request), data_quality="WARNING")

    @app.get("/v1/research-case")
    def research_case_get(portfolio_id: str, instrument_code: str) -> dict[str, Any]:
        result = notebook.read(portfolio_id, instrument_code)
        result["governance"] = theses.read(portfolio_id, instrument_code)
        result["display_text"] += "\n" + result["governance"]["display_text"]
        from investor_core.research_read_notices import attach_peer_limitations

        return success(
            attach_peer_limitations(research, result, {instrument_code}), data_quality="WARNING"
        )

    @app.get("/v1/research-thesis")
    def thesis_get(portfolio_id: str, instrument_code: str) -> dict[str, Any]:
        from investor_core.research_read_notices import attach_peer_limitations

        return success(
            attach_peer_limitations(
                research, theses.read(portfolio_id, instrument_code), {instrument_code}
            ),
            data_quality="WARNING",
        )

    @app.post("/v1/research-thesis-drafts")
    def thesis_draft(request: ThesisDraft) -> dict[str, Any]:
        return success(theses.create(request), data_quality="WARNING")

    @app.post("/v1/research-thesis-drafts/{action_id}/confirm")
    def thesis_confirm(action_id: str, request: ThesisConfirmation) -> dict[str, Any]:
        return success(theses.confirm(action_id, request), data_quality="WARNING")

    @app.post("/v1/research-thesis-observations")
    def thesis_observe(request: ThesisObservation) -> dict[str, Any]:
        return success(theses.observe(request), data_quality="WARNING")

    @app.get("/v1/risk-coverage")
    def risk_coverage_get(portfolio_id: str, account_id: str) -> dict[str, Any]:
        assignment = strategies.get_assignment(portfolio_id=portfolio_id)
        brief = market_data.portfolio_brief(portfolio_id=portfolio_id, account_id=account_id)
        observations = {
            i["instrument_code"]: risk.list_lifecycle_observations(
                instrument_code=i["instrument_code"], limit=500
            )
            for i in assignment["instruments"]
        }
        return success(risk_coverage(assignment, brief, observations), data_quality="WARNING")

    @app.get("/v1/research-diagnosis")
    def research_diagnosis_get(
        portfolio_id: str,
        account_id: str,
        topic: str = Query(default="医疗", min_length=1, max_length=80),
    ) -> dict[str, Any]:
        brief = market_data.portfolio_brief(portfolio_id=portfolio_id, account_id=account_id)
        assignment = strategies.get_assignment(portfolio_id=portfolio_id)
        keys = ("医疗", "医药", "健康") if topic == "医疗" else (topic,)
        evidence = {
            i["instrument_code"]: research.list_evidence(
                instrument_code=i["instrument_code"], limit=100
            )
            for i in assignment["instruments"]
            if any(k in i["instrument_name"] for k in keys)
        }
        notebooks = {code: notebook.read(portfolio_id, code) for code in evidence}
        for code, saved in notebooks.items():
            saved["governance"] = theses.read(portfolio_id, code)
        result = research_context(topic, brief, assignment, evidence, notebooks)
        for dossier in result["evidence"]:
            saved = notebooks[dossier["instrument"]["instrument_code"]]
            dossier["research_notebook"] = saved
            if saved["latest"]:
                result["display_text"] += "\n\n" + saved["display_text"]
                result["display_text"] += "\n" + saved["governance"]["display_text"]
        return success(result, data_quality="WARNING")

    @app.post("/v1/weekly-plans")
    def weekly_plan_draft_create(
        request: WeeklyPlanDraftCreateRequest,
    ) -> dict[str, Any]:
        result = planning.create_draft(
            portfolio_id=request.portfolio_id,
            account_id=request.account_id,
            contribution_amount=str(request.contribution_amount),
            plan_date_value=request.plan_date.isoformat(),
            as_of_date_value=(request.as_of_date.isoformat() if request.as_of_date else None),
            idempotency_key=request.idempotency_key,
            actor_ref=request.actor_ref,
        )
        return success(
            result,
            warnings=result["warnings"],
            data_quality=result["plan"]["revision"]["data_quality"],
        )

    @app.get("/v1/weekly-plans")
    def weekly_plan_list(
        portfolio_id: str | None = None,
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": planning.list(
                    portfolio_id=portfolio_id,
                    status=status,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/weekly-no-investment-preview")
    def weekly_no_investment_preview(
        portfolio_id: str,
        account_id: str,
        period_start: date,
        weekly_budget: str,
        reason_code: str,
        note: str,
    ) -> dict[str, Any]:
        return success(
            planning.preview_no_investment_week(
                portfolio_id=portfolio_id,
                account_id=account_id,
                period_start_value=period_start.isoformat(),
                weekly_budget=weekly_budget,
                reason_code=reason_code,
                note=note,
            )
        )

    @app.post("/v1/weekly-no-investment-drafts")
    def weekly_no_investment_draft_create(
        request: WeeklyNoInvestmentDraftCreateRequest,
    ) -> dict[str, Any]:
        return success(
            planning.create_no_investment_draft(
                portfolio_id=request.portfolio_id,
                account_id=request.account_id,
                period_start_value=request.period_start.isoformat(),
                weekly_budget=str(request.weekly_budget),
                reason_code=request.reason_code,
                note=request.note,
                idempotency_key=request.idempotency_key,
                actor_ref=request.actor_ref,
            )
        )

    @app.get("/v1/weekly-no-investment-drafts/{draft_id}")
    def weekly_no_investment_draft_get(draft_id: str) -> dict[str, Any]:
        return success(planning.get_no_investment_draft(draft_id=draft_id))

    @app.post("/v1/weekly-no-investment-drafts/{draft_id}/renew")
    def weekly_no_investment_draft_renew(
        draft_id: str,
        request: WeeklyNoInvestmentDraftRenewRequest,
    ) -> dict[str, Any]:
        return success(
            planning.renew_no_investment_draft(
                draft_id=draft_id,
                actor_ref=request.actor_ref,
            )
        )

    @app.post("/v1/weekly-no-investment-drafts/{draft_id}/commit")
    def weekly_no_investment_draft_commit(
        draft_id: str,
        request: WeeklyPlanConfirmRequest,
    ) -> dict[str, Any]:
        return success(
            planning.commit_no_investment_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.get("/v1/weekly-plans/{plan_id}")
    def weekly_plan_get(plan_id: str) -> dict[str, Any]:
        return success(planning.get(plan_id=plan_id))

    @app.post("/v1/weekly-plans/{plan_id}/freeze")
    def weekly_plan_freeze(
        plan_id: str,
        request: WeeklyPlanConfirmRequest,
    ) -> dict[str, Any]:
        return success(
            planning.freeze(
                plan_id=plan_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.post("/v1/weekly-plans/{plan_id}/skip")
    def weekly_plan_skip(
        plan_id: str,
        request: WeeklyPlanSkipRequest,
    ) -> dict[str, Any]:
        return success(
            planning.skip(
                plan_id=plan_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
                reason=request.reason,
            )
        )

    @app.post("/v1/weekly-plans/{plan_id}/executed")
    def weekly_plan_executed(
        plan_id: str,
        request: WeeklyPlanExecutedRequest,
    ) -> dict[str, Any]:
        return success(
            planning.mark_executed(
                plan_id=plan_id,
                transaction_ids=request.transaction_ids,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.post("/v1/weekly-plans/{plan_id}/skip-drafts")
    def weekly_plan_skip_draft_create(
        plan_id: str,
        request: WeeklyPlanSkipDraftCreateRequest,
    ) -> dict[str, Any]:
        return success(
            planning.create_skip_draft(
                plan_id=plan_id,
                reason=request.reason,
                actor_ref=request.actor_ref,
            )
        )

    @app.get("/v1/weekly-plan-skip-drafts/{draft_id}")
    def weekly_plan_skip_draft_get(draft_id: str) -> dict[str, Any]:
        return success(planning.get_skip_draft(draft_id=draft_id))

    @app.post("/v1/weekly-plan-skip-drafts/{draft_id}/commit")
    def weekly_plan_skip_draft_commit(
        draft_id: str,
        request: WeeklyPlanConfirmRequest,
    ) -> dict[str, Any]:
        return success(
            planning.commit_skip_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.post("/v1/weekly-plans/{plan_id}/transactions")
    def weekly_plan_transaction_link(
        plan_id: str,
        request: WeeklyPlanTransactionLinkRequest,
    ) -> dict[str, Any]:
        return success(
            planning.link_transaction(
                plan_id=plan_id,
                transaction_id=request.transaction_id,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.post("/v1/weekly-plans/{plan_id}/partial-close-drafts")
    def weekly_plan_partial_close_draft_create(
        plan_id: str,
        request: WeeklyPlanPartialCloseDraftCreateRequest,
    ) -> dict[str, Any]:
        return success(
            planning.create_partial_close_draft(
                plan_id=plan_id,
                closure_business_date=request.closure_business_date.isoformat(),
                closure_reason_code=request.closure_reason_code,
                closure_note=request.closure_note,
                carry_forward=request.carry_forward,
                idempotency_key=request.idempotency_key,
                actor_ref=request.actor_ref,
            )
        )

    @app.get("/v1/weekly-plans/{plan_id}/report-preview")
    def weekly_report_preview(plan_id: str) -> dict[str, Any]:
        result = weekly_reports.preview(plan_id=plan_id)
        return success(
            result,
            warnings=(
                ["估值数据不完整; 正式周报仍可保留完整交易事实。"]
                if result["valuation"]["status"] == "LIMITED"
                else []
            ),
            data_quality=str(result["data_quality"]),
        )

    @app.post("/v1/weekly-plans/{plan_id}/report-drafts")
    def weekly_report_draft_create(
        plan_id: str,
        request: WeeklyReportDraftCreateRequest,
    ) -> dict[str, Any]:
        return success(
            weekly_reports.create_draft(
                plan_id=plan_id,
                idempotency_key=request.idempotency_key,
                regeneration_reason=request.regeneration_reason,
                actor_ref=request.actor_ref,
            )
        )

    @app.get("/v1/weekly-report-drafts")
    def weekly_report_draft_list(
        plan_id: str, limit: int = Query(default=100, ge=1, le=500)
    ) -> dict[str, Any]:
        return success({"items": weekly_reports.list_drafts(plan_id=plan_id, limit=limit)})

    @app.get("/v1/weekly-report-drafts/{draft_id}")
    def weekly_report_draft_get(draft_id: str) -> dict[str, Any]:
        return success(weekly_reports.get_draft(draft_id=draft_id))

    @app.post("/v1/weekly-report-drafts/{draft_id}/commit")
    def weekly_report_draft_commit(
        draft_id: str,
        request: WeeklyPlanConfirmRequest,
    ) -> dict[str, Any]:
        return success(
            weekly_reports.commit_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.post("/v1/weekly-report-drafts/{draft_id}/renew")
    def weekly_report_draft_renew(
        draft_id: str,
        request: WeeklyPlanPartialCloseDraftRenewRequest,
    ) -> dict[str, Any]:
        return success(
            weekly_reports.renew_draft(
                draft_id=draft_id,
                actor_ref=request.actor_ref,
            )
        )

    @app.get("/v1/weekly-reports")
    def weekly_report_list(
        plan_id: str | None = None,
        portfolio_id: str | None = None,
        current_only: bool = False,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": weekly_reports.list_reports(
                    plan_id=plan_id,
                    portfolio_id=portfolio_id,
                    current_only=current_only,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/weekly-reports/{report_id}")
    def weekly_report_get(report_id: str) -> dict[str, Any]:
        return success(weekly_reports.get_report(report_id=report_id))

    @app.get("/v1/weekly-plan-partial-close-drafts/{draft_id}")
    def weekly_plan_partial_close_draft_get(draft_id: str) -> dict[str, Any]:
        return success(planning.get_partial_close_draft(draft_id=draft_id))

    @app.post("/v1/weekly-plan-partial-close-drafts/{draft_id}/renew")
    def weekly_plan_partial_close_draft_renew(
        draft_id: str,
        request: WeeklyPlanPartialCloseDraftRenewRequest,
    ) -> dict[str, Any]:
        return success(
            planning.renew_partial_close_draft(
                draft_id=draft_id,
                actor_ref=request.actor_ref,
            )
        )

    @app.post("/v1/weekly-plan-partial-close-drafts/{draft_id}/commit")
    def weekly_plan_partial_close_draft_commit(
        draft_id: str,
        request: WeeklyPlanConfirmRequest,
    ) -> dict[str, Any]:
        return success(
            planning.commit_partial_close_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.post("/v1/external-subscription-drafts")
    def external_subscription_submission_draft_create(
        request: ExternalSubscriptionSubmissionDraftRequest,
    ) -> dict[str, Any]:
        return success(
            subscriptions.create_submission_draft(
                portfolio_id=request.portfolio_id,
                account_id=request.account_id,
                weekly_plan_id=request.weekly_plan_id,
                instrument_code=request.instrument_code,
                requested_amount=str(request.requested_amount),
                submitted_at=request.submitted_at.isoformat(),
                submitted_business_date=request.submitted_business_date.isoformat(),
                external_platform=request.external_platform,
                idempotency_key=request.idempotency_key,
                external_reference=request.external_reference,
                reconcile_subscription_id=request.reconcile_subscription_id,
                expected_confirmation_date=(
                    request.expected_confirmation_date.isoformat()
                    if request.expected_confirmation_date
                    else None
                ),
                source=request.source,
                actor_ref=request.actor_ref,
            )
        )

    @app.post("/v1/external-subscriptions/{subscription_id}/status-drafts")
    def external_subscription_status_draft_create(
        subscription_id: str,
        request: ExternalSubscriptionStatusDraftRequest,
    ) -> dict[str, Any]:
        return success(
            subscriptions.create_status_draft(
                subscription_id=subscription_id,
                target_status=request.target_status,
                reason=request.reason,
                idempotency_key=request.idempotency_key,
                actor_ref=request.actor_ref,
            )
        )

    @app.post("/v1/external-subscriptions/{subscription_id}/confirmation-drafts")
    def external_subscription_confirmation_draft_create(
        subscription_id: str,
        request: ExternalSubscriptionConfirmationDraftRequest,
    ) -> dict[str, Any]:
        return success(
            subscriptions.create_confirmation_draft(
                subscription_id=subscription_id,
                confirmed_at=(request.confirmed_at.isoformat() if request.confirmed_at else None),
                confirmed_at_precision=request.confirmed_at_precision,
                confirmation_business_date=(request.confirmation_business_date.isoformat()),
                nav_date=request.nav_date.isoformat(),
                nav=str(request.nav),
                confirmed_shares=str(request.confirmed_shares),
                confirmed_amount=str(request.confirmed_amount),
                fee=str(request.fee),
                refunded_amount=str(request.refunded_amount),
                idempotency_key=request.idempotency_key,
                external_reference=request.external_reference,
                order_reference=request.order_reference,
                reversal_of_confirmation_id=request.reversal_of_confirmation_id,
                actor_ref=request.actor_ref,
            )
        )

    @app.get("/v1/external-subscription-drafts/{draft_id}")
    def external_subscription_draft_get(draft_id: str) -> dict[str, Any]:
        return success(subscriptions.get_draft(draft_id=draft_id))

    @app.post("/v1/external-subscription-drafts/{draft_id}/renew")
    def external_subscription_draft_renew(
        draft_id: str,
        request: ExternalSubscriptionDraftRenewRequest,
    ) -> dict[str, Any]:
        return success(
            subscriptions.renew_draft(
                draft_id=draft_id,
                actor_ref=request.actor_ref,
            )
        )

    @app.post("/v1/external-subscription-confirmation-drafts/{draft_id}/revise")
    def external_subscription_confirmation_draft_revise(
        draft_id: str,
        request: ExternalSubscriptionConfirmationDraftReviseRequest,
    ) -> dict[str, Any]:
        return success(
            subscriptions.revise_confirmation_draft(
                draft_id=draft_id,
                expected_payload_hash=request.expected_payload_hash,
                confirmed_at_precision=request.confirmed_at_precision,
                confirmed_at=(request.confirmed_at.isoformat() if request.confirmed_at else None),
                confirmation_business_date=(
                    request.confirmation_business_date.isoformat()
                    if request.confirmation_business_date
                    else None
                ),
                nav_date=request.nav_date.isoformat() if request.nav_date else None,
                nav=str(request.nav) if request.nav is not None else None,
                confirmed_shares=(
                    str(request.confirmed_shares) if request.confirmed_shares is not None else None
                ),
                confirmed_amount=(
                    str(request.confirmed_amount) if request.confirmed_amount is not None else None
                ),
                fee=str(request.fee) if request.fee is not None else None,
                refunded_amount=(
                    str(request.refunded_amount) if request.refunded_amount is not None else None
                ),
                actor_ref=request.actor_ref,
            )
        )

    @app.post("/v1/external-subscriptions/{subscription_id}/confirmation-reversal-drafts")
    def external_subscription_confirmation_reversal_draft_create(
        subscription_id: str,
        request: ExternalSubscriptionConfirmationReversalDraftRequest,
    ) -> dict[str, Any]:
        return success(
            subscriptions.create_confirmation_reversal_draft(
                subscription_id=subscription_id,
                confirmation_id=request.confirmation_id,
                reason=request.reason,
                idempotency_key=request.idempotency_key,
                actor_ref=request.actor_ref,
            )
        )

    @app.post("/v1/external-subscription-drafts/{draft_id}/commit")
    def external_subscription_draft_commit(
        draft_id: str,
        request: ExternalSubscriptionDraftCommitRequest,
    ) -> dict[str, Any]:
        return success(
            subscriptions.commit_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.get("/v1/external-subscriptions")
    def external_subscription_list(
        portfolio_id: str | None = None,
        account_id: str | None = None,
        weekly_plan_id: str | None = None,
        status: str | None = None,
        application_week: date | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        if application_week is not None:
            if not portfolio_id or not account_id or weekly_plan_id or status:
                raise LedgerError("INVALID_WEEK_SCOPE", "请指定账户及组合并包含所有状态。")
            return success(
                subscriptions.application_week(
                    portfolio_id=portfolio_id,
                    account_id=account_id,
                    week_start=application_week,
                )
            )
        return success(
            {
                "items": subscriptions.list(
                    portfolio_id=portfolio_id,
                    account_id=account_id,
                    weekly_plan_id=weekly_plan_id,
                    status=status,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/external-subscriptions/{subscription_id}")
    def external_subscription_get(subscription_id: str) -> dict[str, Any]:
        return success(subscriptions.get(subscription_id=subscription_id))

    @app.post("/v1/external-subscription-confirmations/{confirmation_id}/transaction-drafts")
    def external_subscription_transaction_draft_create(
        confirmation_id: str,
        request: ExternalSubscriptionTransactionDraftRequest,
    ) -> dict[str, Any]:
        return success(
            subscriptions.create_transaction_draft(
                confirmation_id=confirmation_id,
                idempotency_key=request.idempotency_key,
                actor_ref=request.actor_ref,
            )
        )

    @app.post(
        "/v1/external-subscription-confirmations/{confirmation_id}/"
        "transaction-drafts/{draft_id}/revise"
    )
    def external_subscription_transaction_draft_revise(
        confirmation_id: str,
        draft_id: str,
        request: ExternalSubscriptionTransactionDraftReviseRequest,
    ) -> dict[str, Any]:
        return success(
            subscriptions.revise_transaction_draft(
                confirmation_id=confirmation_id,
                draft_id=draft_id,
                expected_payload_hash=request.expected_payload_hash,
                expected_gross_amount=str(request.expected_gross_amount),
                actor_ref=request.actor_ref,
            )
        )

    @app.post(
        "/v1/external-subscription-confirmations/{confirmation_id}/"
        "transaction-drafts/{draft_id}/commit"
    )
    def external_subscription_transaction_draft_commit(
        confirmation_id: str,
        draft_id: str,
        request: ExternalSubscriptionTransactionCommitRequest,
    ) -> dict[str, Any]:
        return success(
            subscriptions.commit_transaction_draft(
                confirmation_id=confirmation_id,
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.post("/v1/market-data/canary")
    def market_data_canary_run(request: MarketDataCanaryRequest) -> dict[str, Any]:
        result = market_sync.run_canary(
            provider_id=request.provider_id,
            instrument_code=request.instrument_code,
            as_of_date_value=(request.as_of_date.isoformat() if request.as_of_date else None),
        )
        quality = "PASS" if result["status"] == "PASS" else "SOURCE_ERROR"
        warnings = [] if quality == "PASS" else ["Market data provider canary failed"]
        return success(result, warnings=warnings, data_quality=quality)

    @app.post("/v1/market-data/sync")
    def market_data_sync(request: MarketDataSyncRequest) -> dict[str, Any]:
        result = market_sync.sync_navs(
            provider_id=request.provider_id,
            instrument_codes=request.instrument_codes,
            as_of_date_value=(request.as_of_date.isoformat() if request.as_of_date else None),
            actor_ref=request.actor_ref,
        )
        return success(
            result,
            warnings=result["warnings"],
            data_quality=result["data_quality"],
        )

    @app.get("/v1/market-data/status")
    def market_data_status_get(
        limit: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        return success(market_sync.status(limit=limit))

    @app.post("/v1/market-data/verifications")
    def market_nav_verification_create(
        request: MarketNavVerificationCreateRequest,
    ) -> dict[str, Any]:
        result = market_data.record_nav_verification(
            instrument_code=request.instrument_code,
            nav_date_value=request.nav_date.isoformat(),
            nav=str(request.nav),
            currency=request.currency,
            source_type=request.source_type,
            source_name=request.source_name,
            source_ref=request.source_ref,
            source_lineage=request.source_lineage,
            observed_at_value=request.observed_at.isoformat(),
            actor_ref=request.actor_ref,
        )
        warnings = result.pop("warnings")
        quality = result.pop("data_quality")
        return success(result, warnings=warnings, data_quality=quality)

    @app.get("/v1/market-data/verifications")
    def market_nav_verification_list(
        instrument_code: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        items = market_data.list_nav_verifications(
            instrument_code=instrument_code,
            limit=limit,
        )
        quality = "SOURCE_ERROR" if any(item["status"] == "CONFLICT" for item in items) else "PASS"
        warnings = (
            ["One or more independent NAV observations conflict with the primary source"]
            if quality == "SOURCE_ERROR"
            else []
        )
        return success({"items": items}, warnings=warnings, data_quality=quality)

    @app.post("/v1/valuation-observations")
    def valuation_observation_create(
        request: ValuationObservationCreateRequest,
    ) -> dict[str, Any]:
        result = risk.record_valuation_observation(
            instrument_code=request.instrument_code,
            metric=request.metric,
            observation_date=request.observation_date.isoformat(),
            value=str(request.value),
            source_type=request.source_type,
            source_name=request.source_name,
            source_ref=request.source_ref,
            verification_status=request.verification_status,
            observed_at=request.observed_at.isoformat(),
            actor_ref=request.actor_ref,
        )
        quality = (
            "PASS"
            if request.verification_status == "VERIFIED"
            and request.source_type in {"OFFICIAL", "PROFESSIONAL"}
            else "WARNING"
        )
        return success(
            result,
            warnings=(
                []
                if quality == "PASS"
                else ["Valuation observation is single-source or unverified"]
            ),
            data_quality=quality,
        )

    @app.post("/v1/satellite-signal-policy-drafts")
    def satellite_signal_policy_draft_create(
        request: SatelliteSignalPolicyDraftRequest,
    ) -> dict[str, Any]:
        return success(signals.create_policy_draft(**request.model_dump()))

    @app.get("/v1/satellite-signal-policy-drafts/{draft_id}")
    def satellite_signal_policy_draft_get(draft_id: str) -> dict[str, Any]:
        return success(signals.get_policy_draft(draft_id=draft_id))

    @app.post("/v1/satellite-signal-policy-drafts/{draft_id}/commit")
    def satellite_signal_policy_draft_commit(
        draft_id: str,
        request: TransactionDraftCommitRequest,
    ) -> dict[str, Any]:
        return success(
            signals.commit_policy_draft(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.get("/v1/satellite-signal-policies")
    def satellite_signal_policy_list(
        portfolio_id: str | None = None,
    ) -> dict[str, Any]:
        return success({"items": signals.list_policies(portfolio_id=portfolio_id)})

    @app.post("/v1/satellite-signal-snapshots")
    def satellite_signal_snapshot_build(
        request: SatelliteSignalSnapshotRequest,
    ) -> dict[str, Any]:
        result = signals.build_snapshot(
            portfolio_id=request.portfolio_id,
            as_of_date=(request.as_of_date.isoformat() if request.as_of_date else None),
            actor_ref=request.actor_ref,
        )
        quality = (
            "PASS" if all(item["data_quality"] == "PASS" for item in result["items"]) else "WARNING"
        )
        return success(result, data_quality=quality)

    @app.get("/v1/satellite-signal-snapshots")
    def satellite_signal_snapshot_list(
        portfolio_id: str,
        as_of_date: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": signals.list_snapshots(
                    portfolio_id=portfolio_id,
                    as_of_date=as_of_date,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/valuation-snapshot")
    def valuation_snapshot_get(
        portfolio_id: str,
        instrument_code: str,
        metric: str = "PE",
        as_of_date: str | None = None,
        lookback_days: int = Query(default=1826, ge=30, le=7305),
    ) -> dict[str, Any]:
        result = risk.valuation_snapshot(
            portfolio_id=portfolio_id,
            instrument_code=instrument_code,
            metric=metric,
            as_of_date=as_of_date,
            lookback_days=lookback_days,
        )
        return success(
            result,
            warnings=(
                ["Valuation evidence is single-source or unverified"]
                if result.get("data_quality") == "WARNING"
                else []
            ),
            data_quality=str(result.get("data_quality", "PASS")),
        )

    @app.post("/v1/risk-scans")
    def risk_scan(request: RiskScanRequest) -> dict[str, Any]:
        result = risk.scan(
            portfolio_id=request.portfolio_id,
            account_id=request.account_id,
            as_of_date=(request.as_of_date.isoformat() if request.as_of_date else None),
            liquidity_amount=(
                str(request.liquidity_amount) if request.liquidity_amount is not None else None
            ),
            liquidity_destination=request.liquidity_destination,
            include_rule_hits=request.include_rule_hits,
        )
        return success(
            result,
            warnings=(
                ["Risk scan was data-blocked"]
                if result["data_quality"] == "SOURCE_ERROR"
                else (
                    ["Risk scan used single-source or unverified valuation evidence"]
                    if result["data_quality"] == "WARNING"
                    else []
                )
            ),
            data_quality=result["data_quality"],
        )

    @app.get("/v1/rule-hits")
    def rule_hit_list(
        portfolio_id: str,
        instrument_code: str | None = None,
        rule_code: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
        include_details: bool = False,
    ) -> dict[str, Any]:
        if limit < 1 or limit > 200 or offset < 0:
            raise LedgerError(
                "INVALID_PAGINATION",
                "limit must be between 1 and 200 and offset must be non-negative",
            )
        result = risk.list_rule_hits(
            portfolio_id=portfolio_id,
            instrument_code=instrument_code,
            rule_code=rule_code,
            status=status,
            limit=limit,
            offset=offset,
            include_details=include_details,
        )
        return success(result)

    @app.post("/v1/lifecycle-observations")
    def lifecycle_observation_create(
        request: LifecycleObservationCreateRequest,
    ) -> dict[str, Any]:
        result = risk.record_lifecycle_observation(
            instrument_code=request.instrument_code,
            observation_type=request.observation_type,
            observation_date=request.observation_date.isoformat(),
            facts=request.facts,
            source_type=request.source_type,
            source_name=request.source_name,
            source_ref=request.source_ref,
            verification_status=request.verification_status,
            observed_at=request.observed_at.isoformat(),
            actor_ref=request.actor_ref,
        )
        quality = "PASS" if result["verification_status"] == "VERIFIED" else "WARNING"
        return success(
            result,
            warnings=[] if quality == "PASS" else ["Lifecycle evidence is unverified"],
            data_quality=quality,
        )

    @app.get("/v1/lifecycle-observations")
    def lifecycle_observation_list(
        instrument_code: str | None = None,
        observation_type: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": risk.list_lifecycle_observations(
                    instrument_code=instrument_code,
                    observation_type=observation_type,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/sell-proposals")
    def sell_proposal_list(
        portfolio_id: str,
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": risk.list_proposals(
                    portfolio_id=portfolio_id,
                    status=status,
                    limit=limit,
                )
            }
        )

    @app.get("/v1/sell-proposals/{proposal_id}")
    def sell_proposal_get(proposal_id: str) -> dict[str, Any]:
        return success(risk.get_proposal(proposal_id=proposal_id))

    @app.post("/v1/sell-proposals/{proposal_id}/decision-drafts")
    def sell_decision_draft_create(
        proposal_id: str,
        request: SellDecisionDraftCreateRequest,
    ) -> dict[str, Any]:
        return success(
            risk.create_decision_draft(
                proposal_id=proposal_id,
                decision=request.decision,
                user_reason=request.user_reason,
                actor_ref=request.actor_ref,
            )
        )

    @app.post("/v1/sell-decision-drafts/{draft_id}/commit")
    def sell_decision_commit(
        draft_id: str,
        request: TransactionDraftCommitRequest,
    ) -> dict[str, Any]:
        return success(
            risk.commit_decision(
                draft_id=draft_id,
                confirmation_token=request.confirmation_token,
                confirmed_by=request.confirmed_by,
            )
        )

    @app.get("/v1/sell-followups")
    def sell_followup_list(
        portfolio_id: str,
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return success(
            {
                "items": risk.list_followups(
                    portfolio_id=portfolio_id,
                    status=status,
                    limit=limit,
                )
            }
        )

    @app.post("/v1/sell-followups/{followup_id}/evaluate")
    def sell_followup_evaluate(
        followup_id: str,
        request: SellFollowupEvaluateRequest,
    ) -> dict[str, Any]:
        return success(
            risk.evaluate_followup(
                followup_id=followup_id,
                as_of_date=(request.as_of_date.isoformat() if request.as_of_date else None),
                actor_ref=request.actor_ref,
            )
        )

    return app


app = create_app()


def main() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "investor_core.api.app:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        log_config=build_uvicorn_log_config(settings.core_log_path, settings.log_level),
    )
