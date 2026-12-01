"""SQLite connection policy and deterministic readiness checks."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.exc import SQLAlchemyError

from investor_core.config import Settings

if TYPE_CHECKING:
    from investor_core.health import CheckResult


REQUIRED_TABLES = {
    "shadow_models", "shadow_records",
    "research_update_runs", "research_update_evidence",
    "holding_review_snapshots", "holding_review_tasks", "holding_review_events",
    "research_thesis_actions",
    "research_thesis_observations",
    "research_benchmark_mappings",
    "research_benchmark_runs",
    "execution_quota_observations",
    "research_case_versions",
    "research_decision_journal",
    "execution_constraints",
    "execution_constraint_drafts",
    "alembic_version",
    "accounts",
    "alerts",
    "audit_events",
    "automation_policies",
    "automation_policy_drafts",
    "automation_scheduler_snapshots",
    "scheduler_control",
    "scheduler_change_drafts",
    "scheduler_worker_snapshots",
    "backups",
    "cash_event_drafts",
    "cash_ledger_events",
    "holding_snapshots",
    "instruments",
    "job_runs",
    "market_nav_snapshots",
    "market_data_source_health",
    "market_discovery_items",
    "market_discovery_changes",
    "market_discovery_runs",
    "market_sync_runs",
    "market_nav_verifications",
    "market_research_evidence",
    "research_evidence_changes",
    "research_coverage_snapshots",
    "research_coverage_changes",
    "research_collection_tasks",
    "research_collection_claims",
    "research_collection_task_receipts",
    "research_connector_health_receipts",
    "research_source_config_drafts",
    "research_source_configs",
    "research_watchlist_entries",
    "research_watchlist_review_snapshots",
    "research_watchlist_transition_drafts",
    "research_watchlist_transitions",
    "notification_delivery_attempts",
    "notification_outbox",
    "notification_test_requests",
    "official_nav_backfill_batches",
    "performance_snapshots",
    "periodic_reviews",
    "portfolios",
    "report_bundles",
    "review_action_items",
    "review_action_decision_drafts",
    "review_action_decisions",
    "review_action_outcome_drafts",
    "review_action_outcomes",
    "review_trend_snapshots",
    "runtime_mode_snapshots",
    "satellite_signal_policies",
    "satellite_signal_policy_drafts",
    "satellite_signal_snapshots",
    "schema_meta",
    "settings",
    "strategy_assignments",
    "strategy_definitions",
    "strategy_instrument_configs",
    "strategy_versions",
    "manual_investment_decisions",
    "investment_plans",
    "plan_items",
    "plan_revisions",
    "plan_execution_links",
    "weekly_plan_skip_drafts",
    "weekly_plan_partial_close_drafts",
    "weekly_report_drafts",
    "weekly_reports",
    "weekly_no_investment_drafts",
    "external_subscriptions",
    "external_subscription_confirmations",
    "external_subscription_drafts",
    "subscription_confirmation_transaction_links",
    "transaction_drafts",
    "transactions",
}
EXPECTED_ALEMBIC_REVISION = "0047_optional_order_plan"


def ensure_database_parent(settings: Settings) -> None:
    if str(settings.db_path) != ":memory:":
        Path(settings.db_path).resolve().parent.mkdir(parents=True, exist_ok=True)


def create_sqlite_engine(settings: Settings) -> Engine:
    engine = create_engine(
        settings.database_url,
        connect_args={"check_same_thread": False},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def set_sqlite_pragmas(dbapi_connection: object, _connection_record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

    return engine


def check_database(settings: Settings) -> list[CheckResult]:
    # Local import avoids a runtime cycle between health models and database checks.
    from investor_core.health import CheckResult, CheckStatus

    if str(settings.db_path) != ":memory:" and not Path(settings.db_path).resolve().exists():
        return [
            CheckResult(
                name="database",
                status=CheckStatus.FAIL,
                message="Database file does not exist; run `investor db migrate`",
                details={"path": str(Path(settings.db_path).resolve())},
            )
        ]

    engine = create_sqlite_engine(settings)
    try:
        with engine.connect() as connection:
            quick_check = connection.execute(text("PRAGMA quick_check")).scalar_one()
            journal_mode = connection.execute(text("PRAGMA journal_mode")).scalar_one()
            table_names = set(inspect(connection).get_table_names())
            missing = sorted(REQUIRED_TABLES - table_names)
            current_revision = (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                if "alembic_version" in table_names
                else None
            )

        checks: list[CheckResult] = [
            CheckResult(
                name="sqlite-integrity",
                status=(CheckStatus.PASS if quick_check == "ok" else CheckStatus.FAIL),
                message=f"SQLite quick_check: {quick_check}",
            ),
            CheckResult(
                name="sqlite-wal",
                status=(
                    CheckStatus.PASS if str(journal_mode).lower() == "wal" else CheckStatus.FAIL
                ),
                message=f"SQLite journal mode: {journal_mode}",
            ),
        ]
        schema_current = not missing and current_revision == EXPECTED_ALEMBIC_REVISION
        if missing:
            schema_message = f"Missing required tables: {', '.join(missing)}"
        elif current_revision != EXPECTED_ALEMBIC_REVISION:
            schema_message = (
                f"Database revision {current_revision or 'none'} is not current; "
                "run `investor db migrate`"
            )
        else:
            schema_message = "Database schema is current"
        checks.append(
            CheckResult(
                name="database-schema",
                status=CheckStatus.PASS if schema_current else CheckStatus.FAIL,
                message=schema_message,
                details={
                    "table_count": len(table_names),
                    "current_revision": current_revision,
                    "expected_revision": EXPECTED_ALEMBIC_REVISION,
                },
            )
        )
        return checks
    except SQLAlchemyError as exc:
        return [
            CheckResult(
                name="database",
                status=CheckStatus.FAIL,
                message="Database connection or schema check failed",
                details={"error_type": type(exc).__name__},
            )
        ]
    finally:
        engine.dispose()
