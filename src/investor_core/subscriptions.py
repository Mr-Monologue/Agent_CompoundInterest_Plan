"""Governed lifecycle for fund subscriptions performed on external platforms."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn
from uuid import uuid4
from zoneinfo import ZoneInfo

from investor_core.config import Settings
from investor_core.ledger import (
    JsonDict,
    LedgerError,
    LedgerService,
    transaction_draft_payload,
    transaction_draft_payload_hash,
)
from investor_core.planning import PlanningService

MONEY_SCALE = 100
NAV_SCALE = 1_000_000
SHARE_SCALE = 1_000_000
GROSS_ROUNDING_TOLERANCE_MINOR = 1


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _hash(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _scaled(value: str, scale: int, field: str) -> int:
    try:
        result = int((Decimal(value) * scale).to_integral_exact())
    except Exception as exc:
        raise LedgerError("INVALID_DECIMAL", f"{field} must use an exact decimal") from exc
    if result < 0:
        raise LedgerError("INVALID_AMOUNT", f"{field} must not be negative")
    return result


def _money(value: int) -> str:
    return f"{Decimal(value) / MONEY_SCALE:.2f}"


def _decimal(value: int, scale: int, places: int) -> str:
    return f"{Decimal(value) / scale:.{places}f}"


class SubscriptionService:
    """Store external facts without executing orders or inferring platform state."""

    def __init__(
        self,
        settings: Settings,
        *,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.settings = settings
        self._now = now
        self._ledger = LedgerService(settings, now=now)
        self._planning = PlanningService(settings, now=now)

    def _connect(self) -> sqlite3.Connection:
        database_path = (
            ":memory:"
            if str(self.settings.db_path) == ":memory:"
            else str(Path(self.settings.db_path).resolve())
        )
        connection = sqlite3.connect(database_path, timeout=10.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        return connection

    @staticmethod
    def _rollback_and_raise(
        connection: sqlite3.Connection, error: LedgerError
    ) -> NoReturn:
        connection.rollback()
        raise error

    def _audit(
        self,
        connection: sqlite3.Connection,
        *,
        actor_type: str,
        actor_ref: str,
        action: str,
        entity_type: str,
        entity_id: str,
        details: JsonDict,
        before_hash: str | None = None,
        after_hash: str | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO audit_events (
                id, occurred_at, actor_type, actor_ref, action,
                entity_type, entity_id, details_json, before_hash, after_hash, trace_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                _iso(self._now()),
                actor_type,
                actor_ref,
                action,
                entity_type,
                entity_id,
                json.dumps(details, ensure_ascii=False, sort_keys=True),
                before_hash,
                after_hash,
                str(uuid4()),
            ),
        )

    @staticmethod
    def _subscription_query() -> str:
        return """
            SELECT s.*, i.code AS instrument_code, i.name AS instrument_name,
                   p.plan_date, p.status AS plan_status
            FROM external_subscriptions s
            JOIN instruments i ON i.id=s.instrument_id
            LEFT JOIN investment_plans p ON p.id=s.weekly_plan_id
        """

    def _subscription_row(
        self, connection: sqlite3.Connection, subscription_id: str
    ) -> sqlite3.Row:
        row = connection.execute(
            self._subscription_query() + " WHERE s.id=?", (subscription_id,)
        ).fetchone()
        if row is None:
            raise LedgerError(
                "EXTERNAL_SUBSCRIPTION_NOT_FOUND",
                "没有找到该场外申购记录。",
                http_status=404,
            )
        assert isinstance(row, sqlite3.Row)
        return row

    @staticmethod
    def _active_confirmation_rows(
        connection: sqlite3.Connection, subscription_id: str
    ) -> list[sqlite3.Row]:
        return connection.execute(
            """
            SELECT c.*, l.transaction_draft_id, l.transaction_id,
                   l.plan_linked_amount_minor, l.gross_amount_minor,
                   l.confirmed_amount_minor AS linked_confirmed_amount_minor,
                   l.fee_minor AS linked_fee_minor,
                   d.amount_minor AS transaction_draft_amount_minor,
                   d.status AS transaction_draft_status,
                   d.request_hash AS transaction_draft_payload_hash,
                   t.amount_minor AS transaction_amount_minor,
                   t.reversed_by_transaction_id
            FROM external_subscription_confirmations c
            LEFT JOIN subscription_confirmation_transaction_links l
              ON l.confirmation_id=c.id
            LEFT JOIN transaction_drafts d ON d.id=l.transaction_draft_id
            LEFT JOIN transactions t ON t.id=l.transaction_id
            WHERE c.subscription_id=? AND c.kind='CONFIRMATION'
              AND c.reversed_by_confirmation_id IS NULL
            ORDER BY c.confirmation_business_date, c.created_at, c.id
            """,
            (subscription_id,),
        ).fetchall()

    def _refresh_subscription(
        self, connection: sqlite3.Connection, row: sqlite3.Row
    ) -> sqlite3.Row:
        confirmations = self._active_confirmation_rows(connection, str(row["id"]))
        confirmed = sum(int(item["confirmed_amount_minor"]) for item in confirmations)
        fees = sum(int(item["fee_minor"]) for item in confirmations)
        refunded = sum(int(item["refunded_amount_minor"]) for item in confirmations)
        cancelled = int(row["cancelled_amount_minor"])
        requested = int(row["requested_amount_minor"])
        consumed = confirmed + fees + refunded + cancelled
        if consumed > requested:
            self._rollback_and_raise(
                connection,
                LedgerError(
                    "SUBSCRIPTION_AMOUNT_EXCEEDED",
                    "确认金额、费用、退款和取消金额合计超过原申购金额。",
                    http_status=409,
                ),
            )
        pending = requested - consumed
        current = str(row["status"])
        if current in {"CANCELLED", "REJECTED"}:
            status = current
        elif pending == 0 and confirmed > 0:
            status = "CONFIRMED"
        elif confirmed > 0:
            status = "PARTIALLY_CONFIRMED"
        elif current == "PENDING_CONFIRMATION":
            status = "PENDING_CONFIRMATION"
        else:
            status = "SUBMITTED"
        connection.execute(
            """
            UPDATE external_subscriptions
            SET status=?, pending_amount_minor=?, confirmed_amount_minor=?,
                fee_minor=?, refunded_amount_minor=?, updated_at=?
            WHERE id=?
            """,
            (
                status,
                pending,
                confirmed,
                fees,
                refunded,
                _iso(self._now()),
                row["id"],
            ),
        )
        return self._subscription_row(connection, str(row["id"]))

    def _subscription_data(
        self, connection: sqlite3.Connection, row: sqlite3.Row
    ) -> JsonDict:
        confirmations = self._active_confirmation_rows(connection, str(row["id"]))
        confirmation_items: list[JsonDict] = []
        confirmed_unbooked = 0
        booked_gross = 0
        for item in confirmations:
            precision = str(item["confirmed_at_precision"])
            confirmed_at = str(item["confirmed_at"])
            active_transaction = (
                item["transaction_id"] is not None
                and item["reversed_by_transaction_id"] is None
            )
            cash_use = int(item["confirmed_amount_minor"]) + int(item["fee_minor"])
            gross_amount = int(item["gross_amount_minor"] or cash_use)
            if active_transaction:
                booked_gross += gross_amount
            else:
                confirmed_unbooked += gross_amount
            confirmation_items.append(
                {
                    "id": str(item["id"]),
                    "confirmation_business_date": str(item["confirmation_business_date"]),
                    "confirmed_at": confirmed_at,
                    "confirmed_at_precision": precision,
                    "confirmed_at_is_exact": precision == "EXACT",
                    "confirmed_at_display": (
                        confirmed_at
                        if precision == "EXACT"
                        else str(item["confirmation_business_date"])
                    ),
                    "nav_date": str(item["nav_date"]),
                    "nav": _decimal(int(item["nav_micros"]), NAV_SCALE, 6),
                    "confirmed_shares": _decimal(
                        int(item["confirmed_shares_micros"]), SHARE_SCALE, 6
                    ),
                    "confirmed_amount": _money(int(item["confirmed_amount_minor"])),
                    "fee": _money(int(item["fee_minor"])),
                    "gross_amount": _money(gross_amount),
                    "refunded_amount": _money(int(item["refunded_amount_minor"])),
                    "external_reference": item["external_reference"],
                    "ledger_status": "BOOKED" if active_transaction else "AWAITING_USER_POSTING",
                    "transaction_id": item["transaction_id"],
                    "transaction_draft_id": item["transaction_draft_id"],
                    "transaction_draft_status": item["transaction_draft_status"],
                    "transaction_draft_amount": (
                        _money(int(item["transaction_draft_amount_minor"]))
                        if item["transaction_draft_amount_minor"] is not None
                        else None
                    ),
                    "transaction_amount": (
                        _money(int(item["transaction_amount_minor"]))
                        if item["transaction_amount_minor"] is not None
                        else None
                    ),
                }
            )
        expected = row["expected_confirmation_date"]
        today = self._now().astimezone(ZoneInfo(self.settings.timezone)).date()
        overdue = (
            expected is not None
            and date.fromisoformat(str(expected)) < today
            and int(row["pending_amount_minor"]) > 0
        )
        pending_external = int(row["pending_amount_minor"])
        return {
            "id": str(row["id"]),
            "portfolio_id": str(row["portfolio_id"]),
            "account_id": str(row["account_id"]),
            "weekly_plan_id": row["weekly_plan_id"],
            "plan_date": row["plan_date"],
            "plan_status": row["plan_status"],
            "instrument_id": str(row["instrument_id"]),
            "instrument_code": str(row["instrument_code"]),
            "instrument_name": str(row["instrument_name"]),
            "requested_amount": _money(int(row["requested_amount_minor"])),
            "currency": str(row["currency"]),
            "submitted_at": str(row["submitted_at"]),
            "submitted_business_date": str(row["submitted_business_date"]),
            "expected_confirmation_date": expected,
            "external_platform": str(row["external_platform"]),
            "external_reference": row["external_reference"],
            "status": str(row["status"]),
            "pending_external_amount": _money(pending_external),
            "confirmed_amount": _money(int(row["confirmed_amount_minor"])),
            "confirmed_unbooked_amount": _money(confirmed_unbooked),
            "booked_amount": _money(booked_gross),
            "booked_plan_amount": _money(booked_gross if row["weekly_plan_id"] else 0),
            "budget_occupied": _money(pending_external + confirmed_unbooked + booked_gross),
            "in_flight_amount": _money(pending_external + confirmed_unbooked),
            "fee": _money(int(row["fee_minor"])),
            "refunded_amount": _money(int(row["refunded_amount_minor"])),
            "cancelled_amount": _money(int(row["cancelled_amount_minor"])),
            "confirmation_overdue": overdue,
            "source": str(row["source"]),
            "recorded_by": str(row["recorded_by"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "confirmations": confirmation_items,
            "holding_changed": False,
            "trade_executed": False,
        }

    def _draft_ttl_minutes(self, action: str) -> int:
        if action in {"SUBMIT", "CONFIRM"}:
            return self.settings.external_subscription_confirmation_ttl_minutes
        return self.settings.confirmation_ttl_minutes

    def _draft_data(self, row: sqlite3.Row) -> JsonDict:
        status = str(row["status"])
        if (
            row["committed_at"] is None
            and status in {"PENDING", "EXPIRED"}
            and _parse_iso(str(row["expires_at"])) <= self._now()
        ):
            status = "EXPIRED"
        return {
            "id": str(row["id"]),
            "action": str(row["action"]),
            "subscription_id": row["subscription_id"],
            "payload": json.loads(str(row["payload_json"])),
            "payload_hash": str(row["payload_hash"]),
            "idempotency_key": str(row["idempotency_key"]),
            "status": status,
            "expires_at": str(row["expires_at"]),
            "created_at": str(row["created_at"]),
            "renewed_at": row["renewed_at"],
            "renewal_count": int(row["renewal_count"]),
            "confirmed_at_precision": row["confirmed_at_precision"],
            "revised_at": row["revised_at"],
            "revision_count": int(row["revision_count"]),
            "committed_at": row["committed_at"],
            "committed_entity_id": row["committed_entity_id"],
        }

    def _create_draft(
        self,
        *,
        action: str,
        payload: JsonDict,
        idempotency_key: str,
        actor_ref: str,
        subscription_id: str | None = None,
    ) -> JsonDict:
        key = idempotency_key.strip()
        actor = actor_ref.strip()
        if not key or not actor:
            raise LedgerError("MISSING_REQUIRED_FIELD", "幂等键和记录人不能为空。")
        payload_hash = _hash(payload)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM external_subscription_drafts WHERE idempotency_key=?",
                (key,),
            ).fetchone()
            if existing is not None:
                if str(existing["payload_hash"]) != payload_hash or str(
                    existing["action"]
                ) != action:
                    self._rollback_and_raise(
                        connection,
                        LedgerError(
                            "IDEMPOTENCY_CONFLICT",
                            "同一幂等键已经用于不同的申购草稿。",
                            http_status=409,
                        ),
                    )
                connection.commit()
                draft_data = self._draft_data(existing)
                return {
                    "draft": draft_data,
                    "confirmation_token": None,
                    "reused": True,
                    "warnings": [
                        (
                            "已复用相同的过期草稿; 请调用 "
                            "external_subscription_draft_renew 获取新的短期确认信息。"
                            if draft_data["status"] == "EXPIRED"
                            else "已复用相同草稿; 请使用原确认信息。"
                        )
                    ],
                }
            if subscription_id is not None:
                self._subscription_row(connection, subscription_id)
            now = self._now()
            draft_id = str(uuid4())
            token = secrets.token_urlsafe(24)
            expires_at = now + timedelta(minutes=self._draft_ttl_minutes(action))
            connection.execute(
                """
                INSERT INTO external_subscription_drafts (
                    id, action, subscription_id, payload_json, payload_hash, status,
                    idempotency_key, confirmation_digest, expires_at, created_at,
                    committed_at, committed_entity_id, actor_ref,
                    confirmed_at_precision, revised_at, revision_count
                ) VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, NULL, NULL, ?,
                          ?, NULL, 0)
                """,
                (
                    draft_id,
                    action,
                    subscription_id,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    payload_hash,
                    key,
                    _token_digest(token),
                    _iso(expires_at),
                    _iso(now),
                    actor,
                    payload.get("confirmed_at_precision") if action == "CONFIRM" else None,
                ),
            )
            self._audit(
                connection,
                actor_type="AGENT",
                actor_ref=actor,
                action=f"EXTERNAL_SUBSCRIPTION_{action}_DRAFT_CREATED",
                entity_type="external_subscription_draft",
                entity_id=draft_id,
                details={"subscription_id": subscription_id, "expires_at": _iso(expires_at)},
            )
            row = connection.execute(
                "SELECT * FROM external_subscription_drafts WHERE id=?", (draft_id,)
            ).fetchone()
            assert row is not None
            connection.commit()
            return {
                "draft": self._draft_data(row),
                "confirmation_token": token,
                "reused": False,
                "warnings": [],
            }
        finally:
            connection.close()

    @staticmethod
    def _attach_order_reference(
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        reference: str,
        now: str,
    ) -> None:
        other = connection.execute(
            "SELECT id FROM external_subscriptions WHERE account_id=? "
            "AND external_platform=? AND external_reference=? AND id<>?",
            (row["account_id"], row["external_platform"], reference, row["id"]),
        ).fetchone()
        if other or row["external_reference"] not in (None, reference):
            raise LedgerError("ORDER_REFERENCE_CONFLICT", "订单号与已有记录冲突。", http_status=409)
        connection.execute(
            "UPDATE external_subscriptions SET external_reference=?, updated_at=? WHERE id=?",
            (reference, now, row["id"]),
        )

    def create_submission_draft(
        self,
        *,
        portfolio_id: str,
        account_id: str,
        weekly_plan_id: str | None = None,
        instrument_code: str,
        requested_amount: str,
        submitted_at: str,
        submitted_business_date: str,
        external_platform: str,
        idempotency_key: str,
        external_reference: str | None = None,
        reconcile_subscription_id: str | None = None,
        expected_confirmation_date: str | None = None,
        source: str = "USER_REPORTED",
        actor_ref: str = "hermes",
    ) -> JsonDict:
        amount_minor = _scaled(requested_amount, MONEY_SCALE, "requested_amount")
        if amount_minor <= 0:
            raise LedgerError("INVALID_AMOUNT", "申购金额必须大于零。")
        timestamp = _parse_iso(submitted_at)
        if timestamp.utcoffset() is None:
            raise LedgerError("TIMEZONE_REQUIRED", "申购提交时间必须包含时区。")
        business_date = date.fromisoformat(submitted_business_date)
        expected = (
            date.fromisoformat(expected_confirmation_date)
            if expected_confirmation_date
            else None
        )
        if expected is not None and expected < business_date:
            raise LedgerError(
                "INVALID_EXPECTED_CONFIRMATION_DATE", "预计确认日期不能早于申购日期。"
            )
        payload: JsonDict = {
            "portfolio_id": portfolio_id,
            "account_id": account_id,
            "weekly_plan_id": weekly_plan_id,
            "instrument_code": instrument_code.strip().upper(),
            "requested_amount_minor": amount_minor,
            "submitted_at": _iso(timestamp),
            "submitted_business_date": business_date.isoformat(),
            "expected_confirmation_date": expected.isoformat() if expected else None,
            "external_platform": external_platform.strip(),
            "external_reference": (external_reference or "").strip() or None,
            "source": source.strip().upper(),
        }
        if reconcile_subscription_id:
            if not payload["external_reference"]:
                raise LedgerError("ORDER_REFERENCE_REQUIRED", "补录原订单号需要平台凭据。")
            payload["reconcile_subscription_id"] = reconcile_subscription_id
        if not payload["external_platform"]:
            raise LedgerError("PLATFORM_REQUIRED", "必须记录外部申购平台。")
        return self._create_draft(
            action="SUBMIT",
            payload=payload,
            idempotency_key=idempotency_key,
            actor_ref=actor_ref,
        )

    def create_status_draft(
        self,
        *,
        subscription_id: str,
        target_status: str,
        reason: str,
        idempotency_key: str,
        actor_ref: str = "hermes",
    ) -> JsonDict:
        normalized = target_status.strip().upper()
        actions = {
            "PENDING_CONFIRMATION": "MARK_PENDING",
            "CANCELLED": "CANCEL",
            "REJECTED": "REJECT",
        }
        if normalized not in actions:
            raise LedgerError(
                "INVALID_SUBSCRIPTION_STATUS",
                "状态只能是待确认、已取消或已拒绝。",
            )
        if not reason.strip():
            raise LedgerError("REASON_REQUIRED", "必须记录状态变化原因。")
        return self._create_draft(
            action=actions[normalized],
            subscription_id=subscription_id,
            payload={"target_status": normalized, "reason": reason.strip()},
            idempotency_key=idempotency_key,
            actor_ref=actor_ref,
        )

    def _confirmation_payload(
        self,
        *,
        confirmed_at: str | None,
        confirmed_at_precision: str,
        confirmation_business_date: str,
        nav_date: str,
        nav: str,
        confirmed_shares: str,
        confirmed_amount: str,
        fee: str,
        refunded_amount: str,
        external_reference: str | None,
    ) -> JsonDict:
        precision = confirmed_at_precision.strip().upper()
        if precision not in {"EXACT", "DATE_ONLY"}:
            raise LedgerError(
                "INVALID_CONFIRMED_AT_PRECISION",
                "确认时间精度只能是 EXACT 或 DATE_ONLY。",
            )
        confirmation_date = date.fromisoformat(confirmation_business_date)
        business_timezone = ZoneInfo(self.settings.timezone)
        if precision == "EXACT":
            if not confirmed_at:
                raise LedgerError(
                    "CONFIRMED_AT_REQUIRED",
                    "精确确认时间必须包含真实的带时区时间戳。",
                )
            timestamp = _parse_iso(confirmed_at)
            if timestamp.utcoffset() is None:
                raise LedgerError("TIMEZONE_REQUIRED", "确认时间必须包含时区。")
            if timestamp.astimezone(business_timezone).date() != confirmation_date:
                raise LedgerError(
                    "CONFIRMED_AT_DATE_MISMATCH",
                    "精确确认时间在业务时区的日期必须等于确认日期。",
                )
        else:
            normalized_local = datetime.combine(
                confirmation_date,
                time.min,
                tzinfo=business_timezone,
            )
            if confirmed_at:
                supplied = _parse_iso(confirmed_at)
                if supplied.utcoffset() is None:
                    raise LedgerError("TIMEZONE_REQUIRED", "确认时间必须包含时区。")
                supplied_local = supplied.astimezone(business_timezone)
                if (
                    supplied_local.date() != confirmation_date
                    or supplied_local.timetz().replace(tzinfo=None) != time.min
                ):
                    raise LedgerError(
                        "DATE_ONLY_TIMESTAMP_NOT_NORMALIZED",
                        "仅日期确认不能携带虚构时刻; 请省略确认时间或使用业务日期零点。",
                    )
            timestamp = normalized_local
        nav_day = date.fromisoformat(nav_date)
        amount_minor = _scaled(confirmed_amount, MONEY_SCALE, "confirmed_amount")
        nav_micros = _scaled(nav, NAV_SCALE, "nav")
        shares_micros = _scaled(confirmed_shares, SHARE_SCALE, "confirmed_shares")
        fee_minor = _scaled(fee, MONEY_SCALE, "fee")
        refunded_minor = _scaled(refunded_amount, MONEY_SCALE, "refunded_amount")
        if min(amount_minor, nav_micros, shares_micros) <= 0:
            raise LedgerError(
                "INVALID_CONFIRMATION_FACT", "确认金额、净值和份额必须大于零。"
            )
        expected_minor = (nav_micros * shares_micros + 5_000_000_000) // 10_000_000_000
        proportional = (
            amount_minor * self.settings.transaction_amount_tolerance_bps + 9_999
        ) // 10_000
        allowed = max(self.settings.transaction_amount_tolerance_minor, proportional)
        if abs(amount_minor - expected_minor) > allowed:
            raise LedgerError(
                "AMOUNT_SHARE_MISMATCH",
                "确认金额、净值和份额超出账本允许误差。",
                details={
                    "confirmed_amount": _money(amount_minor),
                    "expected_amount": _money(expected_minor),
                    "allowed_difference": _money(allowed),
                },
            )
        return {
            "confirmed_at": _iso(timestamp),
            "confirmed_at_precision": precision,
            "confirmation_business_date": confirmation_date.isoformat(),
            "nav_date": nav_day.isoformat(),
            "nav_micros": nav_micros,
            "confirmed_shares_micros": shares_micros,
            "confirmed_amount_minor": amount_minor,
            "fee_minor": fee_minor,
            "refunded_amount_minor": refunded_minor,
            "external_reference": (
                external_reference.strip() if external_reference else None
            ),
        }

    def create_confirmation_draft(
        self,
        *,
        subscription_id: str,
        confirmed_at: str | None,
        confirmation_business_date: str,
        nav_date: str,
        nav: str,
        confirmed_shares: str,
        confirmed_amount: str,
        fee: str,
        refunded_amount: str,
        idempotency_key: str,
        external_reference: str | None = None,
        order_reference: str | None = None,
        reversal_of_confirmation_id: str | None = None,
        confirmed_at_precision: str = "EXACT",
        actor_ref: str = "hermes",
    ) -> JsonDict:
        if reversal_of_confirmation_id:
            reversal_payload: JsonDict = {
                "reversal_of_confirmation_id": reversal_of_confirmation_id,
                "reason": external_reference or "用户确认冲销错误的份额确认事实",
            }
            return self._create_draft(
                action="REVERSE_CONFIRMATION",
                subscription_id=subscription_id,
                payload=reversal_payload,
                idempotency_key=idempotency_key,
                actor_ref=actor_ref,
            )
        payload = self._confirmation_payload(
            confirmed_at=confirmed_at,
            confirmed_at_precision=confirmed_at_precision,
            confirmation_business_date=confirmation_business_date,
            nav_date=nav_date,
            nav=nav,
            confirmed_shares=confirmed_shares,
            confirmed_amount=confirmed_amount,
            fee=fee,
            refunded_amount=refunded_amount,
            external_reference=external_reference,
        )
        if order_reference and order_reference.strip():
            payload["order_reference"] = order_reference.strip()
        return self._create_draft(
            action="CONFIRM",
            subscription_id=subscription_id,
            payload=payload,
            idempotency_key=idempotency_key,
            actor_ref=actor_ref,
        )

    def create_confirmation_reversal_draft(
        self,
        *,
        subscription_id: str,
        confirmation_id: str,
        reason: str,
        idempotency_key: str,
        actor_ref: str = "hermes",
    ) -> JsonDict:
        """Draft a correction to one unposted confirmation fact."""
        if not reason.strip():
            raise LedgerError("REASON_REQUIRED", "A reversal reason is required.")
        return self._create_draft(
            action="REVERSE_CONFIRMATION",
            subscription_id=subscription_id,
            payload={
                "reversal_of_confirmation_id": confirmation_id,
                "reason": reason.strip(),
            },
            idempotency_key=idempotency_key,
            actor_ref=actor_ref,
        )

    def get_draft(self, *, draft_id: str) -> JsonDict:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM external_subscription_drafts WHERE id=?", (draft_id,)
            ).fetchone()
            if row is None:
                raise LedgerError(
                    "EXTERNAL_SUBSCRIPTION_DRAFT_NOT_FOUND",
                    "没有找到该申购草稿。",
                    http_status=404,
                )
            return self._draft_data(row)

    def renew_draft(
        self,
        *,
        draft_id: str,
        actor_ref: str = "hermes",
    ) -> JsonDict:
        """Issue one new token for an expired, unchanged and uncommitted draft."""
        actor = actor_ref.strip()
        if not actor:
            raise LedgerError("MISSING_REQUIRED_FIELD", "重签操作人不能为空。")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            draft = connection.execute(
                "SELECT * FROM external_subscription_drafts WHERE id=?", (draft_id,)
            ).fetchone()
            if draft is None:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "EXTERNAL_SUBSCRIPTION_DRAFT_NOT_FOUND",
                        "没有找到该申购草稿。",
                        http_status=404,
                    ),
                )
            if draft["committed_at"] is not None or str(draft["status"]) == "COMMITTED":
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_ALREADY_COMMITTED",
                        "已经成功提交的申购草稿不能重签。",
                        http_status=409,
                    ),
                )
            now = self._now()
            if _parse_iso(str(draft["expires_at"])) > now:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_NOT_EXPIRED",
                        "申购草稿尚未过期, 不能重签。",
                        http_status=409,
                    ),
                )
            if str(draft["status"]) not in {"PENDING", "EXPIRED"}:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_NOT_RENEWABLE",
                        f"草稿当前状态为 {draft['status']}, 不能重签。",
                        http_status=409,
                    ),
                )
            payload = json.loads(str(draft["payload_json"]))
            payload_hash = str(draft["payload_hash"])
            if _hash(payload) != payload_hash:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_PAYLOAD_CHANGED",
                        "申购草稿载荷与原始摘要不一致, 拒绝重签。",
                        http_status=409,
                    ),
                )
            token = secrets.token_urlsafe(24)
            expires_at = now + timedelta(
                minutes=self._draft_ttl_minutes(str(draft["action"]))
            )
            now_iso = _iso(now)
            updated = connection.execute(
                """
                UPDATE external_subscription_drafts
                SET confirmation_digest=?, expires_at=?, status='PENDING',
                    renewed_at=?, renewal_count=renewal_count + 1
                WHERE id=? AND committed_at IS NULL
                  AND status IN ('PENDING','EXPIRED') AND expires_at<=?
                  AND payload_hash=? AND idempotency_key=?
                """,
                (
                    _token_digest(token),
                    _iso(expires_at),
                    now_iso,
                    draft_id,
                    now_iso,
                    payload_hash,
                    str(draft["idempotency_key"]),
                ),
            )
            if updated.rowcount != 1:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_RENEWAL_CONFLICT",
                        "申购草稿已被其他请求提交或重签, 请重新读取状态。",
                        http_status=409,
                    ),
                )
            self._audit(
                connection,
                actor_type="AGENT",
                actor_ref=actor,
                action="EXTERNAL_SUBSCRIPTION_DRAFT_RENEWED",
                entity_type="external_subscription_draft",
                entity_id=draft_id,
                details={
                    "action": str(draft["action"]),
                    "idempotency_key": str(draft["idempotency_key"]),
                    "payload_hash": payload_hash,
                    "previous_expires_at": str(draft["expires_at"]),
                    "expires_at": _iso(expires_at),
                    "renewal_count": int(draft["renewal_count"]) + 1,
                },
            )
            row = connection.execute(
                "SELECT * FROM external_subscription_drafts WHERE id=?", (draft_id,)
            ).fetchone()
            assert row is not None
            connection.commit()
            return {
                "draft": self._draft_data(row),
                "confirmation_token": token,
                "renewed": True,
                "warnings": [],
                "business_facts_created": False,
            }
        finally:
            connection.close()

    def _validate_confirmation_business_payload(
        self,
        connection: sqlite3.Connection,
        *,
        subscription_id: str,
        payload: JsonDict,
    ) -> None:
        subscription = self._subscription_row(connection, subscription_id)
        if str(subscription["status"]) not in {
            "SUBMITTED",
            "PENDING_CONFIRMATION",
            "PARTIALLY_CONFIRMED",
        }:
            raise LedgerError(
                "INVALID_SUBSCRIPTION_TRANSITION",
                "当前申购状态不能新增或修订份额确认草稿。",
                http_status=409,
            )
        submitted_day = date.fromisoformat(str(subscription["submitted_business_date"]))
        confirmation_day = date.fromisoformat(str(payload["confirmation_business_date"]))
        nav_day = date.fromisoformat(str(payload["nav_date"]))
        if confirmation_day < submitted_day or not (
            submitted_day <= nav_day <= confirmation_day
        ):
            raise LedgerError(
                "INVALID_CONFIRMATION_DATES",
                "净值日期和确认日期必须晚于或等于申购日期; "
                "且净值日期不能晚于确认日期。",
            )
        consumed = (
            int(payload["confirmed_amount_minor"])
            + int(payload["fee_minor"])
            + int(payload["refunded_amount_minor"])
        )
        if consumed > int(subscription["pending_amount_minor"]):
            raise LedgerError(
                "SUBSCRIPTION_CONFIRMATION_EXCEEDS_PENDING",
                "本次确认、费用和退款超过剩余在途金额。",
                http_status=409,
            )

    def revise_confirmation_draft(
        self,
        *,
        draft_id: str,
        expected_payload_hash: str,
        confirmed_at_precision: str,
        confirmed_at: str | None = None,
        confirmation_business_date: str | None = None,
        nav_date: str | None = None,
        nav: str | None = None,
        confirmed_shares: str | None = None,
        confirmed_amount: str | None = None,
        fee: str | None = None,
        refunded_amount: str | None = None,
        actor_ref: str = "hermes",
    ) -> JsonDict:
        """Atomically revise one uncommitted confirmation draft in place."""
        actor = actor_ref.strip()
        expected_hash = expected_payload_hash.strip()
        if not actor or not expected_hash:
            raise LedgerError(
                "MISSING_REQUIRED_FIELD",
                "预期载荷摘要和修订操作人不能为空。",
            )
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            draft = connection.execute(
                "SELECT * FROM external_subscription_drafts WHERE id=?",
                (draft_id,),
            ).fetchone()
            if draft is None:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "EXTERNAL_SUBSCRIPTION_DRAFT_NOT_FOUND",
                        "没有找到该申购草稿。",
                        http_status=404,
                    ),
                )
            if str(draft["action"]) != "CONFIRM":
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_NOT_CONFIRMATION",
                        "只有份额确认草稿可以使用该修订接口。",
                        http_status=409,
                    ),
                )
            if draft["committed_at"] is not None or str(draft["status"]) == "COMMITTED":
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_ALREADY_COMMITTED",
                        "已经成功提交的份额确认草稿不能修订。",
                        http_status=409,
                    ),
                )
            if str(draft["status"]) not in {"PENDING", "EXPIRED"}:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_NOT_REVISABLE",
                        f"草稿当前状态为 {draft['status']}, 不能修订。",
                        http_status=409,
                    ),
                )
            old_payload_hash = str(draft["payload_hash"])
            if not hmac.compare_digest(old_payload_hash, expected_hash):
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_PAYLOAD_HASH_MISMATCH",
                        "份额确认草稿已经变化; 请重新读取后再修订。",
                        http_status=409,
                    ),
                )
            old_payload = json.loads(str(draft["payload_json"]))
            if _hash(old_payload) != old_payload_hash:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_PAYLOAD_CHANGED",
                        "份额确认草稿载荷与保存的摘要不一致, 拒绝修订。",
                        http_status=409,
                    ),
                )
            requested_precision = confirmed_at_precision.strip().upper()
            effective_confirmed_at = (
                confirmed_at
                if confirmed_at is not None or requested_precision == "DATE_ONLY"
                else str(old_payload["confirmed_at"])
            )
            new_payload = self._confirmation_payload(
                confirmed_at=effective_confirmed_at,
                confirmed_at_precision=confirmed_at_precision,
                confirmation_business_date=(
                    confirmation_business_date
                    or str(old_payload["confirmation_business_date"])
                ),
                nav_date=nav_date or str(old_payload["nav_date"]),
                nav=(
                    nav
                    or _decimal(int(old_payload["nav_micros"]), NAV_SCALE, 6)
                ),
                confirmed_shares=(
                    confirmed_shares
                    or _decimal(
                        int(old_payload["confirmed_shares_micros"]),
                        SHARE_SCALE,
                        6,
                    )
                ),
                confirmed_amount=(
                    confirmed_amount
                    or _money(int(old_payload["confirmed_amount_minor"]))
                ),
                fee=fee if fee is not None else _money(int(old_payload["fee_minor"])),
                refunded_amount=(
                    refunded_amount
                    if refunded_amount is not None
                    else _money(int(old_payload["refunded_amount_minor"]))
                ),
                external_reference=old_payload.get("external_reference"),
            )
            if old_payload.get("order_reference"):
                new_payload["order_reference"] = old_payload["order_reference"]
            new_payload_hash = _hash(new_payload)
            if hmac.compare_digest(new_payload_hash, old_payload_hash):
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_REVISION_NO_CHANGES",
                        "修订后的份额确认事实与当前草稿完全相同。",
                        http_status=409,
                    ),
                )
            subscription_id = str(draft["subscription_id"])
            self._validate_confirmation_business_payload(
                connection,
                subscription_id=subscription_id,
                payload=new_payload,
            )
            changed_fields = sorted(
                key
                for key in set(old_payload) | set(new_payload)
                if old_payload.get(key) != new_payload.get(key)
            )
            token = secrets.token_urlsafe(24)
            now = self._now()
            now_iso = _iso(now)
            expires_at = _iso(
                now + timedelta(minutes=self._draft_ttl_minutes("CONFIRM"))
            )
            updated = connection.execute(
                """
                UPDATE external_subscription_drafts
                SET payload_json=?, payload_hash=?, confirmed_at_precision=?,
                    confirmation_digest=?, expires_at=?, status='PENDING',
                    revised_at=?, revision_count=revision_count + 1
                WHERE id=? AND action='CONFIRM' AND subscription_id=?
                  AND idempotency_key=? AND committed_at IS NULL
                  AND status IN ('PENDING','EXPIRED') AND payload_hash=?
                """,
                (
                    json.dumps(new_payload, ensure_ascii=False, sort_keys=True),
                    new_payload_hash,
                    new_payload["confirmed_at_precision"],
                    _token_digest(token),
                    expires_at,
                    now_iso,
                    draft_id,
                    subscription_id,
                    str(draft["idempotency_key"]),
                    expected_hash,
                ),
            )
            if updated.rowcount != 1:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_REVISION_CONFLICT",
                        "份额确认草稿已被其他请求提交或修订; 请重新读取状态。",
                        http_status=409,
                    ),
                )
            self._audit(
                connection,
                actor_type="AGENT",
                actor_ref=actor,
                action="EXTERNAL_SUBSCRIPTION_CONFIRMATION_DRAFT_REVISED",
                entity_type="external_subscription_draft",
                entity_id=draft_id,
                details={
                    "subscription_id": subscription_id,
                    "idempotency_key": str(draft["idempotency_key"]),
                    "old_payload_hash": old_payload_hash,
                    "new_payload_hash": new_payload_hash,
                    "changed_fields": changed_fields,
                    "confirmed_at_precision": new_payload["confirmed_at_precision"],
                    "confirmation_business_date": new_payload[
                        "confirmation_business_date"
                    ],
                    "revision_count": int(draft["revision_count"]) + 1,
                    "expires_at": expires_at,
                },
            )
            row = connection.execute(
                "SELECT * FROM external_subscription_drafts WHERE id=?",
                (draft_id,),
            ).fetchone()
            assert row is not None
            connection.commit()
            return {
                "draft": self._draft_data(row),
                "confirmation_token": token,
                "revised": True,
                "changed_fields": changed_fields,
                "business_facts_created": False,
                "warnings": [],
            }
        finally:
            connection.close()

    def _plan_capacity(
        self,
        connection: sqlite3.Connection,
        *,
        plan_id: str,
        instrument_id: str,
    ) -> tuple[int, int, int]:
        planned = connection.execute(
            """
            SELECT pi.candidate_amount_minor, p.status AS plan_status
            FROM investment_plans p
            JOIN plan_revisions pr ON pr.plan_id=p.id AND pr.revision=p.current_revision
            JOIN plan_items pi ON pi.plan_revision_id=pr.id
            WHERE p.id=? AND pi.instrument_id=? AND pi.action='CONTRIBUTE'
              AND pi.candidate_amount_minor > 0
            """,
            (plan_id, instrument_id),
        ).fetchone()
        if planned is None:
            raise LedgerError(
                "PLAN_INSTRUMENT_MISMATCH", "该基金不在当前冻结周计划中。", http_status=409
            )
        if str(planned["plan_status"]) not in {"FROZEN", "PARTIALLY_EXECUTED"}:
            raise LedgerError(
                "PLAN_NOT_OPEN_FOR_SUBSCRIPTION_POSTING",
                "The weekly plan is no longer open for subscription posting.",
                http_status=409,
            )
        executed = int(
            connection.execute(
                """
                SELECT COALESCE(SUM(l.linked_amount_minor), 0)
                FROM plan_execution_links l
                JOIN transactions t ON t.id=l.transaction_id
                WHERE l.plan_id=? AND t.instrument_id=?
                  AND t.reversed_by_transaction_id IS NULL
                """,
                (plan_id, instrument_id),
            ).fetchone()[0]
        )
        subscriptions = connection.execute(
            """
            SELECT s.id, s.requested_amount_minor, s.cancelled_amount_minor,
                   s.refunded_amount_minor,
                   COALESCE(SUM(
                       CASE WHEN t.id IS NOT NULL AND t.reversed_by_transaction_id IS NULL
                            THEN l.plan_linked_amount_minor ELSE 0 END
                   ), 0) AS booked_minor
            FROM external_subscriptions s
            LEFT JOIN external_subscription_confirmations c
              ON c.subscription_id=s.id AND c.kind='CONFIRMATION'
             AND c.reversed_by_confirmation_id IS NULL
            LEFT JOIN subscription_confirmation_transaction_links l
              ON l.confirmation_id=c.id
            LEFT JOIN transactions t ON t.id=l.transaction_id
            WHERE s.weekly_plan_id=? AND s.instrument_id=?
            GROUP BY s.id
            """,
            (plan_id, instrument_id),
        ).fetchall()
        reserved = sum(
            max(
                int(item["requested_amount_minor"])
                - int(item["cancelled_amount_minor"])
                - int(item["refunded_amount_minor"])
                - int(item["booked_minor"]),
                0,
            )
            for item in subscriptions
        )
        capacity = max(int(planned["candidate_amount_minor"]) - executed - reserved, 0)
        return int(planned["candidate_amount_minor"]), executed, capacity

    def commit_draft(
        self,
        *,
        draft_id: str,
        confirmation_token: str,
        confirmed_by: str,
        allowed_actions: set[str] | None = None,
    ) -> JsonDict:
        actor = confirmed_by.strip()
        if not actor or not confirmation_token:
            raise LedgerError("CONFIRMATION_REQUIRED", "必须明确确认并记录确认人。")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            draft = connection.execute(
                "SELECT * FROM external_subscription_drafts WHERE id=?", (draft_id,)
            ).fetchone()
            if draft is None:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "EXTERNAL_SUBSCRIPTION_DRAFT_NOT_FOUND",
                        "没有找到该申购草稿。",
                        http_status=404,
                    ),
                )
            action = str(draft["action"])
            if allowed_actions is not None and action not in allowed_actions:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_TYPE_MISMATCH",
                        "该草稿必须使用对应的精确提交操作。",
                        http_status=409,
                    ),
                )
            if not hmac.compare_digest(
                str(draft["confirmation_digest"]), _token_digest(confirmation_token)
            ):
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "INVALID_CONFIRMATION_TOKEN", "确认信息不匹配。", http_status=403
                    ),
                )
            if str(draft["status"]) == "COMMITTED":
                entity_id = str(draft["committed_entity_id"])
                if action == "CONFIRM" or action == "REVERSE_CONFIRMATION":
                    subscription_id = str(draft["subscription_id"])
                else:
                    subscription_id = entity_id
                result = self._subscription_data(
                    connection, self._subscription_row(connection, subscription_id)
                )
                connection.commit()
                return {"subscription": result, "idempotent_replay": True}
            if str(draft["status"]) == "EXPIRED" and draft["committed_at"] is None:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "CONFIRMATION_TOKEN_EXPIRED",
                        "草稿已经过期; 请调用 external_subscription_draft_renew 重签后再次确认。",
                        http_status=410,
                    ),
                )
            if str(draft["status"]) != "PENDING":
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_NOT_PENDING",
                        f"草稿当前状态为 {draft['status']}; 不能提交。",
                        http_status=409,
                    ),
                )
            if self._now() > _parse_iso(str(draft["expires_at"])):
                connection.execute(
                    "UPDATE external_subscription_drafts SET status='EXPIRED' WHERE id=?",
                    (draft_id,),
                )
                connection.commit()
                raise LedgerError(
                    "CONFIRMATION_TOKEN_EXPIRED",
                    "草稿已经过期; 请调用 external_subscription_draft_renew 重签后再次确认。",
                    http_status=410,
                )
            payload = json.loads(str(draft["payload_json"]))
            now = _iso(self._now())
            committed_entity_id: str
            if action == "SUBMIT" and payload.get("reconcile_subscription_id"):
                subscription_id = payload["reconcile_subscription_id"]
                row = self._subscription_row(connection, subscription_id)
                identity = (
                    "portfolio_id",
                    "account_id",
                    "external_platform",
                    "instrument_code",
                    "requested_amount_minor",
                    "submitted_at",
                )
                if any(row[field] != payload[field] for field in identity):
                    raise LedgerError(
                        "ORDER_REFERENCE_CONFLICT", "平台凭据与原申请不匹配。", http_status=409
                    )
                self._attach_order_reference(connection, row, payload["external_reference"], now)
                committed_entity_id = subscription_id
            elif action == "SUBMIT":
                if payload["weekly_plan_id"] is not None:
                    plan = connection.execute(
                        "SELECT * FROM investment_plans WHERE id=?",
                        (payload["weekly_plan_id"],),
                    ).fetchone()
                    if plan is None or str(plan["status"]) not in {
                        "FROZEN",
                        "PARTIALLY_EXECUTED",
                    }:
                        self._rollback_and_raise(
                            connection,
                            LedgerError(
                                "PLAN_NOT_OPEN_FOR_SUBMISSION",
                                "只有已冻结或部分执行的周计划可以记录外部申购。",
                                http_status=409,
                            ),
                        )
                    if (
                        str(plan["portfolio_id"]) != payload["portfolio_id"]
                        or str(plan["account_id"]) != payload["account_id"]
                    ):
                        self._rollback_and_raise(
                            connection,
                            LedgerError(
                                "SUBSCRIPTION_CONTEXT_MISMATCH",
                                "申购与周计划的组合或账户不一致。",
                                http_status=409,
                            ),
                        )
                instrument = connection.execute(
                    "SELECT * FROM instruments WHERE code=? AND status='ACTIVE'",
                    (payload["instrument_code"],),
                ).fetchone()
                if instrument is None or str(instrument["asset_type"]) != "FUND":
                    self._rollback_and_raise(
                        connection,
                        LedgerError(
                            "SUBSCRIPTION_INSTRUMENT_INVALID",
                            "外部申购只能关联已登记的可交易基金。",
                            http_status=409,
                        ),
                    )
                account = connection.execute(
                    "SELECT 1 FROM accounts WHERE id=? AND portfolio_id=? AND status='ACTIVE'",
                    (payload["account_id"], payload["portfolio_id"]),
                ).fetchone()
                if account is None:
                    self._rollback_and_raise(
                        connection,
                        LedgerError(
                            "ACCOUNT_NOT_FOUND", "没有找到活动账户。", http_status=409
                        ),
                    )
                requested = int(payload["requested_amount_minor"])
                reference = payload["external_reference"]
                matches = connection.execute(
                    """
                    SELECT id FROM external_subscriptions
                    WHERE portfolio_id=? AND account_id=? AND external_platform=? AND (
                        external_reference=? OR (
                            instrument_id=? AND submitted_at=? AND requested_amount_minor=?
                            AND (external_reference IS NULL OR ? IS NULL)
                        )
                    ) LIMIT 2
                    """,
                    (
                        payload["portfolio_id"],
                        payload["account_id"],
                        payload["external_platform"],
                        reference,
                        instrument["id"],
                        payload["submitted_at"],
                        requested,
                        reference,
                    ),
                ).fetchall()
                if matches:
                    raise LedgerError(
                        "SUBSCRIPTION_MATCH_REQUIRES_REVIEW",
                        "请回读申请特征或订单号相同的原订单。",
                        http_status=409,
                        details=(
                            {"subscription_id": matches[0]["id"]}
                            if len(matches) == 1
                            else {"multiple_matches": True}
                        ),
                    )
                if payload["weekly_plan_id"] is not None:
                    _, _, capacity = self._plan_capacity(
                        connection,
                        plan_id=payload["weekly_plan_id"],
                        instrument_id=str(instrument["id"]),
                    )
                    if requested > capacity:
                        self._rollback_and_raise(
                            connection,
                            LedgerError(
                                "SUBSCRIPTION_EXCEEDS_PLAN_REMAINING",
                                "申购金额超过该基金尚未安排的计划金额。",
                                http_status=409,
                                details={
                                    "requested_amount": _money(requested),
                                    "available_plan_amount": _money(capacity),
                                },
                            ),
                        )
                subscription_id = str(uuid4())
                connection.execute(
                    """
                    INSERT INTO external_subscriptions (
                        id, portfolio_id, account_id, weekly_plan_id, instrument_id,
                        requested_amount_minor, currency, submitted_at,
                        submitted_business_date, expected_confirmation_date,
                        external_platform, external_reference, status,
                        pending_amount_minor, confirmed_amount_minor, fee_minor,
                        refunded_amount_minor, cancelled_amount_minor, source,
                        recorded_by, idempotency_key, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'CNY', ?, ?, ?, ?, ?, 'SUBMITTED',
                              ?, 0, 0, 0, 0, ?, ?, ?, ?, ?)
                    """,
                    (
                        subscription_id,
                        payload["portfolio_id"],
                        payload["account_id"],
                        payload["weekly_plan_id"],
                        instrument["id"],
                        requested,
                        payload["submitted_at"],
                        payload["submitted_business_date"],
                        payload["expected_confirmation_date"],
                        payload["external_platform"],
                        payload["external_reference"],
                        requested,
                        payload["source"],
                        actor,
                        str(draft["idempotency_key"]),
                        now,
                        now,
                    ),
                )
                committed_entity_id = subscription_id
            else:
                subscription_id = str(draft["subscription_id"])
                row = self._subscription_row(connection, subscription_id)
                current = str(row["status"])
                if action == "MARK_PENDING":
                    if current != "SUBMITTED":
                        self._rollback_and_raise(
                            connection,
                            LedgerError(
                                "INVALID_SUBSCRIPTION_TRANSITION",
                                "只有已提交申购可以标记为等待平台确认。",
                                http_status=409,
                            ),
                        )
                    connection.execute(
                        "UPDATE external_subscriptions SET status='PENDING_CONFIRMATION', "
                        "updated_at=? WHERE id=?",
                        (now, subscription_id),
                    )
                    committed_entity_id = subscription_id
                elif action in {"CANCEL", "REJECT"}:
                    if current not in {
                        "SUBMITTED",
                        "PENDING_CONFIRMATION",
                        "PARTIALLY_CONFIRMED",
                    } or int(row["pending_amount_minor"]) <= 0:
                        self._rollback_and_raise(
                            connection,
                            LedgerError(
                                "INVALID_SUBSCRIPTION_TRANSITION",
                                "只有仍有在途余额的申购可以取消或拒绝。",
                                http_status=409,
                            ),
                        )
                    cancelled = int(row["cancelled_amount_minor"]) + int(
                        row["pending_amount_minor"]
                    )
                    terminal = "CANCELLED" if action == "CANCEL" else "REJECTED"
                    connection.execute(
                        """
                        UPDATE external_subscriptions
                        SET status=?, pending_amount_minor=0,
                            cancelled_amount_minor=?, updated_at=? WHERE id=?
                        """,
                        (terminal, cancelled, now, subscription_id),
                    )
                    committed_entity_id = subscription_id
                elif action == "CONFIRM":
                    if current not in {
                        "SUBMITTED",
                        "PENDING_CONFIRMATION",
                        "PARTIALLY_CONFIRMED",
                    }:
                        self._rollback_and_raise(
                            connection,
                            LedgerError(
                                "INVALID_SUBSCRIPTION_TRANSITION",
                                "当前申购状态不能新增份额确认。",
                                http_status=409,
                            ),
                        )
                    validated_payload = self._confirmation_payload(
                        confirmed_at=str(payload["confirmed_at"]),
                        confirmed_at_precision=str(
                            payload.get("confirmed_at_precision", "EXACT")
                        ),
                        confirmation_business_date=str(
                            payload["confirmation_business_date"]
                        ),
                        nav_date=str(payload["nav_date"]),
                        nav=_decimal(int(payload["nav_micros"]), NAV_SCALE, 6),
                        confirmed_shares=_decimal(
                            int(payload["confirmed_shares_micros"]),
                            SHARE_SCALE,
                            6,
                        ),
                        confirmed_amount=_money(
                            int(payload["confirmed_amount_minor"])
                        ),
                        fee=_money(int(payload["fee_minor"])),
                        refunded_amount=_money(int(payload["refunded_amount_minor"])),
                        external_reference=payload.get("external_reference"),
                    )
                    order_reference = payload.get("order_reference")
                    if order_reference:
                        validated_payload["order_reference"] = order_reference.strip()
                        self._attach_order_reference(connection, row, order_reference, now)
                    if validated_payload != payload:
                        self._rollback_and_raise(
                            connection,
                            LedgerError(
                                "DRAFT_PAYLOAD_NOT_CANONICAL",
                                "份额确认草稿不符合当前时间精度和账务契约。",
                                http_status=409,
                            ),
                        )
                    self._validate_confirmation_business_payload(
                        connection,
                        subscription_id=subscription_id,
                        payload=payload,
                    )
                    duplicate = connection.execute(
                        """
                        SELECT id FROM external_subscription_confirmations
                        WHERE subscription_id=? AND kind='CONFIRMATION'
                          AND reversed_by_confirmation_id IS NULL AND (
                            external_reference=? OR
                            (confirmation_business_date=? AND nav_date=? AND nav_micros=?
                             AND confirmed_shares_micros=? AND confirmed_amount_minor=?
                             AND fee_minor=? AND refunded_amount_minor=?
                             AND (external_reference IS NULL OR ? IS NULL)
                             AND (confirmed_at=? OR confirmed_at_precision='DATE_ONLY'
                                  OR ?='DATE_ONLY'))
                          ) LIMIT 1
                        """,
                        (
                            subscription_id,
                            payload["external_reference"],
                            payload["confirmation_business_date"],
                            payload["nav_date"],
                            payload["nav_micros"],
                            payload["confirmed_shares_micros"],
                            payload["confirmed_amount_minor"],
                            payload["fee_minor"],
                            payload["refunded_amount_minor"],
                            payload["external_reference"],
                            payload["confirmed_at"],
                            payload["confirmed_at_precision"],
                        ),
                    ).fetchone()
                    if duplicate:
                        raise LedgerError(
                            "CONFIRMATION_MATCH_REQUIRES_REVIEW",
                            "请核对已有份额确认。",
                            http_status=409,
                            details={"confirmation_id": duplicate["id"]},
                        )
                    confirmation_id = str(uuid4())
                    connection.execute(
                        """
                        INSERT INTO external_subscription_confirmations (
                            id, subscription_id, kind, confirmed_at,
                            confirmed_at_precision,
                            confirmation_business_date, nav_date, nav_micros,
                            confirmed_shares_micros, confirmed_amount_minor,
                            fee_minor, refunded_amount_minor, external_reference,
                            reversal_of_confirmation_id, reversed_by_confirmation_id,
                            recorded_by, idempotency_key, created_at
                        ) VALUES (?, ?, 'CONFIRMATION', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                                  NULL, NULL, ?, ?, ?)
                        """,
                        (
                            confirmation_id,
                            subscription_id,
                            payload["confirmed_at"],
                            payload["confirmed_at_precision"],
                            payload["confirmation_business_date"],
                            payload["nav_date"],
                            payload["nav_micros"],
                            payload["confirmed_shares_micros"],
                            payload["confirmed_amount_minor"],
                            payload["fee_minor"],
                            payload["refunded_amount_minor"],
                            payload["external_reference"],
                            actor,
                            str(draft["idempotency_key"]),
                            now,
                        ),
                    )
                    committed_entity_id = confirmation_id
                    self._refresh_subscription(connection, row)
                elif action == "REVERSE_CONFIRMATION":
                    original_id = str(payload["reversal_of_confirmation_id"])
                    original = connection.execute(
                        """
                        SELECT c.*, l.transaction_id, t.reversed_by_transaction_id
                        FROM external_subscription_confirmations c
                        LEFT JOIN subscription_confirmation_transaction_links l
                          ON l.confirmation_id=c.id
                        LEFT JOIN transactions t ON t.id=l.transaction_id
                        WHERE c.id=? AND c.subscription_id=?
                        """,
                        (original_id, subscription_id),
                    ).fetchone()
                    if (
                        original is None
                        or str(original["kind"]) != "CONFIRMATION"
                        or original["reversed_by_confirmation_id"] is not None
                    ):
                        self._rollback_and_raise(
                            connection,
                            LedgerError(
                                "CONFIRMATION_NOT_REVERSIBLE",
                                "原确认事实不存在或已经冲销。",
                                http_status=409,
                            ),
                        )
                    if (
                        original["transaction_id"] is not None
                        and original["reversed_by_transaction_id"] is None
                    ):
                        self._rollback_and_raise(
                            connection,
                            LedgerError(
                                "CONFIRMATION_TRANSACTION_ACTIVE",
                                "该确认已经生成正式交易; 必须先冲销交易事实。",
                                http_status=409,
                            ),
                        )
                    reversal_id = str(uuid4())
                    connection.execute(
                        """
                        INSERT INTO external_subscription_confirmations (
                            id, subscription_id, kind, confirmed_at,
                            confirmation_business_date, nav_date, nav_micros,
                            confirmed_shares_micros, confirmed_amount_minor,
                            fee_minor, refunded_amount_minor, external_reference,
                            reversal_of_confirmation_id, reversed_by_confirmation_id,
                            recorded_by, idempotency_key, created_at
                        ) VALUES (?, ?, 'REVERSAL', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                        """,
                        (
                            reversal_id,
                            subscription_id,
                            now,
                            original["confirmation_business_date"],
                            original["nav_date"],
                            original["nav_micros"],
                            original["confirmed_shares_micros"],
                            original["confirmed_amount_minor"],
                            original["fee_minor"],
                            original["refunded_amount_minor"],
                            payload["reason"],
                            original_id,
                            actor,
                            str(draft["idempotency_key"]),
                            now,
                        ),
                    )
                    connection.execute(
                        "UPDATE external_subscription_confirmations "
                        "SET reversed_by_confirmation_id=? WHERE id=?",
                        (reversal_id, original_id),
                    )
                    committed_entity_id = reversal_id
                    self._refresh_subscription(connection, row)
                else:
                    raise AssertionError(f"unsupported subscription draft action: {action}")
            connection.execute(
                """
                UPDATE external_subscription_drafts
                SET status='COMMITTED', committed_at=?, committed_entity_id=? WHERE id=?
                """,
                (now, committed_entity_id, draft_id),
            )
            self._audit(
                connection,
                actor_type="USER",
                actor_ref=actor,
                action=(
                    "EXTERNAL_SUBSCRIPTION_ORDER_REFERENCE_RECONCILED"
                    if payload.get("reconcile_subscription_id")
                    else f"EXTERNAL_SUBSCRIPTION_{action}_COMMITTED"
                ),
                entity_type=(
                    "external_subscription_confirmation"
                    if action in {"CONFIRM", "REVERSE_CONFIRMATION"}
                    else "external_subscription"
                ),
                entity_id=committed_entity_id,
                details={
                    "draft_id": draft_id,
                    "subscription_id": subscription_id,
                    **(
                        {
                            "confirmed_at_precision": payload[
                                "confirmed_at_precision"
                            ],
                            "confirmation_business_date": payload[
                                "confirmation_business_date"
                            ],
                            "confirmed_at": (
                                payload["confirmed_at"]
                                if payload["confirmed_at_precision"] == "EXACT"
                                else None
                            ),
                        }
                        if action == "CONFIRM"
                        else {}
                    ),
                },
            )
            refreshed = self._subscription_row(connection, subscription_id)
            result = self._subscription_data(connection, refreshed)
            connection.commit()
            return {"subscription": result, "idempotent_replay": False}
        finally:
            connection.close()

    def get(self, *, subscription_id: str) -> JsonDict:
        with self._connect() as connection:
            row = self._subscription_row(connection, subscription_id)
            return self._subscription_data(connection, row)

    def list(
        self,
        *,
        portfolio_id: str | None = None,
        account_id: str | None = None,
        weekly_plan_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[JsonDict]:
        query = self._subscription_query() + " WHERE 1=1"
        parameters: list[Any] = []
        if portfolio_id:
            query += " AND s.portfolio_id=?"
            parameters.append(portfolio_id)
        if account_id:
            query += " AND s.account_id=?"
            parameters.append(account_id)
        if weekly_plan_id:
            query += " AND s.weekly_plan_id=?"
            parameters.append(weekly_plan_id)
        if status:
            query += " AND s.status=?"
            parameters.append(status.strip().upper())
        query += " ORDER BY s.submitted_business_date DESC, s.created_at DESC LIMIT ?"
        parameters.append(limit)
        with self._connect() as connection:
            return [
                self._subscription_data(connection, row)
                for row in connection.execute(query, parameters).fetchall()
            ]

    def application_week(self, *, portfolio_id: str, account_id: str, week_start: date) -> JsonDict:
        """Attribute the latest state of each order to its local application week."""
        if week_start.weekday() != 0:
            raise LedgerError("INVALID_WEEK_START", "申请周须从星期一开始。")
        zone = ZoneInfo(self.settings.timezone)
        start = datetime.combine(week_start, time.min, tzinfo=zone)
        stop = start + timedelta(days=7)
        with self._connect() as connection:
            connection.execute("BEGIN")
            rows = connection.execute(
                self._subscription_query()
                + """
                WHERE s.portfolio_id=? AND s.account_id=? AND s.submitted_at>=? AND s.submitted_at<?
                ORDER BY s.submitted_at, s.id
                """,
                (portfolio_id, account_id, _iso(start), _iso(stop)),
            ).fetchall()
            items = [self._subscription_data(connection, row) for row in rows]
        fields = (
            "requested_amount",
            "pending_external_amount",
            "confirmed_unbooked_amount",
            "booked_amount",
            "budget_occupied",
            "cancelled_amount",
            "refunded_amount",
            "fee",
        )
        totals = {
            field: format(sum((Decimal(item[field]) for item in items), Decimal(0)), ".2f")
            for field in fields
        }
        return {
            "week_start": week_start.isoformat(),
            "week_end": (stop.date() - timedelta(days=1)).isoformat(),
            "items": items,
            "totals": totals,
        }

    def summary(
        self,
        *,
        portfolio_id: str,
        account_id: str,
        as_of_date: date,
    ) -> JsonDict:
        items = self.list(
            portfolio_id=portfolio_id,
            account_id=account_id,
            limit=500,
        )
        active = [
            item
            for item in items
            if Decimal(str(item["in_flight_amount"])) > 0
            or Decimal(str(item["confirmed_unbooked_amount"])) > 0
        ]
        counts: dict[str, int] = {}
        for item in items:
            counts[str(item["status"])] = counts.get(str(item["status"]), 0) + 1
        in_flight = sum(Decimal(str(item["in_flight_amount"])) for item in active)
        confirmed_unbooked = sum(
            Decimal(str(item["confirmed_unbooked_amount"])) for item in active
        )
        cross_week = sum(
            1
            for item in active
            if date.fromisoformat(str(item["submitted_business_date"]))
            < as_of_date - timedelta(days=6)
        )
        overdue = sum(1 for item in active if item["confirmation_overdue"])
        return {
            "counts": counts,
            "active_count": len(active),
            "in_flight_amount": f"{in_flight:.2f}",
            "confirmed_unbooked_amount": f"{confirmed_unbooked:.2f}",
            "cross_week_count": cross_week,
            "overdue_review_count": overdue,
            "items": active,
            "automatic_failure_inference": False,
        }

    def _external_transaction_context(
        self,
        connection: sqlite3.Connection,
        confirmation_id: str,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT c.id AS confirmation_id, c.subscription_id, c.kind,
                   c.reversed_by_confirmation_id,
                   c.confirmed_at_precision, c.confirmation_business_date,
                   c.nav_date, c.nav_micros, c.confirmed_shares_micros,
                   c.confirmed_amount_minor AS confirmation_net_minor,
                   c.fee_minor AS confirmation_fee_minor,
                   s.portfolio_id, s.account_id, s.weekly_plan_id, s.instrument_id,
                   s.requested_amount_minor, s.pending_amount_minor,
                   s.confirmed_amount_minor AS subscription_confirmed_minor,
                   s.fee_minor AS subscription_fee_minor,
                   s.refunded_amount_minor, s.cancelled_amount_minor,
                   s.currency AS subscription_currency, s.status AS subscription_status,
                   s.external_platform, a.currency AS account_currency,
                   i.code AS instrument_code, i.currency AS instrument_currency,
                   l.transaction_draft_id, l.transaction_id,
                   l.plan_linked_amount_minor, l.gross_amount_minor,
                   l.confirmed_amount_minor AS linked_confirmed_minor,
                   l.fee_minor AS linked_fee_minor,
                   l.revision_count AS link_revision_count,
                   t.reversed_by_transaction_id,
                   (
                       SELECT COUNT(*)
                       FROM external_subscription_confirmations active
                       WHERE active.subscription_id=c.subscription_id
                         AND active.kind='CONFIRMATION'
                         AND active.reversed_by_confirmation_id IS NULL
                   ) AS active_confirmation_count
            FROM external_subscription_confirmations c
            JOIN external_subscriptions s ON s.id=c.subscription_id
            JOIN accounts a ON a.id=s.account_id
            JOIN instruments i ON i.id=s.instrument_id
            LEFT JOIN subscription_confirmation_transaction_links l
              ON l.confirmation_id=c.id
            LEFT JOIN transactions t ON t.id=l.transaction_id
            WHERE c.id=?
            """,
            (confirmation_id,),
        ).fetchone()
        if (
            row is None
            or str(row["kind"]) != "CONFIRMATION"
            or row["reversed_by_confirmation_id"] is not None
        ):
            raise LedgerError(
                "CONFIRMATION_NOT_POSTABLE",
                "只有有效且未冲销的份额确认可以生成交易草稿。",
                http_status=409,
            )
        if (
            row["transaction_id"] is not None
            and row["reversed_by_transaction_id"] is None
        ):
            raise LedgerError(
                "CONFIRMATION_ALREADY_POSTED",
                "该份额确认已经生成正式交易; 不能重复记账。",
                http_status=409,
            )
        assert isinstance(row, sqlite3.Row)
        return row

    def _external_transaction_amounts(self, row: sqlite3.Row) -> JsonDict:
        currencies = {
            str(row["subscription_currency"]),
            str(row["account_currency"]),
            str(row["instrument_currency"]),
        }
        if len(currencies) != 1:
            raise LedgerError(
                "EXTERNAL_SUBSCRIPTION_CURRENCY_MISMATCH",
                "申购、账户和基金币种不一致; 不能自动生成交易记账草稿。",
                http_status=409,
                details={
                    "subscription_currency": str(row["subscription_currency"]),
                    "account_currency": str(row["account_currency"]),
                    "instrument_currency": str(row["instrument_currency"]),
                },
            )
        submitted = int(row["requested_amount_minor"])
        net = int(row["confirmation_net_minor"])
        fee = int(row["confirmation_fee_minor"])
        computed_gross = net + fee
        aggregate = (
            int(row["subscription_confirmed_minor"])
            + int(row["subscription_fee_minor"])
            + int(row["refunded_amount_minor"])
            + int(row["cancelled_amount_minor"])
            + int(row["pending_amount_minor"])
        )
        aggregate_difference = submitted - aggregate
        if abs(aggregate_difference) > GROSS_ROUNDING_TOLERANCE_MINOR:
            raise LedgerError(
                "EXTERNAL_SUBSCRIPTION_GROSS_AMOUNT_MISMATCH",
                "申购毛额与确认净额、手续费及剩余金额不一致; 拒绝自动记账。",
                http_status=409,
                details={
                    "submitted_gross_amount": _money(submitted),
                    "confirmed_amount": _money(net),
                    "fee": _money(fee),
                    "aggregate_difference": _money(aggregate_difference),
                    "allowed_difference": _money(GROSS_ROUNDING_TOLERANCE_MINOR),
                },
            )
        original_amount_is_attributable = (
            int(row["active_confirmation_count"]) == 1
            and int(row["pending_amount_minor"]) == 0
            and int(row["refunded_amount_minor"]) == 0
            and int(row["cancelled_amount_minor"]) == 0
        )
        gross = submitted if original_amount_is_attributable else computed_gross
        difference = gross - computed_gross
        if abs(difference) > GROSS_ROUNDING_TOLERANCE_MINOR:
            raise LedgerError(
                "EXTERNAL_SUBSCRIPTION_GROSS_AMOUNT_MISMATCH",
                "申购毛额不等于确认净额加手续费; 拒绝自动记账。",
                http_status=409,
                details={
                    "submitted_gross_amount": _money(submitted),
                    "confirmed_amount": _money(net),
                    "fee": _money(fee),
                    "computed_gross_amount": _money(computed_gross),
                    "difference": _money(difference),
                    "allowed_difference": _money(GROSS_ROUNDING_TOLERANCE_MINOR),
                },
            )
        return {
            "gross_minor": gross,
            "confirmed_minor": net,
            "fee_minor": fee,
            "difference_minor": difference,
            "currency": str(row["subscription_currency"]),
        }

    @staticmethod
    def _transaction_payload_from_row(row: sqlite3.Row) -> JsonDict:
        row_keys = set(row.keys())
        return transaction_draft_payload(
            portfolio_id=str(row["portfolio_id"]),
            account_id=str(row["account_id"]),
            instrument_id=str(row["instrument_id"]),
            side=str(row["side"]),
            trade_date=str(row["trade_date"]),
            amount_minor=int(row["amount_minor"]),
            nav_micros=int(row["nav_micros"]),
            shares_micros=int(row["shares_micros"]),
            platform=str(row["platform"]),
            note=row["note"],
            sell_proposal_id=(
                row["sell_proposal_id"] if "sell_proposal_id" in row_keys else None
            ),
        )

    @staticmethod
    def _expected_external_transaction_payload(
        row: sqlite3.Row,
        *,
        gross_minor: int,
    ) -> JsonDict:
        return transaction_draft_payload(
            portfolio_id=str(row["portfolio_id"]),
            account_id=str(row["account_id"]),
            instrument_id=str(row["instrument_id"]),
            side="BUY",
            trade_date=str(row["nav_date"]),
            amount_minor=gross_minor,
            nav_micros=int(row["nav_micros"]),
            shares_micros=int(row["confirmed_shares_micros"]),
            platform=str(row["external_platform"]),
            note=f"External subscription confirmation {row['confirmation_id']}",
            sell_proposal_id=None,
        )

    def create_transaction_draft(
        self,
        *,
        confirmation_id: str,
        idempotency_key: str,
        actor_ref: str = "hermes",
    ) -> JsonDict:
        with self._connect() as connection:
            confirmation = self._external_transaction_context(connection, confirmation_id)
            amounts = self._external_transaction_amounts(confirmation)
            gross_minor = int(amounts["gross_minor"])
            linked_minor = gross_minor if confirmation["weekly_plan_id"] else None
            if confirmation["transaction_draft_id"] is not None:
                existing = self._ledger.get_transaction_draft(
                    str(confirmation["transaction_draft_id"])
                )
                if str(existing["idempotency_key"]) != idempotency_key.strip():
                    raise LedgerError(
                        "CONFIRMATION_TRANSACTION_DRAFT_EXISTS",
                        "该份额确认已经绑定交易草稿; 请读取并按需修订原草稿。",
                        http_status=409,
                    )
                return {
                    "draft": existing,
                    "confirmation_token": None,
                    "reused": True,
                    "warnings": ["原交易草稿已存在; 不会创建第二份可提交草稿。"],
                    "confirmation_id": confirmation_id,
                    "gross_amount": _money(gross_minor),
                    "confirmed_amount": _money(int(amounts["confirmed_minor"])),
                    "fee": _money(int(amounts["fee_minor"])),
                    "plan_linked_amount": (
                        _money(linked_minor) if linked_minor is not None else None
                    ),
                    "business_effect": "DRAFT_ONLY_NO_HOLDING_CHANGE",
                }
            if confirmation["weekly_plan_id"] is not None:
                planned, executed, _ = self._plan_capacity(
                    connection,
                    plan_id=str(confirmation["weekly_plan_id"]),
                    instrument_id=str(confirmation["instrument_id"]),
                )
                if gross_minor > planned - executed:
                    raise LedgerError(
                        "SUBSCRIPTION_CONFIRMATION_EXCEEDS_PLAN_REMAINING",
                        "The confirmed cash amount exceeds the remaining frozen plan amount.",
                        http_status=409,
                        details={
                            "confirmed_cash_amount": _money(gross_minor),
                            "remaining_plan_amount": _money(max(planned - executed, 0)),
                        },
                    )
            draft_result = self._ledger.create_transaction_draft(
                portfolio_id=str(confirmation["portfolio_id"]),
                account_id=str(confirmation["account_id"]),
                instrument_code=str(confirmation["instrument_code"]),
                side="BUY",
                trade_date_value=str(confirmation["nav_date"]),
                amount=_money(gross_minor),
                nav=_decimal(int(confirmation["nav_micros"]), NAV_SCALE, 6),
                shares=_decimal(
                    int(confirmation["confirmed_shares_micros"]), SHARE_SCALE, 6
                ),
                platform=str(confirmation["external_platform"]),
                idempotency_key=idempotency_key,
                note=f"External subscription confirmation {confirmation_id}",
                nav_consistency_amount=_money(int(amounts["confirmed_minor"])),
                origin="EXTERNAL_SUBSCRIPTION",
                origin_reference_id=confirmation_id,
                actor_ref=actor_ref,
            )
            if (
                str(draft_result["draft"].get("origin")) != "EXTERNAL_SUBSCRIPTION"
                or str(draft_result["draft"].get("origin_reference_id")) != confirmation_id
            ):
                raise LedgerError(
                    "TRANSACTION_DRAFT_ORIGIN_MISMATCH",
                    "幂等键已被其他交易草稿占用; 不能绑定到该份额确认。",
                    http_status=409,
                )
        draft_id = str(draft_result["draft"]["id"])
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            bound = connection.execute(
                """
                INSERT INTO subscription_confirmation_transaction_links (
                    confirmation_id, transaction_draft_id, transaction_id,
                    plan_linked_amount_minor, gross_amount_minor,
                    confirmed_amount_minor, fee_minor, created_at, committed_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(confirmation_id) DO UPDATE SET
                    transaction_draft_id=excluded.transaction_draft_id,
                    plan_linked_amount_minor=excluded.plan_linked_amount_minor,
                    gross_amount_minor=excluded.gross_amount_minor,
                    confirmed_amount_minor=excluded.confirmed_amount_minor,
                    fee_minor=excluded.fee_minor
                WHERE transaction_id IS NULL AND transaction_draft_id=excluded.transaction_draft_id
                """,
                (
                    confirmation_id,
                    draft_id,
                    linked_minor,
                    gross_minor,
                    int(amounts["confirmed_minor"]),
                    int(amounts["fee_minor"]),
                    _iso(self._now()),
                ),
            )
            if bound.rowcount != 1:
                raise LedgerError(
                    "CONFIRMATION_TRANSACTION_DRAFT_EXISTS",
                    "已有其他草稿或入账记录关联该确认。",
                    http_status=409,
                )
            connection.commit()
        return {
            **draft_result,
            "confirmation_id": confirmation_id,
            "gross_amount": _money(gross_minor),
            "confirmed_amount": _money(int(amounts["confirmed_minor"])),
            "fee": _money(int(amounts["fee_minor"])),
            "gross_difference": _money(int(amounts["difference_minor"])),
            "plan_linked_amount": _money(linked_minor) if linked_minor is not None else None,
            "business_effect": "DRAFT_ONLY_NO_HOLDING_CHANGE",
        }

    def revise_transaction_draft(
        self,
        *,
        confirmation_id: str,
        draft_id: str,
        expected_payload_hash: str,
        expected_gross_amount: str,
        actor_ref: str = "hermes",
    ) -> JsonDict:
        """Atomically correct one uncommitted external-subscription BUY draft."""
        actor = actor_ref.strip()
        expected_hash = expected_payload_hash.strip()
        expected_gross_minor = _scaled(
            expected_gross_amount,
            MONEY_SCALE,
            "expected_gross_amount",
        )
        if not actor or not expected_hash or expected_gross_minor <= 0:
            raise LedgerError(
                "MISSING_REQUIRED_FIELD",
                "预期载荷摘要、毛额和修订操作人不能为空。",
            )
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            context = self._external_transaction_context(connection, confirmation_id)
            if str(context["transaction_draft_id"] or "") != draft_id:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "SUBSCRIPTION_TRANSACTION_DRAFT_MISMATCH",
                        "交易草稿与该份额确认不匹配。",
                        http_status=409,
                    ),
                )
            if context["transaction_id"] is not None:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "CONFIRMATION_ALREADY_POSTED",
                        "已经生成正式交易的份额确认不能修订交易草稿。",
                        http_status=409,
                    ),
                )
            draft = connection.execute(
                """
                SELECT * FROM transaction_drafts WHERE id=?
                """,
                (draft_id,),
            ).fetchone()
            if draft is None:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_NOT_FOUND",
                        "没有找到该交易草稿。",
                        http_status=404,
                    ),
                )
            if draft["committed_at"] is not None or str(draft["status"]) == "COMMITTED":
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_ALREADY_COMMITTED",
                        "已经成功提交的交易草稿不能修订。",
                        http_status=409,
                    ),
                )
            if str(draft["status"]) not in {"PENDING", "EXPIRED"}:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_NOT_REVISABLE",
                        f"交易草稿当前状态为 {draft['status']}; 不能修订。",
                        http_status=409,
                    ),
                )
            if (
                str(draft["action"]) != "TRADE"
                or str(draft["side"]) != "BUY"
                or str(draft["origin"]) != "EXTERNAL_SUBSCRIPTION"
                or str(draft["origin_reference_id"]) != confirmation_id
            ):
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_NOT_EXTERNAL_SUBSCRIPTION_TRANSACTION",
                        "只有该份额确认原先绑定的外部申购 BUY 草稿可以修订。",
                        http_status=409,
                    ),
                )
            current_hash = str(draft["request_hash"])
            if not hmac.compare_digest(current_hash, expected_hash):
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_PAYLOAD_HASH_MISMATCH",
                        "交易草稿已经变化; 请重新读取后再修订。",
                        http_status=409,
                    ),
                )
            current_payload = self._transaction_payload_from_row(draft)
            if transaction_draft_payload_hash(current_payload) != current_hash:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_PAYLOAD_CHANGED",
                        "交易草稿内容与保存的摘要不一致; 拒绝修订。",
                        http_status=409,
                    ),
                )
            amounts = self._external_transaction_amounts(context)
            gross_minor = int(amounts["gross_minor"])
            if expected_gross_minor != gross_minor:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "EXPECTED_GROSS_AMOUNT_MISMATCH",
                        "请求修订的毛额与申购及确认事实不一致。",
                        http_status=409,
                        details={
                            "expected_gross_amount": _money(expected_gross_minor),
                            "derived_gross_amount": _money(gross_minor),
                            "confirmed_amount": _money(int(amounts["confirmed_minor"])),
                            "fee": _money(int(amounts["fee_minor"])),
                        },
                    ),
                )
            desired_payload = self._expected_external_transaction_payload(
                context,
                gross_minor=gross_minor,
            )
            immutable_fields = set(desired_payload) - {"amount_minor"}
            mismatches = sorted(
                field
                for field in immutable_fields
                if current_payload.get(field) != desired_payload.get(field)
            )
            if mismatches:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "SUBSCRIPTION_TRANSACTION_DRAFT_IDENTITY_MISMATCH",
                        "原交易草稿除金额外的业务身份已经漂移; 拒绝自动修订。",
                        http_status=409,
                        details={"mismatched_fields": mismatches},
                    ),
                )
            new_hash = transaction_draft_payload_hash(desired_payload)
            if hmac.compare_digest(new_hash, current_hash):
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_REVISION_NO_CHANGES",
                        "交易草稿已经使用正确毛额; 无需修订。",
                        http_status=409,
                    ),
                )
            token = secrets.token_urlsafe(24)
            now = self._now()
            now_iso = _iso(now)
            expires_at = _iso(
                now + timedelta(minutes=self.settings.confirmation_ttl_minutes)
            )
            updated = connection.execute(
                """
                UPDATE transaction_drafts
                SET amount_minor=?, request_hash=?, confirmation_digest=?,
                    expires_at=?, status='PENDING', revised_at=?,
                    revision_count=revision_count + 1
                WHERE id=? AND action='TRADE' AND side='BUY'
                  AND origin='EXTERNAL_SUBSCRIPTION' AND origin_reference_id=?
                  AND committed_at IS NULL AND status IN ('PENDING','EXPIRED')
                  AND request_hash=? AND idempotency_key=?
                """,
                (
                    gross_minor,
                    new_hash,
                    _token_digest(token),
                    expires_at,
                    now_iso,
                    draft_id,
                    confirmation_id,
                    expected_hash,
                    str(draft["idempotency_key"]),
                ),
            )
            if updated.rowcount != 1:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_REVISION_CONFLICT",
                        "交易草稿已被其他请求提交或修订; 请重新读取状态。",
                        http_status=409,
                    ),
                )
            link_updated = connection.execute(
                """
                UPDATE subscription_confirmation_transaction_links
                SET plan_linked_amount_minor=?, gross_amount_minor=?,
                    confirmed_amount_minor=?, fee_minor=?, revised_at=?,
                    revision_count=revision_count + 1
                WHERE confirmation_id=? AND transaction_draft_id=?
                  AND transaction_id IS NULL
                """,
                (
                    gross_minor if context["weekly_plan_id"] else None,
                    gross_minor,
                    int(amounts["confirmed_minor"]),
                    int(amounts["fee_minor"]),
                    now_iso,
                    confirmation_id,
                    draft_id,
                ),
            )
            if link_updated.rowcount != 1:
                self._rollback_and_raise(
                    connection,
                    LedgerError(
                        "DRAFT_REVISION_CONFLICT",
                        "份额确认与交易草稿的绑定已经变化; 请重新读取状态。",
                        http_status=409,
                    ),
                )
            revision_count = int(draft["revision_count"]) + 1
            self._audit(
                connection,
                actor_type="AGENT",
                actor_ref=actor,
                action="EXTERNAL_SUBSCRIPTION_TRANSACTION_DRAFT_REVISED",
                entity_type="transaction_draft",
                entity_id=draft_id,
                details={
                    "confirmation_id": confirmation_id,
                    "subscription_id": str(context["subscription_id"]),
                    "idempotency_key": str(draft["idempotency_key"]),
                    "old_amount": _money(int(draft["amount_minor"])),
                    "gross_amount": _money(gross_minor),
                    "confirmed_amount": _money(int(amounts["confirmed_minor"])),
                    "fee": _money(int(amounts["fee_minor"])),
                    "revision_count": revision_count,
                    "expires_at": expires_at,
                },
                before_hash=current_hash,
                after_hash=new_hash,
            )
            connection.commit()
            revised = self._ledger.get_transaction_draft(draft_id)
            return {
                "draft": revised,
                "confirmation_token": token,
                "revised": True,
                "changed_fields": ["amount"],
                "confirmation_id": confirmation_id,
                "subscription_id": str(context["subscription_id"]),
                "gross_amount": _money(gross_minor),
                "confirmed_amount": _money(int(amounts["confirmed_minor"])),
                "fee": _money(int(amounts["fee_minor"])),
                "plan_linked_amount": _money(gross_minor) if context["weekly_plan_id"] else None,
                "business_facts_created": False,
                "warnings": [],
            }
        finally:
            connection.close()

    def commit_transaction_draft(
        self,
        *,
        confirmation_id: str,
        draft_id: str,
        confirmation_token: str,
        confirmed_by: str,
    ) -> JsonDict:
        with self._connect() as connection:
            context = self._external_transaction_context(connection, confirmation_id)
            if str(context["transaction_draft_id"] or "") != draft_id:
                raise LedgerError(
                    "SUBSCRIPTION_TRANSACTION_DRAFT_MISMATCH",
                    "交易草稿与该份额确认不匹配。",
                    http_status=409,
                )
            draft = connection.execute(
                "SELECT * FROM transaction_drafts WHERE id=?",
                (draft_id,),
            ).fetchone()
            if draft is None:
                raise LedgerError("DRAFT_NOT_FOUND", "没有找到该交易草稿。", http_status=404)
            amounts = self._external_transaction_amounts(context)
            gross_minor = int(amounts["gross_minor"])
            desired_payload = self._expected_external_transaction_payload(
                context,
                gross_minor=gross_minor,
            )
            current_payload = self._transaction_payload_from_row(draft)
            desired_hash = transaction_draft_payload_hash(desired_payload)
            current_hash = transaction_draft_payload_hash(current_payload)
            expected_linked = gross_minor if context["weekly_plan_id"] else None
            link_matches = (
                context["plan_linked_amount_minor"] == expected_linked
                and context["gross_amount_minor"] is not None
                and int(context["gross_amount_minor"]) == gross_minor
                and context["linked_confirmed_minor"] is not None
                and int(context["linked_confirmed_minor"])
                == int(amounts["confirmed_minor"])
                and context["linked_fee_minor"] is not None
                and int(context["linked_fee_minor"]) == int(amounts["fee_minor"])
            )
            draft_matches = (
                current_payload == desired_payload
                and current_hash == str(draft["request_hash"])
                and desired_hash == str(draft["request_hash"])
                and str(draft["origin"]) == "EXTERNAL_SUBSCRIPTION"
                and str(draft["origin_reference_id"]) == confirmation_id
            )
            if not draft_matches or not link_matches:
                raise LedgerError(
                    "EXTERNAL_SUBSCRIPTION_TRANSACTION_DRAFT_STALE",
                    "交易草稿尚未按申购毛额修正; 拒绝提交记账。",
                    http_status=409,
                    details={
                        "draft_amount": _money(int(draft["amount_minor"])),
                        "submitted_gross_amount": _money(gross_minor),
                        "confirmed_amount": _money(int(amounts["confirmed_minor"])),
                        "fee": _money(int(amounts["fee_minor"])),
                        "plan_linked_amount": (
                            _money(int(context["plan_linked_amount_minor"]))
                            if context["plan_linked_amount_minor"] is not None
                            else None
                        ),
                    },
                )
            plan_id = context["weekly_plan_id"]
            linked_amount = _money(gross_minor)
            if plan_id is not None:
                planned, executed, _ = self._plan_capacity(
                    connection,
                    plan_id=plan_id,
                    instrument_id=str(context["instrument_id"]),
                )
                if gross_minor > planned - executed:
                    raise LedgerError(
                        "SUBSCRIPTION_CONFIRMATION_EXCEEDS_PLAN_REMAINING",
                        "The frozen plan no longer has enough remaining cash capacity.",
                        http_status=409,
                    )
        transaction_result = self._ledger.commit_transaction_draft(
            draft_id=draft_id,
            confirmation_token=confirmation_token,
            confirmed_by=confirmed_by,
            allow_external_subscription=True,
        )
        transaction_id = str(transaction_result["transaction"]["id"])
        plan = None
        if plan_id is not None:
            try:
                plan = self._planning.link_transaction(
                    plan_id=plan_id,
                    transaction_id=transaction_id,
                    confirmed_by=confirmed_by,
                    linked_amount=linked_amount,
                )
            except LedgerError as exc:
                if exc.code != "PLAN_TRANSACTION_ALREADY_LINKED":
                    raise
                plan = self._planning.get(plan_id=plan_id)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE subscription_confirmation_transaction_links
                SET transaction_id=?, committed_at=? WHERE confirmation_id=?
                """,
                (transaction_id, _iso(self._now()), confirmation_id),
            )
            row = self._subscription_row(connection, str(context["subscription_id"]))
            subscription = self._subscription_data(connection, row)
            self._audit(
                connection,
                actor_type="USER",
                actor_ref=confirmed_by.strip(),
                action="EXTERNAL_SUBSCRIPTION_CONFIRMATION_POSTED",
                entity_type="external_subscription_confirmation",
                entity_id=confirmation_id,
                details={
                    "transaction_id": transaction_id,
                    "weekly_plan_id": plan_id,
                    "gross_amount": _money(gross_minor),
                    "confirmed_amount": _money(int(amounts["confirmed_minor"])),
                    "fee": _money(int(amounts["fee_minor"])),
                    "plan_linked_amount": linked_amount if plan_id else None,
                },
            )
            connection.commit()
        return {
            "subscription": subscription,
            "transaction": transaction_result["transaction"],
            "holding": transaction_result["holding"],
            "weekly_plan": plan,
            "trade_executed_by_system": False,
        }
