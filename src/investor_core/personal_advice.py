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


def record_advice(packet: Path, proposal: Path) -> Json:
    if not packet.is_file():
        raise ValueError("Missing private personal packet")
    terms = load(proposal)
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    start, end = map(date.fromisoformat, terms["week"])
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
    _observed(research, now)
    _required(research, "finding")
    capital, budget = _amount(terms["comparison_cny"]), _amount(terms["budget_cny"])
    if not 0 < capital <= budget:
        raise ValueError("Comparison principal must fit the weekly budget")
    occupied = orders["occupied_cny"]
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
    limitations = {}
    for name, weights in candidates.items():
        if "cash" not in weights or sum(_amount(v) for v in weights.values()) != capital:
            raise ValueError("Each alternative must allocate the same principal including cash")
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
        limitations[name] = gaps
    # A retry with the same evidence and terms reads the first issue timestamp.
    digest = hashlib.sha256(json.dumps(terms, sort_keys=True).encode()).hexdigest()
    folder = packet.resolve().parent / "advice-history" / start.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / (digest[:24] + ".json")
    stamp = now.isoformat()
    result = {
        "issued_at": stamp,
        "comparison_start": stamp,
        "terms": terms,
        "candidate_limits": limitations,
        "endpoint_rule": "采用各案约定建仓后且不晚于复核日的最后共同净值日。"
        "等待迟到净值, 缺端点则待核。纳入留存现金、已核分红和约定的费用。",
    }
    # Publish a complete file exclusively, including when two queries race.
    with NamedTemporaryFile(dir=folder, delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        temp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        with suppress(FileExistsError):
            if os.name == "nt":
                temp.rename(dest)  # On Windows rename refuses to overwrite.
            else:
                os.link(temp, dest)
    finally:
        temp.unlink(missing_ok=True)
    saved = load(dest)
    if saved["terms"] != terms:
        raise ValueError("Saved recommendation conflicts with this evidence")
    lines = ["已保存事前建议和共同比较起点 " + saved["issued_at"]]
    for name, gaps in saved["candidate_limits"].items():
        lines.append(name + " / " + ("、".join(gaps) if gaps else "按已核条件可作对照"))
    return {**saved, "record": str(dest), "display_text": "\n".join(lines)}
