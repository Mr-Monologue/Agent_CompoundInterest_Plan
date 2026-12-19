"""Keep the terms of a new personal recommendation before its outcome is known."""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import suppress
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

from investor_core.personal_brief import Json, load


def _amount(value: object) -> Decimal:
    n = Decimal(str(value))
    if not n.is_finite() or n < 0 or n != n.quantize(Decimal("0.01")):
        raise ValueError("Expected a non-negative CNY amount in whole cents")
    return n


def _required(row: Json, *keys: str) -> None:
    if any(not isinstance(row.get(k), str) or not row[k].strip() for k in keys):
        raise ValueError("Missing decision terms: " + ", ".join(keys))


def _observed(row: Json, now: datetime) -> date:
    _required(row, "source", "checked_at")
    stamp = datetime.fromisoformat(row["checked_at"])
    if stamp.utcoffset() is None or stamp > now:
        raise ValueError("Evidence needs a timezone and cannot postdate the recommendation")
    return stamp.astimezone(now.tzinfo).date()


def version_key(terms: Json) -> str:
    return hashlib.sha256(json.dumps(terms, sort_keys=True).encode()).hexdigest()[:24]


def save_once(dest: Path, result: Json) -> Json:
    """Publish one complete private record. A retry reads the winning record."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        temp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        with suppress(FileExistsError):
            if os.name == "nt":
                temp.rename(dest)
            else:
                os.link(temp, dest)
    finally:
        temp.unlink(missing_ok=True)
    return load(dest)


def _receipt(dest: Path, terms: Json, saved: Json) -> Json:
    if saved["terms"] != terms:
        raise ValueError("Saved recommendation conflicts with this evidence")
    lines = ["已保存事前建议和共同比较起点 " + saved["issued_at"]]
    for name, gaps in saved["candidate_limits"].items():
        lines.append(name + " / " + ("、".join(gaps) if gaps else "按已核条件可作对照"))
    return {**saved, "version": dest.stem, "record": str(dest), "display_text": "\n".join(lines)}


def sales_blocks(facts: Json, weights: Json) -> list[str]:
    """An absent or adverse public quote cannot support a fresh allocation."""
    blocked = []
    for code, gross in weights.items():
        if code == "cash" or not _amount(gross):
            continue
        state = facts.get("status", {}).get(code)
        if code in facts.get("conflicts", []):
            blocked.append(f"{code} 公告与销售页冲突")
        elif state not in ("开放申购", "限大额"):
            blocked.append(f"{code} 公开渠道{state or '申购状态待核'}")
        else:
            terms = facts.get("terms", {}).get(code, {})
            for field in ("申购起点", "日累计申购限额"):
                value = terms.get(field) or ""
                match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(万?)元", value)
                if not match:
                    if field == "日累计申购限额" and state == "限大额":
                        blocked.append(f"{code} 公开限额待核")
                    continue
                limit = Decimal(match[1]) * (10000 if match[2] else 1)
                if field == "申购起点" and _amount(gross) < limit:
                    blocked.append(f"{code} 低于公开起购额")
                if field == "日累计申购限额" and _amount(gross) > limit:
                    blocked.append(f"{code} 超出公开单日上限")
    return blocked


def record_advice(packet: Path, proposal: Path) -> Json:
    if not packet.is_file():
        raise ValueError("Missing private personal packet")
    terms = load(proposal)
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    start, end = map(date.fromisoformat, terms["week"])
    key = version_key(terms)
    folder = packet.resolve().parent / "advice-history" / start.isoformat()
    dest = folder / (key + ".json")
    if dest.is_file():
        return _receipt(dest, terms, load(dest))
    if start.weekday() != 0 or end != start + timedelta(days=6) or end < now.date():
        raise ValueError("Cannot issue a new recommendation for a past or invalid week")
    _required(terms, "preferred", "reason", "tradeoff", "reconsider_if", "entry_rule", "cash_rule")
    review_on = date.fromisoformat(terms["review_on"])
    if review_on < max(start, now.date()):
        raise ValueError("The comparison endpoint must follow the comparison start")
    orders, research = terms["orders"], terms["research"]
    if orders["week"] != terms["week"]:
        raise ValueError("Order evidence belongs to another week")
    orders_day = _observed(orders, now)
    observed_on = _observed(research, now)
    _required(research, "finding")
    if "observation" in research or "observation_id" in research:
        fact = research["observation"]
        if (
            version_key(fact) != research["observation_id"]
            or fact.get("finding", research["finding"]) != research["finding"]
            or date.fromisoformat(fact["window"][1]) > observed_on
            or any(
                day < fact["window"][0] or day > fact["window"][1]
                for series in fact["paths"].values()
                for day in series
            )
        ):
            raise ValueError("Discovery changed or was not known at recommendation time")
    capital, budget = _amount(terms["comparison_cny"]), _amount(terms["budget_cny"])
    if not 0 < capital <= budget:
        raise ValueError("Comparison principal must fit the weekly budget")
    occupied = orders["occupied_cny"]
    private = load(packet)
    if start.isoformat() in private.get("application_weeks", {}):
        from investor_core.personal_daily import application_snapshot, remaining

        week = application_snapshot(
            packet.parent,
            private,
            start if now.date() < start else now.date(),
            {"budget_cny": budget},
        )
        remaining(week, {}, [])
        if (
            week["remaining"] is None
            or occupied is None
            or week["checked_at"] != orders["checked_at"]
            or _amount(week["budget"]) != budget
            or _amount(week["occupied"]) != _amount(occupied)
            or capital > _amount(week["remaining"])
        ):
            raise ValueError("Advice conflicts with current application week or schedule")
        if week["nasdaq_budget"] is not None:
            orders_cap = orders.get("remaining_nasdaq_cny")
            if orders_cap is not None and (
                week["remaining_nasdaq_cny"] is None
                or _amount(orders_cap) > _amount(week["remaining_nasdaq_cny"])
            ):
                raise ValueError("Shared Nasdaq allocation exceeds remaining budget")
    if occupied is not None:
        used = _amount(occupied)
        if orders_day == now.date() and capital + used > budget:
            raise ValueError("Comparison exceeds the remaining budget after existing applications")
    channels = terms["channels"]
    checked_days = {}
    for code, channel in channels.items():
        if not re.fullmatch(r"\d{6}", code):
            raise ValueError("Expected a fund share-class code")
        checked_days[code] = _observed(channel, now)
        cap = channel["available_cny"]
        if cap is not None:
            _amount(cap)
        if channel["min_cny"] is not None:
            _amount(channel["min_cny"])
        if channel["fee_basis"] is not None:
            _required(channel, "fee_basis", "fee_source")
    candidates = terms["candidates"]
    if len(candidates) < 2 or terms["preferred"] not in candidates:
        raise ValueError("Select a recommendation among at least two recorded alternatives")
    # Only an explicitly predeclared comparison may be judged against a hurdle.
    if "outcome_test" in terms:
        test = terms["outcome_test"]
        _required(test, "alternative")
        if (
            test["alternative"] not in candidates
            or test["alternative"] == terms["preferred"]
            or not terms.get("valuation_rules")
        ):
            raise ValueError("Outcome test needs a distinct candidate and a fixed endpoint")
        _amount(test["minimum_edge_cny"])
    limitations = {}
    for name, weights in candidates.items():
        if "cash" not in weights or sum(_amount(v) for v in weights.values()) != capital:
            raise ValueError("Each alternative must allocate the same principal including cash")
        if private.get("discovery"):
            facts = research.get("observation", {}).get("facts", {})
            blocks = sales_blocks(facts, weights)
            if blocks:
                raise ValueError("请重新分配暂停或未核实的项目 " + "、".join(blocks))
            if observed_on != now.date():
                raise ValueError("需重新核实当日申购状态")
        gaps = []
        if occupied is None or orders_day != now.date():
            gaps.append("当期订单占用待核")
        nasdaq = sum(_amount(weights.get(c, 0)) for c in ("040046", "016452"))
        if nasdaq:
            shared = orders["remaining_nasdaq_cny"]
            if shared is None or orders_day != now.date():
                gaps.append("本周纳指共享余量待核")
            elif nasdaq > _amount(shared):
                gaps.append("超出本周纳指共享余量")
        for code, gross in weights.items():
            if code == "cash" or not _amount(gross):
                continue
            channel = channels[code]
            stale = checked_days[code] != now.date()
            if stale or channel["available_cny"] is None:
                gaps.append(code + " 当次可买金额待核")
            elif _amount(gross) > _amount(channel["available_cny"]):
                gaps.append(code + " 超出已核可买金额")
            if channel["min_cny"] is None:
                gaps.append(code + " 起购额待核")
            elif _amount(gross) < _amount(channel["min_cny"]):
                gaps.append(code + " 低于起购额")
            if stale or not channel["fee_basis"]:
                gaps.append(code + " 当次费用待核")
            if private.get("discovery"):
                entry = terms.get("valuation_rules", {}).get("entries", {}).get(code, {})
                apply_day = entry.get("apply_at", "")[:10]
                valid = channel.get("valid_on", checked_days[code].isoformat())
                if not apply_day or valid != apply_day or not channel.get("acceptance_source"):
                    gaps.append(code + " 申请日受理及净值归属待核")
                if f"{_amount(gross):.2f}" not in entry.get("fees_by_gross_cny", {}):
                    gaps.append(code + " 该金额实付费用待核")
        limitations[name] = gaps
    # Machine-readable terms must be fixed before entry, never supplied by the review.
    rules = terms.get("valuation_rules")
    if rules is not None:
        valuation_day = date.fromisoformat(rules["valuation_on"])
        if not max(now.date(), start) <= valuation_day <= review_on:
            raise ValueError("Valuation day outside the agreed comparison window")
        if rules["cash_basis"] != "nominal" or rules["share_rounding"] != "half_up_2dp":
            raise ValueError("Unsupported cash or share rounding convention")
        for code, leg in rules["entries"].items():
            entry_day = date.fromisoformat(leg["nav_date"])
            apply_at = datetime.fromisoformat(leg["apply_at"])
            if apply_at.utcoffset() is None or apply_at < now:
                raise ValueError("Comparison application time must be prospective and zoned")
            apply_day = apply_at.astimezone(now.tzinfo).date()
            if (
                code not in channels
                or not max(start, now.date()) <= apply_day <= end
                or not apply_day <= entry_day <= valuation_day
            ):
                raise ValueError("Invalid pre-agreed entry NAV date or channel")
            for gross, fee in leg["fees_by_gross_cny"].items():
                if gross != f"{_amount(gross):.2f}" or _amount(fee) >= _amount(gross):
                    raise ValueError("Invalid gross-to-fee quote")
    stamp = now.isoformat()
    previous = max(
        ((load(p)["issued_at"], p.stem) for p in folder.glob("*.json") if p != dest),
        default=None,
    )
    result = {
        "version": key,
        "previous_version": previous[1] if previous else None,
        "issued_at": stamp,
        "comparison_start": stamp,
        "terms": terms,
        "candidate_limits": limitations,
        "endpoint_rule": (
            "只用事前约定估值日。等待迟到净值, 缺端点则待核。纳入留存现金、已核分红和约定的费用。"
            if rules
            else "缺事前计算约定, 不事后选取估值日。"
        ),
    }
    return _receipt(dest, terms, save_once(dest, result))
