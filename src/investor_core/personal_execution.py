"""Read-only follow-up of a specific prospective advice version and its external orders."""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from investor_core.personal_advice import _amount, _required, save_once, version_key
from investor_core.personal_brief import Json, batch, load, money, unique, verify_receipt

LOCAL = ZoneInfo("Asia/Shanghai")


def _time(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Execution evidence requires a timezone")
    return stamp.astimezone(LOCAL)


def _order(root: Path, event: Json) -> tuple[Json, Json, Path]:
    path = root / event["orders_file"]
    records = load(path)
    selected = unique(
        [o for o in records["orders"] if o.get("external_order_number") == event["order_ref"]],
        "external_order_number",
    )
    if not selected:
        raise ValueError("Original order not found by full external order number")
    return selected[0], records, path.parent


def _advice(path: Path) -> Json:
    saved = load(path)
    if version_key(saved["terms"]) != path.stem or saved.get("version", path.stem) != path.stem:
        raise ValueError("Advice version does not match its archived terms")
    if (
        saved["terms"]["week"][0] != path.parent.name
        or saved["comparison_start"] != saved["issued_at"]
    ):
        raise ValueError("Advice scope or start mismatch")
    return {**saved, "version": path.stem}


def _linked_order(root: Path, advice: Json, decision: Json, link: Json) -> tuple[Json, Json, Path]:
    order, records, directory = _order(root, link)
    if "application" in link and link["application"] != _identity(order):
        raise ValueError("Linked application identity or payment amount changed")
    submitted = _time(order["submitted_at"])
    week = advice["terms"]["week"]
    decision_at, linked_at = _time(decision["observed_at"]), _time(link["observed_at"])
    if (
        records["week"] != week
        or not week[0] <= submitted.date().isoformat() <= week[1]
        or submitted < _time(advice["issued_at"])
        or (submitted < decision_at and decision.get("timing") != "reported_after_order")
        or max(submitted, decision_at) > linked_at
    ):
        raise ValueError("Order predates the user decision or falls outside its application week")
    return order, records, directory


def _identity(order: Json) -> Json:
    return {
        "code": order["code"],
        "submitted_at": _time(order["submitted_at"]).isoformat(),
        "requested_cny": money(_amount(order["requested_cny"])),
    }


def track_advice(packet: Path, evidence: Path) -> Json:
    """Archive a sourced choice or an explicit reference. Never submit an order."""
    event = load(evidence)
    _required(event, "kind", "version", "source", "observed_at")
    root = packet.resolve().parent
    if not packet.is_file():
        raise ValueError("Missing private personal packet")
    history = root / "advice-history"
    key = event["version"]
    if not re.fullmatch(r"[0-9a-f]{24}", key):
        raise ValueError("Expected an exact advice version")
    matches = list(history.glob(f"????-??-??/{key}.json"))
    if len(matches) != 1:
        raise ValueError("Advice version not found")
    advice = _advice(matches[0])
    now = datetime.now(LOCAL)
    observed = _time(event["observed_at"])
    if not _time(advice["issued_at"]) <= observed <= now:
        raise ValueError("Event time outside the observed advice lifecycle")
    decisions = matches[0].parent / "decisions"
    if event["kind"] == "decision":
        _required(event, "choice", "statement")
        if event.get("timing", "contemporaneous") not in {
            "contemporaneous",
            "reported_after_order",
        }:
            raise ValueError("Unknown decision evidence timing")
        choice = event["choice"]
        if (
            choice not in {"candidate", "modified", "declined"}
            or (
                choice == "candidate"
                and event.get("candidate") not in advice["terms"]["candidates"]
            )
            or (choice != "candidate" and event.get("candidate") is not None)
        ):
            raise ValueError("Unknown or inconsistent user decision")
        dest = decisions / (version_key(event) + ".json")
    elif event["kind"] == "order_link":
        _required(event, "order_ref", "decision", "orders_file")
        if not re.fullmatch(r"[0-9a-f]{24}", event["decision"]):
            raise ValueError("Unknown decision reference")
        decision = load(decisions / (event["decision"] + ".json"))["event"]
        if decision["version"] != key or version_key(decision) != event["decision"]:
            raise ValueError("Decision belongs to another advice version")
        order, _, _ = _linked_order(root, advice, decision, event)
        event["application"] = _identity(order)
        identity = hashlib.sha256(event["order_ref"].encode()).hexdigest()[:24]
        dest = history / "orders" / (identity + ".json")
    else:
        raise ValueError("Expected decision or order_link")
    saved = save_once(dest, {"event": event, "recorded_at": now.isoformat()})
    if saved["event"] != event:
        raise ValueError("Order already linked; check the original association")
    label = "用户决定已关联原建议版本" if event["kind"] == "decision" else "已关联原订单"
    return {**saved, "id": dest.stem, "display_text": label}


def _nav(quote: Json, code: str, day: str) -> Decimal | None:
    if quote.get("code", code) != code or not quote.get("source"):
        return None
    points = {Decimal(str(p["nav"])) for p in quote.get("observations", []) if p["date"] == day}
    if not points:
        return None
    value = points.pop()
    if points or not value.is_finite() or value <= 0:
        raise ValueError("Conflicting or invalid comparison NAV")
    return value


def _candidate(advice: Json, name: str, evidence: Json, quotes: Json, end: date) -> Json:
    terms = advice["terms"]
    gaps = list(advice["candidate_limits"][name])
    rules = terms.get("valuation_rules")
    if not rules or rules["valuation_on"] > end.isoformat():
        return {
            "value_cny": None,
            "gaps": [*gaps, "尚未到约定估值日" if rules else "缺事前计算约定"],
        }
    weights = terms["candidates"][name]
    total = _amount(weights["cash"])
    legs: Json = {}
    day = rules["valuation_on"]
    for code, gross_value in weights.items():
        gross = _amount(gross_value)
        if code == "cash" or not gross:
            continue
        entry = rules["entries"].get(code, {})
        fee = entry.get("fees_by_gross_cny", {}).get(money(gross))
        channel = terms["channels"][code]
        valid_on = channel.get("valid_on", _time(channel["checked_at"]).date().isoformat())
        if not entry or _time(entry["apply_at"]).date().isoformat() != valid_on or fee is None:
            gaps.append(code + " 缺约定受理日的可买条件或该金额的费用")
            continue
        start = entry["nav_date"]
        action = evidence.get("fund_actions", {}).get(code, {})
        if not (
            action.get("source")
            and action.get("from", "~") <= start
            and action.get("through", "") >= day
            and isinstance(action.get("events"), list)
        ):
            gaps.append(code + " 缺比较期间分红记录及覆盖依据")
            continue
        quote = quotes.get(code, {})
        first, last = _nav(quote, code, start), _nav(quote, code, day)
        if first is None or last is None:
            gaps.append(code + " 缺约定建仓日或共同端点净值")
            continue
        shares = Decimal(money((gross - _amount(fee)) / first))
        value = Decimal(money(shares * last))
        dividends = Decimal(0)
        for event in unique(action["events"], "event_id"):
            if not (event.get("source") and event.get("record_on")):
                gaps.append(code + " 分红日期或出处待核")
                break
            record_day = date.fromisoformat(event["record_on"]).isoformat()
            if not start <= record_day <= day:
                continue
            if (
                record_day == start
                or rules.get("distributions") != "cash"
                or event["kind"] != "cash_dividend"
                or not record_day <= event.get("paid_on", "") <= day
            ):
                gaps.append(code + " 分红归属、到账或再投资口径待核")
                break
            per_share = Decimal(str(event["net_cny_per_share"]))
            if not per_share.is_finite() or per_share < 0:
                raise ValueError("Invalid distribution per share")
            dividends += Decimal(money(shares * per_share))
        legs[code] = {
            "shares": str(shares),
            "fee_cny": fee,
            "value_cny": money(value),
            "cash_dividends_cny": money(dividends),
            "entry_day": start,
            "entry_nav": str(first),
            "end_nav": str(last),
            "source": quote["source"],
        }
        total += value + dividends
    return {
        "value_cny": None if gaps else money(total),
        "cash_cny": money(_amount(weights["cash"])),
        "legs": legs,
        "gaps": gaps,
    }


def _actual(
    root: Path,
    advice: Json,
    decisions: Json,
    links: list[Json],
    evidence: Json,
    quotes: Json,
    end: date,
    events: list[Json],
) -> Json:
    terms = advice["terms"]
    principal = _amount(terms["comparison_cny"])
    day = terms.get("valuation_rules", {}).get("valuation_on")
    scope = evidence.get("actual", {})
    facts, confirmed, gaps = [], [], []
    for link in links:
        decision = decisions[link["decision"]]["event"]
        order, records, directory = _linked_order(root, advice, decision, link)
        ref, code = link["order_ref"], order["code"]
        status = order["platform_status"]
        if order.get("confirmed_on") and order["confirmed_on"] > end.isoformat():
            status = "交易进行中"
        elif (
            status not in {"买入成功", "交易进行中"}
            and (order.get("status_on") or records.get("updated_on", "")) > end.isoformat()
        ):
            status = "截至查询日最终状态待核"
        facts.append(
            {
                "order_ref": ref,
                "decision": link["decision"],
                "code": code,
                "amount_cny": money(_amount(order["requested_cny"])),
                "status": status,
                "submitted_at": order["submitted_at"],
                "source": link["source"],
            }
        )
        if status != "买入成功" and not (
            status == "部分确认" and order.get("confirmation_evidence")
        ):
            settlement = scope.get("returned_orders", {}).get(ref, {})
            if (
                status in {"交易失败", "交易关闭", "已撤销", "已退款"}
                and settlement.get("source")
                and day
                and order["submitted_at"][:10] <= settlement.get("on", "") <= day
                and settlement.get("net_spent_cny") is not None
                and _amount(settlement["net_spent_cny"]) == 0
            ):
                facts[-1]["settlement_source"] = settlement["source"]
            else:
                gaps.append(code + " 待核最终回执或退款")
            continue
        verify_receipt(order, records, directory)
        if status == "部分确认":
            gaps.append(code + " 原申请仅部分确认, 剩余付款待核")
        facts[-1].update(
            confirmed_on=order["confirmed_on"],
            nav_date=order["nav_date"],
            shares=order["confirmed_shares"],
            fee_cny=order["fee_cny"],
            posted_status=order.get("posted_status"),
        )
        if day and (order["nav_date"] > day or _nav(quotes.get(code, {}), code, day) is None):
            gaps.append(code + " 缺可比估值")
        if _amount(order["confirmed_amount_cny"]) + _amount(order["fee_cny"]) != _amount(
            order["requested_cny"]
        ):
            gaps.append(code + " 确认净额与费用未覆盖原付款, 待核差额去向")
        confirmed.append(order)
    refs = {f["order_ref"] for f in facts}
    if not decisions:
        gaps.append("尚无用户决定")
    if not day or day > end.isoformat():
        gaps.append("尚未到约定估值日" if day else "缺事前计算约定")
    if not (
        scope.get("source")
        and day
        and scope.get("through") == day
        and isinstance(scope.get("order_refs"), list)
        and set(scope["order_refs"]) == refs
    ):
        gaps.append("实际执行范围及订单清单待核")
    if confirmed and (
        not scope.get("events_source")
        or any(
            e.get("order_reference") in refs
            and day
            and e.get("date", "") <= day
            and (e.get("verified") is not True or not e.get("source"))
            for e in events
        )
    ):
        gaps.append("缺本批分红及赎回核对依据")
    if scope.get("cash_income_cny") is None or not scope.get("cash_source"):
        gaps.append("缺留存现金收益凭据")
    value, cash = None, None
    if not gaps:
        total = batch(confirmed, quotes, events, date.fromisoformat(day))["common"]
        spent = _amount(total["gross_cost"]) if total else Decimal(0)
        if confirmed and (not total or total["day"] != day):
            gaps.append("已确认订单缺共同估值端点")
        elif spent > principal:
            gaps.append("实际付款超过比较本金")
        else:
            cash = money(principal - spent)
            value = money(
                Decimal(cash)
                + _amount(scope["cash_income_cny"])
                + (_amount(total["market_value"]) + _amount(total["net_cash"]) if total else 0)
            )
    confirmed_gross = sum(
        (_amount(o["confirmed_amount_cny"]) + _amount(o["fee_cny"]) for o in confirmed), Decimal(0)
    )
    return {
        "orders": facts,
        "value_cny": value,
        "held_principal_cny": cash,
        "gaps": gaps,
        "linked_confirmed_gross_cny": money(confirmed_gross),
    }


def _difference(actual: str | None, reference: str | None) -> str | None:
    if actual is None or reference is None:
        return None
    return money(Decimal(actual) - Decimal(reference))


def reviews(packet: Path, config: Json, quotes: Json, end: date) -> list[Json]:
    root = packet.resolve().parent
    history = root / "advice-history"
    result: list[Json] = []
    for path in sorted(history.glob("????-??-??/*.json")):
        advice = _advice(path)
        if _time(advice["issued_at"]).date() > end:
            continue
        key, terms = advice["version"], advice["terms"]
        decisions = {}
        for item in (path.parent / "decisions").glob("*.json"):
            row = load(item)
            if row["event"]["version"] == key and _time(row["recorded_at"]).date() <= end:
                if version_key(row["event"]) != item.stem:
                    raise ValueError("User decision differs from the original record")
                decisions[item.stem] = row
        links = []
        for item in (history / "orders").glob("*.json"):
            row = load(item)
            if row["event"]["version"] == key and _time(row["recorded_at"]).date() <= end:
                links.append(row["event"])
        outcome = config.get("advice_outcomes", {}).get(key)
        evidence = load(root / outcome) if outcome else {}
        if evidence and evidence["version"] != key:
            raise ValueError("Outcome evidence belongs to another advice version")
        if evidence and date.fromisoformat(evidence["observed_on"]) > end:
            evidence = {}
        if evidence:
            coverage = [evidence.get("actual", {}), *evidence.get("fund_actions", {}).values()]
            if any(row.get("through", "") > evidence["observed_on"] for row in coverage):
                raise ValueError("Outcome claims coverage beyond its observation date")
        series = {**quotes, **evidence.get("quotes", {})}
        for code, original in evidence.get("quotes", {}).items():
            fresh = quotes.get(code, {})
            if not original.get("source") or not fresh.get("source"):
                continue
            # A late endpoint may complete a saved series, never replace a disputed NAV.
            old = {i["date"]: i["nav"] for i in original.get("observations", [])}
            new = {i["date"]: i["nav"] for i in fresh.get("observations", [])}
            if any(Decimal(str(old[d])) != Decimal(str(new[d])) for d in old.keys() & new.keys()):
                series[code] = {}
            elif (
                new.keys() - old.keys()
                and fresh.get("code", code) == original.get("code", code) == code
            ):
                series[code] = {
                    **original,
                    "observations": [{"date": d, "nav": v} for d, v in {**old, **new}.items()],
                    "source": {**original["source"], "additional": fresh["source"]},
                }
        candidates = {n: _candidate(advice, n, evidence, series, end) for n in terms["candidates"]}
        events = evidence.get("events", config.get("events", []))
        if not isinstance(events, list):
            raise ValueError("Expected a list of actual, attributable cash-flow records")
        actual = _actual(root, advice, decisions, links, evidence, series, end, events)
        preferred = terms["preferred"]
        base = candidates[preferred]["value_cny"]
        reassessment = evidence.get("reassessment")
        if reassessment:
            _required(reassessment, "source", "finding", "conclusion")
        result.append(
            {
                "version": key,
                "previous_version": advice.get("previous_version"),
                "issued_at": advice["issued_at"],
                "week": terms["week"],
                "source": str(path),
                "outcome_source": outcome,
                "preferred": preferred,
                "allocations": terms["candidates"],
                "reason": terms["reason"],
                "tradeoff": terms["tradeoff"],
                "research": terms["research"],
                "review_on": terms["review_on"],
                "outcome_test": terms.get("outcome_test"),
                "reconsider_if": terms["reconsider_if"],
                "reassessment": reassessment,
                "comparison_cny": terms["comparison_cny"],
                "valuation_on": terms.get("valuation_rules", {}).get("valuation_on"),
                "decisions": decisions,
                "actual": actual,
                "candidates": candidates,
                "actual_minus_preferred_cny": _difference(actual["value_cny"], base),
                "preferred_minus_alternative_cny": {
                    n: _difference(base, row["value_cny"])
                    for n, row in candidates.items()
                    if n != preferred
                },
            }
        )
    return sorted(result, key=lambda r: (r["issued_at"], r["version"]))


def review_agenda(rows: list[Json], end: date) -> list[Json]:
    """Derive reminders from immutable versions, not the week currently on screen."""
    replaced = {row.get("previous_version") for row in rows}
    agenda: list[Json] = []
    for row in rows:
        key = row["version"]
        actual = row["actual"]
        if key in replaced and not row["decisions"] and not actual["orders"]:
            continue  # Untaken drafts remain available in the full historical view.
        due = date.fromisoformat(row["review_on"])
        gaps: list[str] = []
        if not row["decisions"]:
            gaps.append("未取得实际选择, 不能按留存现金处理")
        if row["actual_minus_preferred_cny"] is None:
            gaps.extend(g for g in actual["gaps"] if g != "尚无用户决定")
        for name, candidate in row["candidates"].items():
            gaps.extend(f"{name}: {g}" for g in candidate["gaps"])
        if not row["reassessment"]:
            gaps.append("原判断缺复核证据: " + row["reconsider_if"])
        status = "未到期" if due > end else ("待补证" if gaps else "已复核")
        test = row["outcome_test"]
        check = None
        if test:
            delta = row["preferred_minus_alternative_cny"][test["alternative"]]
            target = _amount(test["minimum_edge_cny"])
            check = {
                "alternative": test["alternative"],
                "minimum_edge_cny": money(target),
                "edge_cny": delta,
                "met": None if due > end or delta is None else Decimal(delta) >= target,
            }
        agenda.append(
            {
                "version": key,
                "week": row["week"],
                "review_on": row["review_on"],
                "valuation_on": row["valuation_on"],
                "status": status,
                "days_past_due": max((end - due).days, 0) if status == "待补证" else 0,
                "outcome_check": check,
                "gaps": list(dict.fromkeys(gaps)),
                "reassessment": row["reassessment"],
                "reason": row["reason"],
                "reconsider_if": row["reconsider_if"],
            }
        )
    return sorted(agenda, key=lambda a: (a["status"] != "待补证", a["review_on"], a["version"]))


def cumulative(rows: list[Json], agenda: list[Json]) -> Json:
    """One comparison per non-overlapping capital interval, never pool alternative names."""
    due = {a["version"] for a in agenda if a["status"] != "未到期"}
    last = ""
    total = Decimal(0)
    included = []
    overlap = []
    missing = []
    for row in sorted(rows, key=lambda r: r["issued_at"]):
        key = row["version"]
        if key not in due:
            continue
        delta = row["actual_minus_preferred_cny"]
        if delta is None or not row["valuation_on"]:
            missing.append(key)
        elif row["week"][0] <= last:
            overlap.append(key)
        else:
            last = max(row["week"][1], row["valuation_on"])
            included.append(key)
            total += Decimal(delta)
    return {
        "included": included,
        "missing": missing,
        "overlap": overlap,
        "actual_minus_preferred_cny": money(total) if included else None,
    }


def agenda_text(agenda: list[Json]) -> list[str]:
    lines = []
    for item in agenda:
        late = item["days_past_due"]
        label = f"逾期 {late} 天, " if late else ""
        lines.append(
            f"{item['week'][0]} 版本 {item['version'][:8]} / "
            f"{item['review_on']} 复核, {label}{item['status']}。"
        )
        if item["status"] == "未到期":
            continue
        if check := item["outcome_check"]:
            met = check["met"]
            result = "待核" if met is None else ("达到" if met else "未达到")
            lines.append(
                f"事前约定: 首选比“{check['alternative']}”至少多 {check['minimum_edge_cny']} 元, "
                f"{result}。金额检验不能代替原判断复核。"
            )
        if item["gaps"]:
            gaps = list(dict.fromkeys(g.split(": ", 1)[-1] for g in item["gaps"]))
            lines.append(
                "缺项: " + "、".join(gaps[:4]) + ("等, 分项见明细" if len(gaps) > 4 else "") + "。"
            )
        if assessment := item["reassessment"]:
            lines.append(f"上次判断复核: {assessment['conclusion']} ({assessment['source']})。")
            if assessment.get("next"):
                lines.append("下次建议 / " + assessment["next"])
    return lines


def review_text(row: Json, details: bool = False) -> str:
    actual = row["actual"]
    choices = sorted(
        row["decisions"], key=lambda k: _time(row["decisions"][k]["event"]["observed_at"])
    )
    latest = "尚无用户决定"
    if choices:
        last = row["decisions"][choices[-1]]["event"]
        latest = ("事后说明 / " if last.get("timing") == "reported_after_order" else "") + last[
            "statement"
        ]
    lines = [
        f"{row['week'][0]} 申请周建议 ({row['issued_at']})。首选“{row['preferred']}”。"
        f"{latest}。已关联 {len(actual['orders'])} 笔原订单。"
    ]
    for fact in actual["orders"]:
        lines.append(f"{fact['code']} {fact['amount_cny']} 元, {fact['status']}。")
    delta = row["actual_minus_preferred_cny"]
    label = f"约定估值日 {row['valuation_on']}" if row["valuation_on"] else "共同端点待定"
    lines.append(f"{label}, 实际相对首选 " + ("待核。" if delta is None else f"{delta} 元。"))
    for name, diff in row["preferred_minus_alternative_cny"].items():
        lines.append(f"假设首选相对“{name}”" + ("待核。" if diff is None else f"{diff} 元。"))
    if details:
        if choices and last["choice"] == "candidate":
            chosen = last["candidate"]
            lines.append(
                f"用户选择“{chosen}”, "
                + ("与首选一致。" if chosen == row["preferred"] else "采用了备选。")
            )
            for code, target in row["allocations"][chosen].items():
                if code != "cash":
                    applied = sum(
                        (
                            _amount(f["amount_cny"])
                            for f in actual["orders"]
                            if f["code"] == code and f["decision"] == choices[-1]
                        ),
                        Decimal(0),
                    )
                    lines.append(
                        f"{code} 该决定下已关联申请 {money(applied)} 元, "
                        f"方案 {target} 元。申请与最终确认分开核对。"
                    )
        elif choices:
            lines.append("按用户原话复核调整或放弃的部分, 仅凭已关联订单不能推断完整执行。")
        else:
            lines.append("执行一致性待用户选择及真实订单。")
        source = row["research"]
        lines.append(f"事前证据 / {source['finding']} ({source['source']}, {source['checked_at']})")
        lines.append("事前理由 / " + row["reason"] + "。取舍 / " + row["tradeoff"])
        lines.append("原定改变条件 / " + row["reconsider_if"])
        assessment = row["reassessment"]
        lines.append(
            (
                "原判断复核 / "
                + assessment["conclusion"]
                + "。"
                + assessment["finding"]
                + " ("
                + assessment["source"]
                + ")"
            )
            if assessment
            else "原判断复核 / 尚无已核新证据。改变条件为" + row["reconsider_if"]
        )
        for name, scenario in [("实际执行", actual), *row["candidates"].items()]:
            value = scenario["value_cny"]
            note = "、".join(scenario["gaps"]) if value is None else f"含留存共 {value} 元"
            lines.append(name + " / " + note)
    return "\n".join(lines)


def due_reviews(packet: Path, end: date, replay: Path | None) -> Json:
    """Review even when there is no legacy batch, no Core or no new application."""
    from investor_core.personal_brief import current_quotes

    config = load(packet)
    quotes = load(replay)["quotes"] if replay else {}
    if not replay:
        # Include the *unchosen* legs. Never request a different valuation date.
        starts: dict[str, date] = {}
        for path in (packet.resolve().parent / "advice-history").glob("????-??-??/*.json"):
            advice = _advice(path)
            terms = advice["terms"]
            rules = terms.get("valuation_rules")
            if not rules or _time(advice["issued_at"]).date() > end:
                continue
            if date.fromisoformat(rules["valuation_on"]) > end:
                continue
            for code, entry in rules["entries"].items():
                day = date.fromisoformat(entry["nav_date"])
                starts[code] = min(day, starts.get(code, day))
        for code, start in starts.items():
            quotes[code] = current_quotes(code, start, end, {})
    rows = reviews(packet, config, quotes, end)
    agenda = review_agenda(rows, end)
    lines = agenda_text(agenda) or ["尚无需跟踪的事前建议。"]
    totals = cumulative(rows, agenda)
    lines.insert(
        0,
        f"实际减首选累计 {totals['actual_minus_preferred_cny'] or '无法评价'}, "
        f"可比 {len(totals['included'])} 次, 缺证 {len(totals['missing'])} 次, "
        f"重叠剔除 {len(totals['overlap'])} 次。备选逐版比较。",
    )
    due = {a["version"] for a in agenda if a["status"] != "未到期"}
    lines.extend(review_text(row, details=True) for row in rows if row["version"] in due)
    if quotes:
        lines.append("公开净值单源 WARNING。仅按事前约定日期计算, 缺项不推算。")
    return {
        "end": end.isoformat(),
        "review_agenda": agenda,
        "cumulative": totals,
        "advice_execution": rows,
        "quotes": quotes,
        "display_text": "\n".join(lines),
    }


def review_state(row: Json) -> tuple[object, ...]:
    # A fresh download of the same NAV is not a new execution or comparison result.
    candidates = {}
    for name, scenario in row["candidates"].items():
        legs = {
            code: {k: v for k, v in leg.items() if k != "source"}
            for code, leg in scenario.get("legs", {}).items()
        }
        candidates[name] = {**scenario, "legs": legs}
    return row["version"], set(row["decisions"]), row["actual"], candidates, row.get("reassessment")
