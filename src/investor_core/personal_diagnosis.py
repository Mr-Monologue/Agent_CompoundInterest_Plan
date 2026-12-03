"""Join dated research, a holdings snapshot and the original weekly execution record."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

from investor_core.personal_brief import Json, load, money, unique


def overlaps(funds: dict[str, Json]) -> list[Json]:
    ownership: dict[tuple[str, str], dict[str, Json]] = defaultdict(dict)
    for code, fund in funds.items():
        for row in unique(fund["positions"], "code"):
            ownership[fund["period"], row["code"]][code] = {
                "name": row["name"],
                "pct_nav": row["pct_nav"],
                "via": fund["position_source"],
            }
    return [
        {"period": period, "security": security, "holders": owners}
        for (period, security), owners in sorted(ownership.items())
        if len(owners) > 1
    ]


def decision_review(
    root: Path, spec: Json, snapshot: Json, records: Json, orders: list[Json], end: date
) -> list[Json]:
    advice_path = root / spec["file"]
    if hashlib.sha256(advice_path.read_bytes()).hexdigest() != spec["sha256"]:
        raise ValueError("Original advice checksum mismatch")
    advice = advice_path.read_text(encoding="utf-8-sig")
    if (
        spec["week"] != records["week"]
        or spec["week"] != snapshot["week"]
        or not (
            snapshot["asof"][:10]
            <= records["recorded_on"]
            <= spec["recorded_on"]
            <= end.isoformat()
        )
    ):
        raise ValueError("Review evidence does not match the decision period")
    decision = records["user_decision"]
    review = []
    for key, codes, decision_field, label in (
        ("002340_manual", ("002340",), "reason_002340", "主动基金研究建议"),
        ("nasdaq_shared", ("040046", "016452"), "reason_nasdaq", "纳指渠道执行选择"),
    ):
        terms = spec["excerpts"][key]
        if not all(terms[k] and terms[k] in advice for k in ("reason", "alternative")):
            raise ValueError("Review excerpt missing from original advice")
        matching = [o for o in orders if o["code"] in codes]
        applied = sum((Decimal(str(o["requested_cny"])) for o in matching), Decimal(0))
        confirmed = sum(
            (
                Decimal(str(o["requested_cny"]))
                for o in matching
                if o["platform_status"] == "买入成功"
            ),
            Decimal(0),
        )
        review.append(
            {
                "bucket": key,
                "kind": label,
                "week": records["week"],
                "asof": records["updated_on"],
                "advice_at": snapshot["asof"],
                "advice_file": spec["file"],
                "sha256": spec["sha256"],
                "reason": terms["reason"],
                "alternative": terms["alternative"],
                "decision": decision[decision_field],
                "decision_source": decision["source"],
                "review_recorded_on": spec["recorded_on"],
                "held_cny": money(Decimal(str(records["held_cny"][key]))),
                "applied_cny": money(applied),
                "confirmed_cny": money(confirmed),
                "relative_pnl_cny": None,
                "comparison_limit": terms["comparison_limit"],
            }
        )
    return review


def diagnose(
    root: Path, packet: Json, records: Json, end: date, result: Json, previous: Json | None = None
) -> Json:
    snapshot = load(root / packet["snapshot"])
    research = load(root / packet["diagnosis"])
    if max(research["compiled_on"], snapshot["asof"][:10], records["updated_on"]) > end.isoformat():
        raise ValueError("Evidence postdates requested brief")
    holdings = unique(snapshot["holdings"], "code")
    funds = {h["code"]: research["funds"][h["code"]] for h in holdings}
    for fund in funds.values():
        if fund["period"] > research["compiled_on"] or not fund["sources"]:
            raise ValueError("Missing dated disclosure")
        for doc in fund["sources"]:
            digest = hashlib.sha256((root / doc["file"]).read_bytes()).hexdigest()
            if digest != doc["sha256"] or doc["period"] != fund["period"]:
                raise ValueError("Research evidence mismatch")

    order_rows = unique(records["orders"], "external_order_number")
    if any(o["platform_status"] not in {"交易进行中", "买入成功"} for o in order_rows):
        raise ValueError("Reconcile changed order state against the weekly budget first")
    applied = sum(Decimal(str(o["requested_cny"])) for o in order_rows)
    confirmed = sum(
        Decimal(str(o["requested_cny"])) for o in order_rows if o["platform_status"] == "买入成功"
    )
    unposted = sum(
        Decimal(str(o["requested_cny"]))
        for o in order_rows
        if o["posted_status"] == "平台已确认、尚未生产入账"
    )
    held = sum(Decimal(str(v)) for v in records["held_cny"].values())
    budget = Decimal(str(records["budget_cny"]))
    additional = Decimal(str(records["additional_planned_cny"]))
    if applied + held + additional != budget:
        raise ValueError("Weekly budget does not reconcile")
    week = records["week"]
    if not all(week[0] <= o["submitted_at"][:10] <= week[1] for o in order_rows):
        raise ValueError("Order belongs to a different application week")
    totals = {
        "week": week,
        "budget": money(budget),
        "applied": money(applied),
        "confirmed": money(confirmed),
        "unposted": money(unposted),
        "held": money(held),
        "additional": money(additional),
    }
    states = {o["submitted_at"] + "/" + o["code"]: o["platform_status"] for o in order_rows}
    evidence_hash = {
        code: hashlib.sha256(json.dumps(fund, sort_keys=True).encode()).hexdigest()
        for code, fund in funds.items()
    }
    if previous is None:
        old_states = states
        changes = [packet["baseline_note"]]
    else:
        if previous["end"] > end.isoformat() or previous["diagnosis"]["totals"]["week"] != week:
            raise ValueError("Comparison requires an earlier brief for the same application week")
        old_states = previous["diagnosis"]["states"]
        changes = []
        if previous["diagnosis"].get("holdings") != holdings:
            changes.append("可见持仓或产品占比证据已更新。")

        for code, fingerprint in evidence_hash.items():
            if previous["diagnosis"]["evidence_hash"].get(code) == fingerprint:
                continue
            old_fund = previous["diagnosis"]["funds"].get(code, {})
            if any(
                old_fund.get(k) != funds[code].get(k)
                for k in ("period", "sources", "positions", "evidence", "action", "position_source")
            ):
                changes.append(f"{code} 的研究依据或建议已更新。")
            else:
                changes.append(f"{code} 的说明或复核条件已修订, 研究倾向延续。")
        if previous["diagnosis"]["totals"] != totals:
            changes.append("本申请周的执行金额或生产入账状态有更新。")
    for key, status in states.items():
        if old_states.get(key) != status:
            changes.append(
                f"{key.split('/')[-1]} {old_states.get(key, '无此前申请记录')} → {status}。"
            )

    next_check = research["next_holdings"]
    comparison = None
    earlier = None
    if packet.get("preview"):
        from investor_core.personal_preview import preview

        comparison = preview(root, load(root / packet["preview"]), funds, snapshot, records, end)
        next_check = comparison["next_check"]
        earlier = previous["diagnosis"].get("preview") if previous else None
        if not earlier:
            changes.append("首次量化已披露重合和下周两案, 同季报告补证属于研究更新。")
        elif any(
            comparison[k] != earlier.get(k)
            for k in (
                "coverage",
                "shared",
                "sectors",
                "issuer",
                "focus",
                "scenarios",
                "effects",
                "recommendation",
                "next_check",
                "unknown",
            )
        ) or any(
            comparison["channel"].get(k) != earlier["channel"].get(k)
            for k in ("original", "alternate", "verified_week_capacity")
        ):
            changes.append("下一周方案、渠道依据或披露的组合贡献有更新。")
        elif comparison["assessment"] != earlier.get("assessment"):
            changes.append("下周两案的理由或复核条件已重新表述, 金额维持。")
    changed_actions = previous is not None and any(
        previous["diagnosis"]["funds"].get(c, {}).get("action") != f["action"]
        for c, f in funds.items()
    )
    judgement = "与上次相比, 已有产品研究倾向没有实质改变。"
    if earlier and comparison and earlier.get("recommendation") != comparison["recommendation"]:
        judgement = "下周方案倾向已调整, 见金额对照及改变条件。"
    elif changed_actions:
        judgement = "已有产品研究倾向出现调整, 请核对逐只建议与复核条件。"
    elif previous is None:
        judgement = "本次记录作为后续研究判断的比较基线。"
    hits = overlaps(funds)
    visible = sum(Decimal(h["weight_pct"]) for h in holdings)
    active = sum(Decimal(h["weight_pct"]) for h in holdings if h["group"] == "主动混合")
    review = []
    if packet.get("advice_review"):
        original = root / packet["snapshot"]
        digest = records["evidence"]["historical_inputs"].get(original.name)
        if hashlib.sha256(original.read_bytes()).hexdigest() != digest:
            raise ValueError("Original decision snapshot checksum mismatch")
        review = decision_review(root, packet["advice_review"], snapshot, records, order_rows, end)
    lines = [
        "与上次相比",
        *(changes or ["组合或执行依据未见新增变化。"]),
        judgement,
        "下一项核查 " + next_check,
        *(comparison["lines"] if comparison else []),
        f"申请周 {week[0]} 至 {week[1]}。预算 {totals['budget']} 元, "
        f"已申请 {totals['applied']} 元, "
        f"其中平台已确认 {totals['confirmed']} 元, 尚未生产入账 {totals['unposted']} 元。"
        f"保留 {totals['held']} 元, 还需投入 {totals['additional']} 元。",
        f"留存分项 002340 手动 {records['held_cny']['002340_manual']} 元。"
        f"纳指共用预算 {records['held_cny']['nasdaq_shared']} 元。"
        f"本周结转 {records['carry_forward_cny']} 元。",
        *[
            c["instrument"] + " " + c["fact"] + " (" + c["source"] + ")"
            for c in records["corrections"]
        ],
        f"持仓截图整理于 {snapshot['asof']}, 各持仓估值日未统一。以平台持仓页总额为分母, "
        f"可见产品合计 {visible}%, 主动混合产品合计 {active}%, "
        f"按页面舍入权重余下约 {money(100 - visible)}% 的构成未知。",
        "研究资料整理日期 " + research["compiled_on"] + "。季报持仓属于历史披露截面。",
        research["scope"],
        research["geography"],
    ]
    if review:
        lines.append("原申请周建议复盘")
        for item in review:
            lines.extend(
                [
                    f"{item['kind']}。事前依据 ({item['advice_at']}){item['reason']}",
                    f"当时对照条件为{item['alternative']}",
                    f"{item['decision']} ({item['decision_source']})。截至 {item['asof']}, "
                    f"本周记录内申请 {item['applied_cny']} 元, "
                    f"其中确认 {item['confirmed_cny']} 元, "
                    f"保留 {item['held_cny']} 元。",
                    item["comparison_limit"],
                ]
            )
    for h in holdings:
        code = h["code"]
        f = funds[code]
        lines.extend(
            [
                f"{code} {h['name']} | 截图 {h['value_cny']} 元 / {h['weight_pct']}% | {h['role']}",
                f["action"],
                f["evidence"],
                f["cost"],
                f["trigger"],
                "季报截止 " + f["period"] + " " + " ".join(s["url"] for s in f["sources"]),
            ]
        )
        if f.get("channel_source"):
            lines.append("申购公告 " + f["channel_source"])
    for hit in [] if comparison else hits:
        owners = hit["holders"]
        detail = "、".join(f"{k} ({v['via']} {v['pct_nav']}%)" for k, v in owners.items())
        lines.append(
            f"{hit['period']} {next(iter(owners.values()))['name']} {hit['security']} {detail}"
        )
    lines.append("个人整体收益、留存资金的相对效果均待同口径数据。")
    return {
        "decision_review": review,
        "preview": comparison,
        "judgement": judgement,
        "lines": lines,
        "changes": changes,
        "states": states,
        "evidence_hash": evidence_hash,
        "holdings": holdings,
        "funds": funds,
        "totals": totals,
        "overlaps": hits,
        "snapshot_at": snapshot["asof"],
        "visible_pct": money(visible),
        "active_product_pct": money(active),
        "next_check": next_check,
    }
