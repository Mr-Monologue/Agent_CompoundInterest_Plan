"""Daily questions join the dated private evidence with a read-only Core check."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from investor_core.daily_client import AssistantError, DailyClient
from investor_core.personal_advice import _amount, sales_blocks
from investor_core.personal_brief import Json, load, money, unique
from investor_core.personal_execution import agenda_text, review_agenda, review_text


def application_snapshot(root: Path, packet: Json, end: date, records: Json) -> Json:
    start = end - timedelta(days=end.weekday())
    week = [start.isoformat(), (start + timedelta(days=6)).isoformat()]
    file = packet.get("application_weeks", {}).get(week[0])
    facts = load(root / file) if file else {}
    if facts and facts["week"] != week:
        raise ValueError("Weekly order evidence is for another application week")
    stamp = datetime.fromisoformat(facts["checked_at"]) if facts else None
    if stamp and stamp.utcoffset() is None:
        raise ValueError("Weekly evidence requires a timezone")
    if stamp and stamp.astimezone(ZoneInfo("Asia/Shanghai")).date() > end:
        facts = {}
    budget = _amount(packet["regular_weekly_budget_cny"] if "regular_weekly_budget_cny" in packet
                     else records["budget_cny"])
    items: Json = {}
    complete = bool(facts.get("complete") is True and facts.get("source"))
    for order in facts.get("orders", []):
        ref = order.get("external_order_number")
        when = datetime.fromisoformat(order["submitted_at"])
        if when.utcoffset() is None or not stamp or when > stamp:
            raise ValueError("Order time outside evidence coverage")
        if not week[0] <= when.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat() <= week[1]:
            continue
        if not ref:
            complete = False
            continue
        gross = _amount(order["requested_cny"])
        released = _amount(order.get("released_cny", 0))
        if released > gross or (released and not order.get("settlement_source")):
            raise ValueError("Budget release needs a verified cancellation or refund")
        item = {
            "code": order["code"],
            "gross": money(gross),
            "occupied": money(gross - released),
            "status": order["platform_status"],
        }
        if items.setdefault(ref, item) != item:
            raise ValueError("Conflicting copies of weekly order")
    scheduled = facts.get("scheduled_cny")
    return {
        "week": week,
        "budget": money(budget),
        "carry": "0.00",
        "source": facts.get("source"),
        "checked_at": facts.get("checked_at"),
        "complete": complete,
        "orders": items,
        "scheduled": money(_amount(scheduled)) if scheduled is not None else None,
        "nasdaq_budget": packet.get("weekly_nasdaq_cny"),
        "nasdaq_scheduled": facts.get(
            "nasdaq_scheduled_cny", 0 if scheduled is not None and not _amount(scheduled) else None
        ),
    }


def account_week(client: DailyClient, packet: Json, start: str) -> Json:
    try:
        client.get("/ready")
        identity = client.scope()
        if identity != packet.get("core_identity"):
            return {"connected": False, "status": "Core 已响应, 私人包与账户身份尚待匹配"}
        response = client.get("/v1/external-subscriptions", **identity, application_week=start)
        if (
            response.get("week_start") != start
            or "items" not in response
            or "totals" not in response
        ):
            raise AssistantError("Core 返回的申请周或订单清单待核")
        return {"connected": True, "status": "Core 已回读匹配账户与申请周", "week": response}
    except AssistantError as exc:
        return {"connected": False, "status": "账户未连接, 使用私人证据。" + str(exc)}


def remaining(week: Json, account: Json, advice: list[Json]) -> None:
    amounts = {ref: _amount(row["occupied"]) for ref, row in week["orders"].items()}
    codes = {ref: row["code"] for ref, row in week["orders"].items()}
    conflict = False
    for version in advice:
        if version["week"] != week["week"]:
            continue
        for fact in version["actual"]["orders"]:
            ref = fact["order_ref"]
            original = week["orders"].get(ref)
            if original is None or (original["code"], original["gross"]) != (
                fact["code"],
                fact["amount_cny"],
            ):
                conflict = True
    for row in account.get("week", {}).get("items", []):
        ref = row.get("external_reference")
        if not ref:
            conflict = True
            continue
        private = week["orders"].get(ref)
        used = _amount(row["budget_occupied"])
        if private and (
            private["code"] != row["instrument_code"]
            or _amount(private["gross"]) != _amount(row["requested_amount"])
            or amounts[ref] != used
        ):
            conflict = True
        if ref in amounts and (codes[ref] != row["instrument_code"] or amounts[ref] != used):
            conflict = True
        amounts[ref] = used
        codes[ref] = row["instrument_code"]
    complete = week["complete"] and not conflict
    occupied = sum(amounts.values(), Decimal(0))
    week["occupied"] = money(occupied) if complete else None
    week["remaining"] = (
        money(max(Decimal(0), _amount(week["budget"]) - occupied - _amount(week["scheduled"])))
        if complete and week["scheduled"] is not None
        else None
    )
    week["conflict"] = conflict
    week["remaining_nasdaq_cny"] = None
    if (
        week["remaining"] is not None
        and week.get("nasdaq_budget") is not None
        and week.get("nasdaq_scheduled") is not None
    ):
        reserved = _amount(week["nasdaq_scheduled"])
        if reserved > _amount(week["scheduled"]):
            raise ValueError("Nasdaq schedule exceeds total")
        used = sum((v for k, v in amounts.items() if codes[k] in ("040046", "016452")), Decimal(0))
        week["remaining_nasdaq_cny"] = money(
            min(
                _amount(week["remaining"]),
                max(Decimal(0), _amount(week["nasdaq_budget"]) - reserved - used),
            )
        )


def answer(
    packet_path: Path, result: Json, client: DailyClient, question: str, screen: Json | None = None
) -> Json:
    for start, canonical in [
        ("看一下这周", "看看我的投资"),
        ("这周有什么", "看看我的投资"),
        ("本周我还能", "本周怎么投"),
        ("本周完整投资建议", "本周怎么投"),
        ("我提交了", "我已经买了"),
        ("这周决定不买", "我已经买了"),
    ]:
        if question.startswith(start):
            question = canonical
    packet = load(packet_path)
    records = load(packet_path.parent / packet["orders"])
    end = date.fromisoformat(result["end"])
    week = application_snapshot(packet_path.parent, packet, end, records)
    account = (
        account_week(client, packet, week["week"][0])
        if end == datetime.now(ZoneInfo("Asia/Shanghai")).date()
        else {"connected": False, "status": "历史查询, 仅回读当时私人证据"}
    )
    remaining(week, account, result["advice_execution"])
    agenda = review_agenda(result["advice_execution"], end)
    active = {a["version"] for a in agenda}
    current = [a for a in result["advice_execution"]
               if a["version"] in active and a["week"]==week["week"]]
    lines = [
        f"本机入口已运行。{account['status']}。",
        f"持仓截图 {result['diagnosis']['snapshot_at']}, 仅覆盖截图可见产品。",
    ]
    for row in result["latest"]:
        if row:
            lines.append(f"{row['code']} 单位净值 {row['nav']}, 估值日 {row['day']}。")
    if question.startswith("看看我的投资"):
        lines.append(result["display_text"])
        if week["source"]:
            lines.append(
                f"当前申请周 {week['week'][0]}, 按 {week['checked_at']} 的账户证据, "
                + (
                    f"可安排 {week['remaining']} 元。"
                    if week["remaining"] is not None
                    else "可安排金额待核。"
                )
            )
    elif question.startswith("本周怎么投"):
        lines.append(
            f"{week['week'][0]} 至 {week['week'][1]} 常规预算 {week['budget']} 元, "
            "历史留存结转 0 元。"
        )
        lines.append(
            f"已占用 {week['occupied']} 元, 有效待扣 {week['scheduled']} 元, "
            f"预算余量 {week['remaining']} 元。"
            if week["remaining"] is not None
            else "当周订单或有效待扣未核齐, 可安排余额待核。"
        )
        if week["checked_at"]:
            lines.append(f"订单覆盖至 {week['checked_at']}, 来源 {week['source'].rstrip('。')}。")
        if week["remaining_nasdaq_cny"] is not None:
            lines.append(
                f"040046 和 016452 共用余量 {week['remaining_nasdaq_cny']} 元, "
                "已含在周余额中, 渠道可买额另核。"
            )
        if current and packet.get("discovery"):
            terms = load(Path(current[-1]["source"]))["terms"]
            facts = screen["facts"] if screen else {}
            blocks = sorted({
                reason for weights in terms["candidates"].values()
                for reason in sales_blocks(facts, weights)
            })
            if blocks:
                lines.append("旧方案仅供追溯, 需重评 " + "、".join(blocks))
                current = []
        else:
            blocks = []
        if current:
            recommendation = load(Path(current[-1]["source"]))
            terms = recommendation["terms"]
            limits = recommendation["candidate_limits"][terms["preferred"]]
            if (
                week["remaining"] is None
                or _amount(week["remaining"]) != _amount(terms["comparison_cny"])
                or any(a["decisions"] or a["actual"]["orders"] for a in current)
            ):
                lines.append("执行状态已变化或余额待核, 旧金额仅供追溯, 不重复分配。")
            elif limits:
                lines.append(
                    "本人受理时间、额度、起购或含费报价未核齐, 当前可确认执行 0 元。"
                    "保留现金至核清, 不视为已选择。"
                )
            now = datetime.now(ZoneInfo("Asia/Shanghai"))
            expired = any(
                datetime.fromisoformat(entry["apply_at"]) < now
                if end == now.date() else entry["apply_at"][:10] < str(end)
                for entry in terms.get("valuation_rules", {}).get("entries", {}).values()
            )
            if expired:
                lines.append("约定申请时点已过, 以下为历史方案, 不能顺延。")
            lines.append(f"事前建议 {current[-1]['issued_at']}, 首选“{terms['preferred']}”。")
            for name, weights in terms["candidates"].items():
                lines.append(
                    name
                    + " / "
                    + ", ".join(
                        f"{'留存现金' if k == 'cash' else k} {v} 元" for k, v in weights.items()
                    )
                )
                if name != terms["preferred"] and recommendation["candidate_limits"][name]:
                    gaps = recommendation["candidate_limits"][name]
                    lines.append("条件未齐 / " + "、".join(gaps))
            lines.extend([terms["reason"], terms["tradeoff"], terms["reconsider_if"]])
            lines.append(terms["entry_rule"])
            lines.append(f"约定估值日 {current[-1]['valuation_on']}, 复核日 {terms['review_on']}。")
            lines.append("金额为建议发布时的含费方案。执行前核对最新订单及渠道。")
        elif not blocks:
            lines.append("当周尚无正式建议版本。")
    elif question.startswith("我已经买了"):
        for advice in current:
            lines.append(review_text(advice))
        if not any(a["decisions"] for a in current):
            lines.append("没有已关联的决定。无订单不能推定选择不买, 查询不会登记选择。")
        lines.append(
            f"{week['week'][0]} 申请周已核对 {len(week['orders'])} 笔带完整单号的私人申请。"
        )
        lines.extend(
            f"{o['code']} {o['gross']} 元, {o['status']}。" for o in week["orders"].values()
        )
        if not week["complete"] or not week["orders"]:
            lines.append("如有核对时点后发生的新申请, 仅需新单的金额、时间与状态。")
        for o in unique(records["orders"], "external_order_number"):
            lines.append(
                f"批次原申请 {o['submitted_at'][:10]} {o['code']} {o['requested_cny']} 元, "
                f"{o['platform_status']}。私人记录状态为{o.get('posted_status', '待核')}。"
            )
    elif question.startswith("这次建议执行得怎样"):
        lines.extend(agenda_text(agenda))
        for item in result["diagnosis"]["decision_review"]:
            lines.append(
                f"原申请周 {item['week'][0]} {item['kind']}。{item['decision']}。"
                f"{item['comparison_limit']}"
            )
        lines.extend(review_text(r, details=True) for r in result["advice_execution"])
        if not result["advice_execution"]:
            lines.append("尚无事前版本。")
    else:
        raise ValueError("Unknown personal question")
    if question.startswith(("看看我的投资", "本周怎么投")):
        pending = [a for a in agenda if a["status"] == "待补证"]
        if pending:
            lines.append(f"有 {len(pending)} 份建议到期未核齐。优先复核:")
            lines.extend(agenda_text(pending[:1]))
        completed = [a for a in agenda if a["status"] == "已复核"]
        if completed:
            last = completed[-1]
            lines.append("最近一次完整复盘 / " + last["reason"])
            lines.extend(agenda_text([last]))
            lines.append("下次判断仍需核实: " + last["reconsider_if"])
    return {
        **result,
        "review_agenda": agenda,
        "account": account,
        "application_week": week,
        "display_text": "\n".join(lines),
    }
