"""Codex daily HTTP gateway. Business rules and financial facts remain in Core."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sqlite3
import sys
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from croniter import croniter

Json = dict[str, Any]
# Named workflows only: no generic POST, trading, source switch or market refresh.
WORKFLOWS = {
    "manual-decision-draft": ("/v1/manual-decision-drafts", "draft", True),
    "manual-decision-confirm": ("/v1/manual-decisions/{id}/confirm", "confirm", False),
    "review-save": ("/v1/holding-review-observations", "draft", True),
    "review-capture": ("/v1/holding-review-captures", "draft", True),
    "review-handle": ("/v1/holding-review-tasks/{id}/handling", "draft", True),
    "thesis-draft": ("/v1/research-thesis-drafts", "draft", True),
    "thesis-confirm": ("/v1/research-thesis-drafts/{id}/confirm", "confirm", False),
    "thesis-observation": ("/v1/research-thesis-observations", "draft", True),
    "benchmark-draft": ("/v1/benchmark-mapping-drafts", "draft", True),
    "benchmark-confirm": ("/v1/benchmark-mapping-drafts/{id}/confirm", "confirm", False),
    "benchmark-run": ("/v1/benchmark-research-runs", "draft", True),
    "quota-observation": ("/v1/execution-quota-observations", "draft", False),
    "research-case-draft": ("/v1/research-case-drafts", "draft", True),
    "decision-journal": ("/v1/decision-journal", "draft", True),
    "evidence-archive": ("/v1/execution-evidence", "draft", False),
    "constraint-draft": ("/v1/execution-constraint-drafts", "draft", False),
    "constraint-commit": ("/v1/execution-constraint-drafts/{id}/commit", "confirm", False),
    "plan-draft": ("/v1/weekly-plans", "draft", True),
    "plan-freeze": ("/v1/weekly-plans/{id}/freeze", "confirm", False),
    "skip-draft": ("/v1/weekly-plans/{id}/skip-drafts", "draft", False),
    "skip-commit": ("/v1/weekly-plan-skip-drafts/{id}/commit", "confirm", False),
    "no-investment-draft": ("/v1/weekly-no-investment-drafts", "draft", True),
    "no-investment-commit": ("/v1/weekly-no-investment-drafts/{id}/commit", "confirm", False),
    "close-draft": ("/v1/weekly-plans/{id}/partial-close-drafts", "draft", True),
    "close-commit": ("/v1/weekly-plan-partial-close-drafts/{id}/commit", "confirm", False),
    "report-draft": ("/v1/weekly-plans/{id}/report-drafts", "draft", True),
    "report-commit": ("/v1/weekly-report-drafts/{id}/commit", "confirm", False),
    "purchase-draft": ("/v1/external-subscription-drafts", "draft", True),
    "shares-draft": ("/v1/external-subscriptions/{id}/confirmation-drafts", "draft", True),
    "purchase-commit": ("/v1/external-subscription-drafts/{id}/commit", "financial", False),
    "transaction-draft": (
        "/v1/external-subscription-confirmations/{id}/transaction-drafts",
        "draft",
        True,
    ),
    "transaction-commit": (
        "/v1/external-subscription-confirmations/{parent}/transaction-drafts/{id}/commit",
        "financial",
        False,
    ),
}


class AssistantError(Exception):
    """A safe, actionable client error without credentials or payload logging."""


class DailyClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8710",
        *,
        client: httpx.Client | None = None,
        journal: Path | None = None,
        portfolio_id: str | None = None,
        account_id: str | None = None,
    ) -> None:
        url = httpx.URL(base_url)
        if url.scheme != "http" or url.host not in {"127.0.0.1", "localhost", "::1"}:
            raise AssistantError("仅允许本机 Core HTTP 地址。")
        self.selection = (portfolio_id, account_id)
        if bool(portfolio_id) != bool(account_id):
            raise AssistantError("显式选择必须同时提供组合和账户。")
        self.http = client or httpx.Client(base_url=base_url, timeout=30, trust_env=False)
        self.journal = journal or Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / (
            "InvestorCore/http-request-journal.sqlite3"
        )

    def close(self) -> None:
        self.http.close()

    def get(self, path: str, **params: Any) -> Json:
        try:
            response = self.http.get(
                path, params={k: v for k, v in params.items() if v is not None}
            )
            response.raise_for_status()
            result: Json = response.json()
        except httpx.HTTPStatusError as exc:
            try:
                error = exc.response.json().get("error", {})
                details = error.get("details", {})
                names = [
                    x["name"]
                    for key in ("portfolio_candidates", "account_candidates")
                    for x in details.get(key, [])
                ]
                reason = error.get("code", "HTTP_ERROR")
            except (ValueError, TypeError, KeyError):
                names, reason = [], "INVALID_ERROR_RESPONSE"
            raise AssistantError(
                f"只读查询失败: HTTP {exc.response.status_code}; {reason}; "
                f"候选名称: {', '.join(names) or '无'}。先核对原因, 不自动写入修复。"
            ) from None
        except (httpx.HTTPError, ValueError) as exc:
            raise AssistantError(
                f"只读查询失败: {path.split('?')[0]} ({type(exc).__name__})"
            ) from None
        if result.get("ok") is False:
            raise AssistantError(f"Core 拒绝查询: {result.get('error', {}).get('code', 'UNKNOWN')}")
        data: Json = result.get("data", result)
        if "data" in result and isinstance(data, dict):
            data.setdefault("data_quality", result.get("meta", {}).get("data_quality", "UNKNOWN"))
            data.setdefault("warnings", result.get("warnings", []))
        return data  # Preserve Core warnings and exact display text.

    def inspect(self, kind: str, subject: str) -> Json:
        paths = {
            "manual-decision": "manual-decisions",
            "plan": "weekly-plans",
            "report": "weekly-reports",
            "report-draft": "weekly-report-drafts",
            "purchase": "external-subscriptions",
            "purchase-draft": "external-subscription-drafts",
            "transaction-draft": "transaction-drafts",
            "skip-draft": "weekly-plan-skip-drafts",
            "close-draft": "weekly-plan-partial-close-drafts",
            "no-investment-draft": "weekly-no-investment-drafts",
        }
        if kind not in paths or not subject:
            raise AssistantError("需要明确的对象种类和当前操作对象。")
        return self.get(f"/v1/{paths[kind]}/{quote(subject, safe='')}")

    def schema(self, operation: str) -> Json:
        if operation not in WORKFLOWS:
            raise AssistantError("未支持的业务操作。")
        import re

        spec = self.get("/openapi.json")
        target = re.sub(r"\{[^}]+\}", "{}", WORKFLOWS[operation][0])
        for path, verbs in spec["paths"].items():
            if re.sub(r"\{[^}]+\}", "{}", path) == target and "post" in verbs:
                ref = verbs["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"]
                return {
                    "operation": operation,
                    "schema": spec["components"]["schemas"][ref.split("/")[-1]],
                }
        raise AssistantError("当前 Core 未提供该流程, 请检查版本。")

    def context(self) -> Json:
        if self.selection[0]:
            portfolios = self.get("/v1/portfolios")["items"]
            accounts = self.get("/v1/accounts", portfolio_id=self.selection[0])["items"]
            ps = [p for p in portfolios if p["id"] == self.selection[0] and p["status"] == "ACTIVE"]
            ac = [
                a
                for a in accounts
                if a["id"] == self.selection[1]
                and a["status"] == "ACTIVE"
                and a["portfolio_id"] == self.selection[0]
            ]
            if len(ps) != 1 or len(ac) != 1:
                raise AssistantError("所选组合/账户无效, 不自动改选。")
            return {"portfolio": ps[0], "account": ac[0], "source": "EXPLICIT_READ_ONLY"}
        # Prefer the saved context; singleton resolution does not persist a default.
        return self.get("/v1/investment-context/resolve")

    def scope(self) -> Json:
        c = self.context()
        return {"portfolio_id": c["portfolio"]["id"], "account_id": c["account"]["id"]}

    def investment(self) -> Json:
        scope = self.scope()
        brief = self.get("/v1/portfolio-brief", **scope)
        workspace = self.get("/v1/investment-workspace", **scope, view="DAILY")
        research = self.get("/v1/portfolio-research-summary", **scope)
        dates = [
            {
                "code": p["holding"]["instrument_code"],
                "nav_date": (p.get("nav_snapshot") or {}).get("nav_date"),
                "nav_age_days": p.get("nav_age_days"),
                "data_quality": p["data_quality"],
            }
            for p in brief["valuation"]["positions"]
        ]
        return {
            "brief": brief,
            "nav_dates": dates,
            "research_summary": research,
            "workspace": workspace,
            "display_text": brief["display_text"]
            + "\n\n净值日期(不等于查询日期):\n"
            + "\n".join(
                f"- {p['code']}: {p['nav_date'] or '缺失'}; {p['data_quality']}" for p in dates
            )
            + "\n\n"
            + workspace["display_text"]
            + "\n\n"
            + research["display_text"],
        }

    def plan(
        self,
        budget: str,
        *,
        period_start: str | None = None,
        period_end: str | None = None,
        channel: str | None = None,
    ) -> Json:
        try:
            value = Decimal(budget)
            if not value.is_finite() or value <= 0 or value != value.quantize(Decimal("0.01")):
                raise ValueError
        except (InvalidOperation, ValueError):
            raise AssistantError("需要用户明确给出的正数预算, 最多两位小数。") from None
        return self.get(
            "/v1/weekly-plan-preview",
            **self.scope(),
            contribution_amount=str(value),
            period_start=period_start,
            period_end=period_end,
            channel=channel,
        )

    def week(
        self,
        application_week: str | None = None,
        *,
        budget: str | None = None,
        retained: str | None = None,
    ) -> Json:
        scope = self.scope()
        if application_week:
            response = self.get(
                "/v1/external-subscriptions", **scope, application_week=application_week
            )
            if response.get("week_start") != application_week or "totals" not in response:
                raise AssistantError("当前 Core 未返回指定申请周的统计。")
            totals = response["totals"]
            response["display_text"] = (
                f"{application_week} 申请周, 共 {len(response['items'])} 笔。"
                f"累计申请 {totals['requested_amount']}, 当前占用 {totals['budget_occupied']} 元。"
                f"平台待确认 {totals['pending_external_amount']}, 确认待入账 "
                f"{totals['confirmed_unbooked_amount']}, 已入账 {totals['booked_amount']} 元。"
            )
            if budget is not None or retained is not None:
                if budget is None or retained is None:
                    raise AssistantError("请同时提供该周预算和明确留存金额。")
                try:
                    values = [Decimal(budget), Decimal(retained)]
                    if not all(
                        v.is_finite() and v >= 0 and v == v.quantize(Decimal("0.01"))
                        for v in values
                    ):
                        raise ValueError
                except (ValueError, InvalidOperation):
                    raise AssistantError("周预算和留存须为非负金额并最多两位小数。") from None
                occupied = Decimal(totals["budget_occupied"])
                balance = values[0] - occupied - values[1]
                response["budget_reconciliation"] = {
                    "weekly_budget": format(values[0], ".2f"),
                    "retained": format(values[1], ".2f"),
                    "unallocated": format(balance, ".2f"),
                }
                response["display_text"] += (
                    f" 按明确周预算 {budget}、留存 {retained} 核算, 差额 {balance:.2f} 元。"
                )
            return response
        plans = self.get("/v1/weekly-plans", portfolio_id=scope["portfolio_id"], limit=500)["items"]
        history_may_be_truncated = len(plans) == 500
        plans = [p for p in plans if p["account_id"] == scope["account_id"]]
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        current = [p for p in plans if p["period_start"] <= today <= p["period_end"]]
        reports = self.get("/v1/weekly-reports", portfolio_id=scope["portfolio_id"], limit=500)
        drafts = {
            p["id"]: self.get("/v1/weekly-report-drafts", plan_id=p["id"])["items"] for p in plans
        }
        lines = [
            f"周计划状态(截至 {today})",
            "当前周期计划: "
            + ("、".join(p["status"] for p in current) if current else "尚无覆盖今日的计划"),
        ]
        if history_may_be_truncated:
            lines.append("WARNING: 历史列表达到查询上限, 未展示不等于不存在。")
        for p in plans:
            lines.append(f"- {p['period_start']}—{p['period_end']}: {p['status']}")
            for d in drafts[p["id"]]:
                lines.append(
                    f"  周报草稿: {d['status']}; {d['data_quality']}; 估值 {d['valuation_status']}"
                )
        lines.append("零投入仅说明本期执行金额为零, 不表示组合收益为零。本次查询未提交周报。")
        return {
            "current_plans": current,
            "plans": plans,
            "report_drafts": drafts,
            "reports": reports,
            "history_may_be_truncated": history_may_be_truncated,
            "display_text": "\n".join(lines),
        }

    def system(self, since: str | None = None) -> Json:
        health, ready = self.get("/health"), self.get("/ready")
        notifications = self.get("/v1/notification-status")
        scheduler = self.get("/v1/background-scheduler")
        now = datetime.now(UTC)
        start = datetime.combine(
            date.fromisoformat(since) if since else (now - timedelta(days=7)).date(),
            time(),
            ZoneInfo("Asia/Shanghai"),
        )
        if start > now or now - start > timedelta(days=31):
            raise AssistantError("调度审计范围须为过去 31 天内。")
        rows: list[Json] = []
        for policy in scheduler["policies"]:
            runs = self.get("/v1/automation-runs", job_name=policy["job_name"], limit=500)["items"]
            it = croniter(
                policy["schedule"],
                start.astimezone(ZoneInfo(policy["timezone"])) - timedelta(microseconds=1),
            )
            due = it.get_next(datetime)
            while due <= now:
                matches = [
                    r
                    for r in runs
                    if datetime.fromisoformat(r["scheduled_for"].replace("Z", "+00:00")) == due
                    and r["input"].get("portfolio_id") == policy["portfolio_id"]
                ]
                cutover = scheduler.get("cutover_at")
                coverage = "CURRENT_POLICY_RECONSTRUCTION"
                if cutover and due < datetime.fromisoformat(cutover.replace("Z", "+00:00")):
                    coverage = "BEFORE_SOURCE_CUTOVER_REVIEW_ONLY"
                if not policy["enabled"]:
                    coverage = "DISABLED_NOW_HISTORY_REQUIRES_REVIEW"
                rows.append(
                    {
                        "coverage": coverage,
                        "job_name": policy["job_name"],
                        "scheduled_for": due.isoformat(),
                        "policy_enabled_now": policy["enabled"],
                        "occurrence_count": len(matches),
                        "runs": matches,
                        "history_may_be_truncated": len(runs) == 500,
                    }
                )
                due = it.get_next(datetime)
        lines = [
            f"系统状态: {health.get('version')}; 就绪 {ready.get('status')}",
            f"调度来源: {scheduler['source']}; "
            f"心跳: {(scheduler['heartbeat'] or {}).get('received_at', '未收到')}",
            f"历史工作进程异常数: {len((scheduler['heartbeat'] or {}).get('failures', []))}",
            f"异常记录: {scheduler['anomalies'] or '无'}",
            "历史连接失败不等于当前仍离线; 以下按当前政策重建应执行时刻, 政策历史变更需另核。",
        ]
        for r in rows:
            states = ", ".join(
                f"{x['status']} / {x['input'].get('scheduler_source', '未知来源')} / "
                f"{(x.get('output') or {}).get('reason_code', x.get('error_code'))}"
                for x in r["runs"]
            )
            lines.append(
                f"- {r['job_name']} {r['scheduled_for']}: {states or '无记录'}; "
                f"记录数 {r['occurrence_count']}; {r['coverage']}"
            )
        lines.append("下一步: 缺失/失败先只读核对原因; 不自动补跑。通知投递未迁移。")
        lines.append(notifications["display_text"])
        market = self.get("/v1/market-data/status")
        if market.get("runs"):
            latest = market["runs"][0]
            lines.append(f"最近行情同步: {latest.get('completed_at')}; {latest.get('status')}")
            for item in latest.get("details", {}).get("items", []):
                snapshot = item.get("snapshot") or {}
                lines.append(
                    f"- {item.get('instrument_code')}: "
                    f"净值日期 {item.get('nav_date') or snapshot.get('nav_date') or '缺失'}; "
                    f"{snapshot.get('data_quality', 'UNKNOWN')}"
                )
        else:
            lines.append("行情同步记录缺失, 不能判定数据已更新。")
        return {
            "health": health,
            "ready": ready,
            "scheduler": scheduler,
            "occurrences": rows,
            "market_data": market,
            "display_text": "\n".join(lines),
        }

    def research(self, topic: str) -> Json:
        return self.get("/v1/research-diagnosis", **self.scope(), topic=topic)

    def update_research(self, scope: str, *, resume: bool = False) -> Json:
        """Persist intent before POST; uncertain response is recovered by original key."""
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.journal) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS research_requests (id TEXT PRIMARY KEY"
                ", scope TEXT NOT NULL, state TEXT NOT NULL)"
            )
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute(
                "SELECT id,scope FROM research_requests WHERE state='UNKNOWN' LIMIT 1"
            ).fetchone()
            if pending:
                key, original_scope = pending
            else:
                key, original_scope = str(uuid4()), scope
                db.execute("INSERT INTO research_requests VALUES (?,?,'UNKNOWN')", (key, scope))
            db.commit()
        if pending:
            response = self.http.get("/v1/research-updates/" + quote(key, safe=""))
            if response.status_code != 404:
                response.raise_for_status()
                result: Json = response.json()
                state = result["data"]["status"]
                if state not in {"RUNNING", "INTERRUPTED"}:
                    with sqlite3.connect(self.journal) as db:
                        db.execute(
                            "UPDATE research_requests SET state='RECEIVED' WHERE id=?", (key,)
                        )
                    return dict(result["data"])
                if not resume or state != "INTERRUPTED":
                    return dict(result["data"])
            elif not resume:
                raise AssistantError(
                    "原请求尚未查到,可能尚在途;明确恢复时仍使用原标识,不生成新请求。"
                )
        try:
            response = self.http.post(
                "/v1/research-updates",
                json=dict(scope=original_scope, idempotency_key=key, resume=resume),
                timeout=1100,
            )
            response.raise_for_status()
            result = response.json()
        except (httpx.HTTPError, ValueError):
            raise AssistantError(
                "研究更新响应未确认;保留原请求,下次先回读,禁止换标识重发。"
            ) from None
        active_key = result["data"].get("idempotency_key", key)
        if active_key != key:
            with sqlite3.connect(self.journal) as db:
                db.execute("UPDATE research_requests SET state='COALESCED' WHERE id=?", (key,))
                db.execute(
                    "INSERT OR IGNORE INTO research_requests VALUES (?,?,'UNKNOWN')",
                    (active_key, result["data"]["scope"]),
                )
            key = active_key
        if result["data"]["status"] not in {"RUNNING", "INTERRUPTED"}:
            with sqlite3.connect(self.journal) as db:
                db.execute("UPDATE research_requests SET state='RECEIVED' WHERE id=?", (key,))
        return dict(result["data"])

    def workflow(
        self,
        operation: str,
        payload: Json,
        *,
        subject: str = "",
        confirmation: str = "",
        parent: str = "",
    ) -> Json:
        if operation not in WORKFLOWS:
            raise AssistantError("未支持的业务操作。")
        path, level, needs_key = WORKFLOWS[operation]
        if "{id}" in path and (
            not subject
            or any(
                c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
                for c in subject
            )
        ):
            raise AssistantError("需要已读取并核对的业务对象。")
        if "{parent}" in path:
            if not parent or any(
                c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
                for c in parent
            ):
                raise AssistantError("需要对应的已确认份额记录。")
            path = path.replace("{parent}", quote(parent, safe=""))
        payload = dict(payload)
        if level == "draft":
            payload.setdefault("actor_ref", "codex")
        if level != "draft":
            expected = "确认记录" if level == "financial" else "确认"
            if (
                confirmation != expected
                or not payload.get("confirmation_token")
                or not payload.get("confirmed_by")
            ):
                raise AssistantError(f"须先展示具体内容并取得用户{expected}。")
        if needs_key and not payload.get("idempotency_key"):
            raise AssistantError("缺少当前业务意图的固定幂等标识, 禁止临时重试创建。")
        path = path.replace("{id}", quote(subject, safe=""))
        identity = {k: v for k, v in payload.items() if k != "confirmation_token"}
        key = hashlib.sha256(
            json.dumps([operation, subject, parent, identity], sort_keys=True).encode()
        ).hexdigest()
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.journal) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS requests (key TEXT PRIMARY KEY, state TEXT NOT NULL)"
            )
            try:
                db.execute("INSERT INTO requests VALUES (?, 'UNKNOWN')", (key,))
                # Persist before dispatch; concurrent/restarted clients cannot resend.
                db.commit()
            except sqlite3.IntegrityError:
                raise AssistantError(
                    "该请求已发送或结果不明。先查询 Core 的原草稿/事实, 禁止盲目重发。"
                ) from None
        try:
            response = self.http.post(path, json=payload)
            response.raise_for_status()
            result: Json = response.json()
        except (httpx.HTTPError, ValueError):
            raise AssistantError(
                "写入结果未确认。已停止重试; 保留原业务标识, 只读核对 Core 后处理。"
            ) from None
        with sqlite3.connect(self.journal) as db:
            db.execute("UPDATE requests SET state='RECEIVED' WHERE key=?", (key,))
        return result


def personal_packet_path(requested: Path | bool) -> Path:
    """Resolve an explicitly requested read-only brief without contacting Core."""
    if isinstance(requested, Path):
        return requested
    configured = os.environ.get("VALUE_DCA_PERSONAL_PACKET")
    if configured:
        path = Path(configured).expanduser()
        if not path.is_file():
            raise ValueError("Configured VALUE_DCA_PERSONAL_PACKET does not exist")
        return path
    cwd = Path.cwd()
    for folder in (cwd, *cwd.parents):
        if (folder / "docs" / "LAUNCH_CHECKLIST.md").is_file():
            path = folder / ".recovery" / "personal" / "daily.json"
            if path.is_file():
                return path
            break
    raise ValueError("No private packet in the project; configure VALUE_DCA_PERSONAL_PACKET")


def main() -> None:
    # Native Windows pipes can default to GBK, which cannot encode all research text.
    # Keep the console's own encoding, but make redirected output lossless UTF-8.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-url", default="http://127.0.0.1:8710")
    parser.add_argument("--portfolio")
    parser.add_argument("--account")
    parser.add_argument("--json", action="store_true", help="Agent internal structured output")
    sub = parser.add_subparsers(dest="command", required=True)
    brief = sub.add_parser("research-brief", help="Fetch public prices and build a research brief")
    brief.add_argument(
        "--personal", type=Path, nargs="?", const=True, metavar="PACKET",
        help="Read the project private packet, or an explicit packet path, without Core",
    )
    brief.add_argument("--seed-shadow-store", action="store_true",
                       help="Import an existing S03 journal into an empty configured store")
    brief.add_argument("--previous", type=Path, help="Compare with a saved personal brief")
    brief.add_argument("--batch-only", action="store_true")
    brief.add_argument("--details", action="store_true", help="Show the full personal brief")
    brief.add_argument("--question", help="Answer a daily investment, budget, order or review")
    recording = brief.add_mutually_exclusive_group()
    recording.add_argument("--record-advice", type=Path, metavar="PROPOSAL",
                       help="Save a prospective personal recommendation and its alternatives")
    recording.add_argument("--track-advice", type=Path, metavar="EVIDENCE",
                           help="Link a sourced user decision or original external order to advice")
    brief.add_argument("--quotes", type=Path, help="Replay quotes from a captured personal brief")
    brief.add_argument("--start", type=date.fromisoformat)
    brief.add_argument("--end", type=date.fromisoformat,
                       default=datetime.now(ZoneInfo("Asia/Shanghai")).date())
    brief.add_argument("--fund", action="append", default=[])
    brief.add_argument("--compare-to", help="Explicit holding for a discovery comparison")
    brief.add_argument("--collect-product-pages", type=Path,
                       help="Collect official product pages into a private directory; no Core")
    brief.add_argument("--disclosure-text", action="append", type=Path, default=[],
                       help="Compare two page-numbered 002340 web text excerpts; offline")
    brief.add_argument("--disclosure-manifest", type=Path,
                       help="Compare verified externally supplied PDFs; offline")
    brief.add_argument("--disclosure-code", choices=["022463", "000032", "040046"],
                       help="Fund in a multi-fund externally supplied PDF manifest")
    brief.add_argument("--with-market", action="store_true",
                       help="Add dated public market observation to the disclosure study")
    brief.add_argument("--research-state-dir", type=Path,
                       help="Save private disclosure baseline and compare changes")
    brief.add_argument("--weekly-packet", type=Path,
                       help="Analyze a source-bound weekly packet alongside its disclosure")
    brief.add_argument("--market-only", action="store_true",
                       help="Skip local Core; fund arguments are a watchlist, not holdings")
    exits = sub.add_parser("exit-replay", help="001532 只读历史退出模拟")
    exits.add_argument("--start", required=True, type=date.fromisoformat)
    exits.add_argument("--end", required=True, type=date.fromisoformat)
    exits.add_argument("--reference", type=date.fromisoformat, help="额外对照的退出净值日")
    exits.add_argument("--capital", default="10000")
    exits.add_argument("--arm", default="0.20")
    exits.add_argument("--trail", default="0.10")
    exits.add_argument("--retain", default="0.60")
    exits.add_argument("--fee", default="0")
    evidence = exits.add_mutually_exclusive_group()
    evidence.add_argument("--snapshot", type=Path, help="离线读取原始资料")
    evidence.add_argument("--capture", type=Path, help="另存公开资料, 不覆盖已有文件")
    observation = sub.add_parser("market-observation", help="Read source-bound market evidence")
    observation.add_argument("packet", type=Path)
    validation = sub.add_parser("peer-validation", help="Read archived comparison validation")
    validation.add_argument("--anchor", required=True)
    validation.add_argument("--cohort")
    validation.add_argument("--as-of")
    validation.add_argument("--details", action="store_true")
    peers = sub.add_parser("peers", help="Read archived same-theme peer research")
    peers.add_argument("--anchor", required=True)
    peers.add_argument("--code")
    peers.add_argument("--cohort")
    peers.add_argument("--as-of")
    peers.add_argument("--details", action="store_true")
    sub.add_parser("research-update-check")
    sub.add_parser("research-update-last")
    refresh = sub.add_parser("research-update")
    refresh.add_argument("--scope", choices=["ALL", "022463", "003096"], default="ALL")
    refresh.add_argument("--resume", action="store_true")
    sub.add_parser("investment")
    sub.add_parser("context")
    week = sub.add_parser("week")
    week.add_argument("--budget")
    week.add_argument("--retained")
    week.add_argument("--application-week", help="按周一日期查看该周申请及后续确认")
    decision = sub.add_parser("decision-review", aliases=["查看人工决定复盘"])
    decision.add_argument("--plan")
    plan = sub.add_parser("plan")
    plan.add_argument("--budget", required=True)
    plan.add_argument("--period-start")
    plan.add_argument("--period-end")
    plan.add_argument("--channel")
    sub.add_parser("system").add_argument("--since")
    medical = sub.add_parser("medical-shadow", aliases=["查看医疗影子研究"])
    medical.add_argument("--details", action="store_true")
    sub.add_parser("benchmark").add_argument("--code", required=True)
    sub.add_parser("case").add_argument("--code", required=True)
    sub.add_parser("thesis").add_argument("--code", required=True)
    sub.add_parser("risk-coverage")
    coverage = sub.add_parser("portfolio-research")
    coverage.add_argument("--code")
    coverage.add_argument("--details", action="store_true")
    sub.add_parser("review")
    delta = sub.add_parser("holdings-review")
    delta.add_argument("--details", action="store_true")
    delta.add_argument("--code")
    delta.add_argument(
        "--status", choices=["UNCHANGED", "NEW", "RESOLVED", "CHANGED", "REGRESSED", "STALE"]
    )
    sub.add_parser("holdings-research-current").add_argument("--details", action="store_true")
    sub.add_parser("review-baseline-preview")
    sub.add_parser("review-history")
    sub.add_parser("notifications")
    sub.add_parser("research").add_argument("--topic", default="医疗")
    inspect = sub.add_parser("inspect")
    inspect.add_argument("kind")
    inspect.add_argument("subject")
    sub.add_parser("schema").add_argument("operation", choices=sorted(WORKFLOWS))
    flow = sub.add_parser("workflow")
    flow.add_argument("operation", choices=sorted(WORKFLOWS))
    flow.add_argument("--subject", default="")
    flow.add_argument("--confirmation", default="")
    flow.add_argument("--parent", default="")
    args = parser.parse_args()
    if args.command == "research-brief" and args.seed_shadow_store and (
        (args.question or "").strip().rstrip("?\uff1f") != "本周影子投资表现怎么样"
    ):
        parser.error("初始化仅限本周影子投资表现查询")
    result: Any
    if args.command == "exit-replay":
        from investor_core.exit_replay import collect, history, render, replay
        from investor_core.personal_brief import load
        from investor_core.research_brief import PublicResearch

        try:
            evidence_packet = load(args.snapshot) if args.snapshot else collect(PublicResearch())
            result = replay(
                history(evidence_packet, args.start, args.end),
                capital=Decimal(args.capital), arm=Decimal(args.arm), trail=Decimal(args.trail),
                retain=Decimal(args.retain), fee=Decimal(args.fee), reference=args.reference,
            )
            result["sources"] = [evidence_packet[k]["source"] for k in ("nav", "div")]
            if args.capture:
                with args.capture.open("x", encoding="utf-8") as output:
                    json.dump(evidence_packet, output, ensure_ascii=False)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError,
                httpx.HTTPError) as exc:
            parser.exit(2, f"退出回放资料或参数无效: {exc}\n")
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else render(result))
        return
    if args.command == "research-brief" and args.compare_to and not (
        args.personal and args.fund and args.question
        and args.question.startswith(("有什么值得关注", "发现机会", "发现风险"))
    ):
        parser.error("--compare-to needs a personal discovery question and --fund")
    if args.command == "research-brief" and args.question:
        from investor_core.satellite_daily import QUESTION
        from investor_core.satellite_daily import brief as satellite_brief
        from investor_core.satellite_journal import DAILY, WEEK
        from investor_core.shadow_daily import QUESTIONS, respond

        query = args.question.strip().rstrip("?\uff1f").replace("\uff0c", ",")
        if query in QUESTIONS or query.replace("、", ",") in {
            DAILY, WEEK.replace("、", ","), "本周影子复盘"
        }:
            if (
                args.previous
                or args.start
                or args.fund
                or args.batch_only
                or args.record_advice
                or args.track_advice
                or args.collect_product_pages
                or args.weekly_packet
            ):
                parser.error("S03 automatically resumes its own shadow account")
            try:
                result = respond(
                    args.research_state_dir,
                    args.end,
                    args.quotes,
                    personal_packet_path(args.personal) if args.personal else None,
                    DAILY if query.replace("、", ",") == DAILY else query,
                    args.seed_shadow_store,
                )
            except sqlite3.Error:
                parser.exit(2, "研究存储不可用, 未重开账户\n")
            except (
                ValueError,
                KeyError,
                TypeError,
                OSError,
                ArithmeticError,
                httpx.HTTPError,
            ) as exc:
                parser.exit(2, f"S03: {exc}\n")
            print(
                json.dumps(result, ensure_ascii=False, indent=2)
                if args.json
                else result["display_text"]
            )
            return

        if query == QUESTION:
            if (
                args.fund
                or args.record_advice
                or args.track_advice
                or args.batch_only
                or args.collect_product_pages
                or args.weekly_packet
                or args.start
            ):
                parser.error("Market discovery uses fixed windows and no directed orders or funds")
            try:
                result = satellite_brief(
                    args.end,
                    args.research_state_dir or Path(".recovery/s02"),
                    args.quotes,
                    personal_packet_path(args.personal) if args.personal else None,
                    args.previous,
                )
            except (ValueError, KeyError, TypeError, OSError, ArithmeticError) as exc:
                parser.exit(2, f"Invalid market evidence: {exc}\n")
            print(
                json.dumps(result, ensure_ascii=False, indent=2)
                if args.json
                else result["display_text"]
            )
            return

        from investor_core.exit_monitor import daily, question_index

        index = question_index(args.question)
        if index is not None:
            if (args.record_advice or args.track_advice or args.batch_only or args.fund
                    or args.weekly_packet or args.collect_product_pages):
                parser.error("Exit research is read-only and uses its own evidence")
            try:
                result = daily(index, args.end, args.start,
                               personal_packet_path(args.personal) if args.personal else None,
                               args.quotes, args.previous)
            except (OSError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
                parser.exit(2, f"Invalid exit evidence: {exc}\n")
            print(json.dumps(result, ensure_ascii=False, indent=2)
                  if args.json else result["display_text"])
            return
    if args.command == "research-brief" and args.personal:
        from investor_core.personal_brief import run

        try:
            packet = personal_packet_path(args.personal)
            from investor_core.personal_brief import load

            question = args.question or ""
            auto_scan = not args.fund and load(packet).get("discovery") and question.startswith(
                ("今天有什么值得关注", "有没有我没提过", "有什么值得关注", "发现机会", "发现风险")
            )
            if args.record_advice or args.track_advice:
                from investor_core.personal_advice import record_advice
                from investor_core.personal_execution import track_advice

                if args.quotes or args.previous or args.batch_only or args.details or args.question:
                    parser.error("Archive evidence separately from a query")
                result = (record_advice(packet, args.record_advice) if args.record_advice
                          else track_advice(packet, args.track_advice))
            elif auto_scan:
                from investor_core.personal_opportunity import scan

                if args.batch_only or args.start:
                    parser.error("Discovery uses the configured comparison interval")
                result = scan(packet, args.end, args.quotes, args.previous)
            elif args.question and args.question.startswith(("候选对比", "换一个基金会怎样")):
                from investor_core.personal_scenarios import compare_pool

                if args.batch_only or args.quotes or args.fund or args.start:
                    parser.error("Monthly study uses only its fixed return panel")
                panel_path = load(packet).get("monthly_study")
                if not panel_path:
                    parser.error("缺少含分红月收益及假设组合, 暂不比较候选。")
                result = compare_pool(packet.parent / panel_path, args.end, args.previous)
            elif args.question and args.question.startswith(
                ("有什么值得关注", "发现机会", "发现风险",
                 "现在需要复盘什么", "哪些建议到期", "这次复盘改变")
            ):
                from investor_core.personal_discovery import discover
                from investor_core.personal_execution import due_reviews

                if args.batch_only:
                    parser.error("Discovery and review are not a batch valuation")
                if args.question.startswith(("现在需要复盘什么", "哪些建议到期","这次复盘改变")):
                    result = due_reviews(packet, args.end, args.quotes)
                    if question.startswith("这次复盘改变"):
                        assessed = [r for r in result["review_agenda"]
                                    if r["status"] != "未到期" and r["reassessment"]]
                        if assessed:
                            last = max(assessed, key=lambda r: r["review_on"])
                            review = last["reassessment"]
                            result["display_text"] = "\n".join([
                                review.get("next") or last["reconsider_if"],
                                review["conclusion"], review["finding"], review["source"],
                                "实际执行差额与假设差额见到期复盘。未改变策略或提交交易。",
                            ])
                else:
                    result = discover(
                        packet, args.end, args.start, args.fund, args.quotes, args.previous,
                        args.compare_to,
                    )
            else:
                result = run(packet, args.end, args.quotes, args.batch_only, args.previous)
                if args.question or (
                    not args.details and not args.batch_only and result.get("advice_execution")
                ):
                    from investor_core.personal_daily import answer

                    if args.batch_only:
                        parser.error("--question requires the full personal brief")
                    client = DailyClient(args.core_url, portfolio_id=args.portfolio,
                                         account_id=args.account)
                    try:
                        screen = None
                        if (question.startswith(("这周有什么", "看一下这周", "看看我的投资",
                                                 "本周我还能","本周怎么投", "本周完整投资建议"))
                                and load(packet).get("discovery")
                                and (not args.quotes or "screen" in load(args.quotes))):
                            from investor_core.personal_opportunity import scan

                            try:
                                screen = scan(packet, args.end, args.quotes, None)
                            except (OSError, KeyError, ValueError, ArithmeticError) as exc:
                                result["screen_gap"] = str(exc)
                        result = answer(packet, result, client, question or "看看我的投资", screen)
                        if screen:
                            from investor_core.personal_weekly import integrate

                            integrate(result, screen)
                        elif "screen_gap" in result:
                            result["display_text"] = (
                                "公开比较缺项, 仅回读账户证据。\n" + result["display_text"]
                            )
                    finally:
                        client.close()
                elif args.details and not args.batch_only:
                    result["display_text"] = result["full_text"]
        except (OSError, ValueError, KeyError, ArithmeticError, TypeError) as exc:
            parser.exit(2, f"Invalid personal evidence: {exc}\n")
        print(
            json.dumps(result, ensure_ascii=False, indent=2)
            if args.json else result["display_text"]
        )
        return
    if args.command == "research-brief" and any(
        (args.details, args.record_advice, args.track_advice, args.question)
    ):
        parser.error("Personal advice options require --personal")
    if args.command == "research-brief":
        from investor_core.research_brief import PublicResearch, default_start, render

        if args.disclosure_code and not args.disclosure_manifest:
            parser.exit(2, "--disclosure-code requires --disclosure-manifest.\n")
        if args.weekly_packet and (not args.disclosure_manifest or not args.research_state_dir):
            parser.exit(2, "--weekly-packet requires a manifest and research state.\n")
        if args.disclosure_text or args.disclosure_manifest:
            from investor_core.fund_report_text import compare, parse
            from investor_core.fund_report_text import render as render_disclosure

            if args.disclosure_text and args.disclosure_manifest:
                parser.exit(2, "Choose PDF manifest or text excerpts, not both.\n")
            if args.disclosure_code:
                from investor_core.fund_pdf_bundle import parse_bundle, render_bundle

                try:
                    reports = parse_bundle(args.disclosure_manifest, args.disclosure_code)
                except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                    parser.exit(2, f"Invalid supplied reports: {exc}\n")
                result = {"reports": reports, "display_text": render_bundle(reports)}
                if args.research_state_dir:
                    from investor_core.research_state import (
                        format_result,
                        make_snapshot,
                        save_and_compare,
                    )

                    lines = result["display_text"].splitlines()
                    judgment = next((line for line in lines if line.startswith("判断:")),
                                    "未生成判断")
                    follow_up = "\n".join(line for line in lines
                                          if line.startswith("改变判断的证据:"))
                    snapshot = make_snapshot(args.disclosure_code, reports, judgment, follow_up)
                    result["research_state"] = save_and_compare(args.research_state_dir, snapshot)
                    state_text = format_result(result["research_state"])
                    result["display_text"] += "\n研究基线: " + state_text
                if args.weekly_packet:
                    from investor_core.weekly_fund_study import study

                    try:
                        weekly = study(args.weekly_packet, args.research_state_dir,
                                       expected_code=args.disclosure_code)
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        parser.exit(2, f"Invalid weekly observation: {exc}\n")
                    result["weekly_study"] = weekly
                    result["display_text"] += "\n\n" + weekly["display_text"]
                if args.with_market:
                    try:
                        result["market_observation"] = PublicResearch().run(
                            args.start or default_start(args.end), args.end, [args.disclosure_code])
                    except (OSError, ValueError) as exc:
                        result["market_observation"] = {"status": "UNAVAILABLE",
                                                        "error": type(exc).__name__}
                    market_result = result["market_observation"]
                    result["display_text"] += "\n\n近期行情观察 (独立数据日期):\n" + (
                        "行情不可用; 仍保留定期报告研究。"
                        if market_result.get("status") == "UNAVAILABLE" else render(market_result))
                print(json.dumps(result, ensure_ascii=False, indent=2) if args.json
                      else result["display_text"])
                return
            if args.disclosure_text and len(args.disclosure_text) != 2:
                parser.exit(2, "Provide exactly two --disclosure-text paths, older first.\n")
            try:
                if args.disclosure_manifest:
                    from investor_core.fund_pdf import parse_manifest

                    older, newer = parse_manifest(args.disclosure_manifest)
                else:
                    older, newer = (parse(path) for path in args.disclosure_text)
                result = {"previous": older, "current": newer, "analysis": compare(older, newer)}
            except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                parser.exit(2, f"Invalid disclosure excerpts: {exc}\n")
            if args.research_state_dir:
                from investor_core.research_state import (
                    format_result,
                    make_snapshot,
                    save_and_compare,
                )

                snapshot = make_snapshot(newer["identity"], [older, newer],
                                         result["analysis"]["judgment"],
                                         result["analysis"]["follow_up"],
                                         parser_version="002340-section-5.3.1-v2")
                result["research_state"] = save_and_compare(args.research_state_dir, snapshot)
            if args.with_market:
                try:
                    market = PublicResearch().run(args.start or default_start(args.end), args.end,
                                                  [newer["identity"]])
                    result["market_observation"] = market
                except (OSError, ValueError) as exc:
                    result["market_observation"] = {"status": "UNAVAILABLE",
                                                    "error": type(exc).__name__}
            if args.weekly_packet:
                from investor_core.weekly_fund_study import study

                try:
                    weekly = study(args.weekly_packet, args.research_state_dir,
                                   expected_code=newer["identity"])
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    parser.exit(2, f"Invalid weekly observation: {exc}\n")
                result["weekly_study"] = weekly
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                output = render_disclosure(older, newer, result["analysis"])
                if args.research_state_dir:
                    output += "\n研究基线: " + format_result(result["research_state"])
                if args.weekly_packet:
                    output += "\n\n" + result["weekly_study"]["display_text"]
                if args.with_market:
                    market_result = result["market_observation"]
                    output += "\n\n近期行情观察 (独立数据日期):\n"
                    output += ("行情不可用; 仍保留定期报告研究。"
                               if market_result.get("status") == "UNAVAILABLE"
                               else render(market_result))
                print(output)
            return

        if args.collect_product_pages:
            from investor_core.fund_documents import collect_product

            try:
                result = [collect_product(code, args.collect_product_pages) for code in args.fund]
            except (ValueError, OSError) as exc:
                parser.exit(2, f"Product collection failed: {exc}\n")
            if not result:
                parser.exit(2, "Provide at least one --fund.\n")
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if all(item["status"] == "REFRESH_FAILED" for item in result):
                parser.exit(1)
            return

        portfolio = None
        core_error = None
        funds = list(args.fund)
        if not args.market_only:
            core = DailyClient(args.core_url, portfolio_id=args.portfolio, account_id=args.account)
            try:
                portfolio = core.get("/v1/portfolio-brief", **core.scope())
                funds.extend(position["holding"]["instrument_code"]
                             for position in portfolio["valuation"]["positions"])
            except (AssistantError, KeyError, TypeError) as exc:
                core_error = type(exc).__name__
            finally:
                core.close()
        try:
            result = PublicResearch().run(args.start or default_start(args.end), args.end, funds)
        except (ValueError, OSError) as exc:
            parser.exit(2, f"Research request failed: {exc}\n")
        result["portfolio"] = portfolio
        result["core_error"] = core_error
        result["display_text"] = render(result)
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json
              else result["display_text"])
        return
    if args.command == "market-observation":
        from investor_core.market_observation import load_report

        try:
            report = load_report(args.packet)
        except (OSError, ValueError) as exc:
            parser.exit(2, f"Invalid observation packet: {exc}\n")
        print(report.model_dump_json(indent=2) if args.json else report.display_text)
        return
    client = DailyClient(args.core_url, portfolio_id=args.portfolio, account_id=args.account)
    try:
        if args.command in {"decision-review", "查看人工决定复盘"}:
            result = client.get("/v1/manual-decisions", **client.scope(), plan_id=args.plan)
        elif args.command in {"medical-shadow", "查看医疗影子研究"}:
            result = client.get(
                "/v1/medical-shadow-research",
                view="DETAIL" if args.details else "SUMMARY",
            )
        elif args.command == "research-update-check":
            result = client.get("/v1/research-update-check")
        elif args.command == "research-update-last":
            result = client.get("/v1/research-updates/latest")
        elif args.command == "research-update":
            result = client.update_research(args.scope, resume=args.resume)
        elif args.command == "peer-validation":
            result = client.get(
                "/v1/peer-comparison-validation",
                anchor_code=args.anchor,
                cohort_key=args.cohort,
                as_of=args.as_of,
                view="DETAIL" if args.details else "SUMMARY",
            )
        elif args.command == "peers":
            result = client.get(
                "/v1/peer-research",
                anchor_code=args.anchor,
                instrument_code=args.code,
                cohort_key=args.cohort,
                as_of=args.as_of,
                view="DETAIL" if args.details else "SUMMARY",
            )
        elif args.command == "plan":
            result = client.plan(
                args.budget,
                period_start=args.period_start,
                period_end=args.period_end,
                channel=args.channel,
            )
        elif args.command == "system":
            result = client.system(args.since)
        elif args.command == "benchmark":
            result = client.get(
                "/v1/benchmark-research",
                portfolio_id=client.scope()["portfolio_id"],
                instrument_code=args.code,
            )
        elif args.command == "week":
            if (args.budget or args.retained) and not args.application_week:
                parser.error("预算和留存需配合 --application-week 使用。")
            result = client.week(args.application_week, budget=args.budget, retained=args.retained)
        elif args.command == "thesis":
            result = client.get(
                "/v1/research-thesis",
                portfolio_id=client.scope()["portfolio_id"],
                instrument_code=args.code,
            )
        elif args.command == "case":
            result = client.get(
                "/v1/research-case",
                portfolio_id=client.scope()["portfolio_id"],
                instrument_code=args.code,
            )
        elif args.command == "holdings-review":
            result = client.get(
                "/v1/holding-review-delta",
                view="DETAIL" if args.details else "SUMMARY",
                instrument_code=args.code,
                status=args.status,
                **client.scope(),
            )
        elif args.command == "holdings-research-current":
            result = client.get(
                "/v1/holding-review", view="DETAIL" if args.details else "SUMMARY", **client.scope()
            )
        elif args.command == "review-baseline-preview":
            result = client.get("/v1/holding-review-baseline-preview", **client.scope())
        elif args.command == "review-history":
            result = client.get("/v1/holding-review-history", **client.scope())
        elif args.command == "portfolio-research":
            result = client.get(
                "/v1/portfolio-research-coverage",
                instrument_code=args.code,
                view="DETAIL" if args.details else "SUMMARY",
                **client.scope(),
            )
        elif args.command == "review":
            result = client.get("/v1/portfolio-research-summary", **client.scope())
        elif args.command == "notifications":
            result = client.get("/v1/notification-status")
        elif args.command == "risk-coverage":
            result = client.get("/v1/risk-coverage", **client.scope())
        elif args.command == "research":
            result = client.research(args.topic)
        elif args.command == "inspect":
            result = client.inspect(args.kind, args.subject)
        elif args.command == "schema":
            result = client.schema(args.operation)
        elif args.command == "workflow":
            result = client.workflow(
                args.operation,
                json.load(sys.stdin),
                subject=args.subject,
                confirmation=args.confirmation,
                parent=args.parent,
            )
        else:
            result = getattr(client, args.command)()
        if args.json or args.command in {"context", "workflow", "inspect", "schema"}:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(result["display_text"])
    except (AssistantError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from None
    finally:
        client.close()


if __name__ == "__main__":
    # Keep AssistantError identical to the class used by the personal adapters.
    from investor_core.daily_client import main as entrypoint

    entrypoint()
