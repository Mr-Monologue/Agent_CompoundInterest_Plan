"""Read-only valuation of a receipt-backed purchase batch, independent of Core."""

from __future__ import annotations

import hashlib
import html
import json
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import httpx

from investor_core.research_brief import PublicResearch

Json = dict[str, Any]
ISSUERS = {
    "022463": "https://www.fullgoal.com.cn/fundDetail/022463/index.html",
    "000032": "https://www.efunds.com.cn/fund/000032.shtml",
}


def load(path: Path) -> Json:
    return json.loads(path.read_text(encoding="utf-8-sig"))  # type: ignore[no-any-return]


def money(value: Decimal | int) -> str:
    return str(Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def collect(code: str, start: date, end: date) -> Json:
    research = PublicResearch()
    url = ISSUERS.get(code)
    if url:
        try:
            raw, source = research.download(url)
            for table in re.findall(r"<table\b[^>]*>(.*?)</table>", raw, re.S | re.I):
                rows = [
                    [
                        html.unescape(re.sub("<[^>]+>", "", cell)).strip()
                        for cell in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", tr, re.S | re.I)
                    ]
                    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.S | re.I)
                ]
                if not rows or len(rows[0]) < 2 or "单位净值" not in rows[0][1]:
                    continue
                points = [
                    {"date": r[0], "nav": r[1]}
                    for r in rows[1:]
                    if len(r) >= 2 and start.isoformat() <= r[0] <= end.isoformat()
                ]
                if points:
                    return {"code": code, "source": source, "observations": points}
        except (httpx.HTTPError, ValueError, OSError):
            pass
    result = research.fund(code, start, end)
    if result.get("sources"):
        result["source"] = result["sources"][0]
    return result


def current_quotes(code: str, start: date, end: date, prior: Json) -> Json:
    observed = collect(code, start, end)
    if observed.get("observations"):
        return {**observed, "acquisition": "本次程序联网取得"}
    saved = prior.get(code, {})
    if saved.get("observations") and saved.get("source"):
        return {
            **saved,
            "acquisition": "本次取数缺失, 沿用原成功查询",
            "attempt_error": observed.get("error", "no observations"),
        }
    return {**observed, "acquisition": "本次未取得净值"}


def unique(rows: list[Json], key: str) -> list[Json]:
    result: dict[str, Json] = {}
    for row in rows:
        identity = row[key]
        if not identity or (identity in result and row != result[identity]):
            raise ValueError(f"Missing or conflicting {key}")
        result[identity] = row
    return list(result.values())


def position(order: Json, day: str, nav: Decimal, events: list[Json]) -> Json:
    shares = Decimal(order["confirmed_shares"])
    cash = Decimal(0)
    for event in events:
        if event.get("verified") is not True or not event.get("source"):
            continue
        if event["order_reference"] != order["external_order_number"]:
            continue
        event_day = date.fromisoformat(event["date"]).isoformat()
        if event_day < order["nav_date"]:
            raise ValueError("Event predates purchase")
        if event_day > day:
            continue
        amount = Decimal(str(event["net_cash"]))
        units = Decimal(str(event["shares"]))
        if not all(v.is_finite() and v >= 0 for v in (amount, units)):
            raise ValueError("Invalid batch event")
        if event["kind"] == "redemption" and 0 < units <= shares:
            shares -= units
        elif event["kind"] == "reinvested_dividend" and units > 0 and amount == 0:
            shares += units
        elif event["kind"] != "cash_dividend" or units != 0:
            raise ValueError("Invalid event kind or quantity")
        cash += amount
    cost = Decimal(str(order["requested_cny"]))
    value = Decimal(money(shares * nav))
    pnl = value + cash - cost
    return {
        "code": order["code"],
        "day": day,
        "nav": str(nav),
        "shares": str(shares),
        "gross_cost": money(cost),
        "fee": money(Decimal(order["fee_cny"])),
        "market_value": money(value),
        "net_cash": money(cash),
        "pnl": money(pnl),
        "return_pct": money(pnl / cost * 100),
    }


def batch(orders: list[Json], quotes: dict[str, Json], events: list[Json], end: date) -> Json:
    orders = unique(orders, "external_order_number")
    events = sorted(unique(events, "event_id"), key=lambda e: e["date"])
    series: list[dict[str, Decimal]] = []
    latest = []
    for order in orders:
        code = order["code"]
        gross = Decimal(str(order["requested_cny"]))
        fee = Decimal(order["fee_cny"])
        if (
            order["platform_status"] != "买入成功"
            or gross <= 0
            or fee < 0
            or Decimal(order["confirmed_amount_cny"]) + fee != gross
            or Decimal(order["confirmed_shares"]) <= 0
        ):
            raise ValueError("Invalid confirmed purchase")
        start = date.fromisoformat(order["nav_date"])
        source = quotes.get(code, {})
        if source.get("code", code) != code:
            raise ValueError("Quote identity mismatch")
        points: dict[str, Decimal] = {}
        for point in source.get("observations", []):
            day = date.fromisoformat(point["date"])
            nav = Decimal(point["nav"])
            if not nav.is_finite() or nav <= 0:
                raise ValueError("Invalid unit NAV")
            if day == start and nav != Decimal(order["nav"]):
                raise ValueError("Published purchase-day NAV disagrees with matched receipt")
            if start <= day <= end and points.setdefault(day.isoformat(), nav) != nav:
                raise ValueError("Conflicting NAV")
        series.append(points)
        latest.append(position(order, max(points), points[max(points)], events) if points else None)
    common = set.intersection(*(set(p) for p in series)) if series else set()
    total = None
    if common:
        common_day = max(common)
        legs = [
            position(o, common_day, p[common_day], events)
            for o, p in zip(orders, series, strict=True)
        ]
        total = {
            k: money(sum((Decimal(leg[k]) for leg in legs), Decimal(0)))
            for k in ("gross_cost", "fee", "market_value", "net_cash", "pnl")
        }
        total.update(
            day=common_day,
            return_pct=money(Decimal(total["pnl"]) / Decimal(total["gross_cost"]) * 100),
        )
    return {"latest": latest, "common": total, "end": end.isoformat()}


def compare_valuation(current: Json, previous: Json, same_batch: bool) -> Json:
    now, before = current.get("common"), previous.get("common")
    comparison: Json = {"previous_day": None, "pnl_change": None, "before_purchase_fee": None}
    if now:
        comparison["before_purchase_fee"] = money(Decimal(now["pnl"]) + Decimal(now["fee"]))
    if (
        not (same_batch and now and before)
        or before["day"] > now["day"]
        or previous.get("end", "") > current.get("end", now["day"])
    ):
        comparison["note"] = "缺同一批次的可比前次共同端点, 较上次变化待核。"
        return comparison
    change = money(Decimal(now["pnl"]) - Decimal(before["pnl"]))
    comparison.update(previous_day=before["day"], pnl_change=change)
    if now["day"] == before["day"]:
        note = "没有更新的共同净值日期。"
        if now != before:
            note += "同日估值或已核现金流有修订。"
    else:
        note = f"共同净值日期由 {before['day']} 更新至 {now['day']}。"
    comparison["note"] = note + f"累计损益较上次变化 {change} 元。"
    return comparison


def daily_summary(result: Json, previous: Json, *, separate_week: bool = False) -> str:
    detail, total = result["diagnosis"], result["common"]
    delta = result["valuation_comparison"]
    lines = []
    if total:
        lines.append(
            f"截至共同净值日 {total['day']}, 本批市值 {total['market_value']} 元, "
            f"含费成本 {total['gross_cost']} 元, 累计损益 {total['pnl']} 元。{delta['note']}"
        )
    else:
        lines.append("两笔买入缺少共同净值日, 合计损益待核。")
    old = {p["code"]: p for p in previous.get("latest", []) if p}
    for point in result["latest"]:
        if point and (not total or point["day"] > total["day"]) and old.get(point["code"]) != point:
            lines.append(f"{point['code']} 单只最新净值 {point['nav']} ({point['day']})。")
    if any(q.get("attempt_error") for q in result["quotes"].values()):
        lines.append("部分净值沿用此前成功采集的数据。")
    lines.extend(detail["changes"])
    lines.append(detail["judgement"])
    totals = detail["totals"]
    if totals["week"][0] <= result["end"] <= totals["week"][1]:
        lines.append(
            f"本周已申请 {totals['applied']} 元, 其中已确认 {totals['confirmed']} 元, "
            f"保留 {totals['held']} 元, 还需投入 {totals['additional']} 元。"
        )
        if Decimal(totals["additional"]) == 0:
            lines[-1] += "本周无需追加。"
    elif separate_week:
        lines.append(f"上述批次归属 {totals['week'][0]} 开始的申请周。当前周单独核算。")
    else:
        lines.append("当前证据覆盖的申请周已结束。决策前核对新一周订单、渠道和研究依据。")
    return "\n".join(lines)


def verify_receipt(order: Json, records: Json, directory: Path) -> None:
    receipts = records["evidence"]["final_receipts"]
    evidence = receipts.get(order["external_order_number"]) or receipts[order["code"]]
    receipt = directory / order["confirmation_evidence"]
    if hashlib.sha256(receipt.read_bytes()).hexdigest() != evidence["sha256"]:
        raise ValueError("Receipt checksum mismatch")
    nav_source = order["nav_date_source"]
    saved = directory / nav_source["evidence"]
    matched = load(saved)
    if (
        hashlib.sha256(saved.read_bytes()).hexdigest() != nav_source["sha256"]
        or matched["fund_code"] != order["code"]
        or matched["source_url"] != nav_source["url"]
        or matched["row"][0] != order["nav_date"]
        or Decimal(matched["row"][1]) != Decimal(order["nav"])
        or matched["query_time"][:10] != nav_source["queried_on"]
    ):
        raise ValueError("Execution NAV source mismatch")


def run(
    path: Path, end: date, replay: Path | None, only_batch: bool, previous: Path | None = None
) -> Json:
    packet = load(path)
    records = load(path.parent / packet["orders"])
    refs = set(packet["order_refs"])
    orders = unique(
        [o for o in records["orders"] if o.get("external_order_number") in refs],
        "external_order_number",
    )
    if len(orders) != len(refs):
        raise ValueError("Selected purchase missing")
    if not orders:
        raise ValueError("Empty order selection")
    for order in orders:
        verify_receipt(order, records, (path.parent / packet["orders"]).parent)
    start = min(date.fromisoformat(o["nav_date"]) for o in orders)
    baseline = previous
    if baseline is None and packet.get("previous_brief"):
        baseline = path.parent / packet["previous_brief"]
    prior = (
        load(baseline) if baseline and (baseline.is_file() or not (replay and only_batch)) else {}
    )
    quotes = (
        load(replay)["quotes"]
        if replay
        else {
            code: current_quotes(code, start, end, prior.get("quotes", {}))
            for code in dict.fromkeys(o["code"] for o in orders)
        }
    )
    result = batch(orders, quotes, packet["events"], end)
    monday = end - timedelta(days=end.weekday())
    previous_friday = monday - timedelta(days=3)
    if all(date.fromisoformat(o["nav_date"]) <= previous_friday for o in orders):
        start_value = batch(orders, quotes, packet["events"], previous_friday)["common"]
        latest_value = result["common"]
        if (start_value and start_value["day"] == str(previous_friday)
                and latest_value and latest_value["day"] > start_value["day"]):
            result["batch_week"] = {
                "from": start_value["day"],
                "through": latest_value["day"],
                "change_cny": money(Decimal(latest_value["pnl"]) - Decimal(start_value["pnl"])),
            }
    batch_id = hashlib.sha256(json.dumps(sorted(refs)).encode()).hexdigest()
    result["batch_id"] = batch_id
    prior_id = prior.get("batch_id")
    legacy = packet.get("legacy_batch_baseline")
    if (
        prior
        and not prior_id
        and legacy
        and baseline
        and hashlib.sha256(baseline.read_bytes()).hexdigest() == legacy["sha256"]
    ):
        prior_id = legacy["batch_id"]
    comparison = compare_valuation(result, prior, prior_id == batch_id)
    result["valuation_comparison"] = comparison
    lines = ["本次买入批次 (人民币), 查询截止 " + end.isoformat()]
    for order, row in zip(orders, result["latest"], strict=True):
        code = order["code"]
        if row:
            lines.append(
                f"{code} {row['day']} 净值 {row['nav']}, {row['shares']} 份, "
                f"市值 {row['market_value']}, 含费成本 {row['gross_cost']}, "
                f"其中费用 {row['fee']}, 批次损益 {row['pnl']}。"
            )
        else:
            lines.append(
                f"{code} 缺可用估值。含费成本 {order['requested_cny']} 元、"
                f"其中费用 {order['fee_cny']} 元。"
            )
        lines.append("本次读取保存的净值包。" if replay else quotes[code]["acquisition"])
        source = quotes.get(code, {}).get("source") or {}
        lines.append(
            "净值来源 "
            + str(source.get("url", "未取得"))
            + " "
            + str(source.get("retrieved_at", ""))
        )
        lines.append(
            f"申请 {order['submitted_at'][:10]}, {order['nav_date_basis']} {order['nav_date']}, "
            f"平台确认 {order['confirmed_on']}。{order['nav_date_note']}"
        )
        lines.append(
            f"净值日匹配依据 {order['nav_date_source']['url']} "
            f"查询 {order['nav_date_source']['queried_on']}。{order['posted_status']}。"
        )
    t = result["common"]
    if t:
        lines.append(
            f"共同日 {t['day']}, 市值 {t['market_value']}, 已核归属净现金 {t['net_cash']}, "
            f"含费成本 {t['gross_cost']} (费用 {t['fee']}), 损益 {t['pnl']} ({t['return_pct']}%)。"
        )
        lines.append(
            f"相对确认净额的损益 {comparison['before_purchase_fee']} 元, "
            f"减去已计入成本的买入费用 {t['fee']} 元, 得到累计损益 {t['pnl']} 元。"
        )
        lines.append(comparison["note"])
        if t["day"] <= max(o["nav_date"] for o in orders):
            lines.append("当前共同估值仅到买入基准日, 尚无其后的共同端点。")
    else:
        lines.append("共同端点缺失, 合计市值和损益待核。")
    lines.append("仅计入可核实归属本批的分红、再投资和赎回。平台确认状态及生产账本均只读。")
    lines.append(
        "按公布份额乘单位净值逐只四舍五入到分。与回执确认净额可有分位尾差。"
        "单一公开净值来源 WARNING。"
    )
    lines.append("未取得归属本批的完整现金流时, 损益仅覆盖已核实项目。")
    result["quotes"] = quotes
    if not only_batch:
        from investor_core.personal_diagnosis import diagnose

        detail = diagnose(path.parent, packet, records, end, result, prior or None)
        if detail.get("preview"):
            lines = [*detail["lines"], "", "买入批次收益跟踪", *lines]
        else:
            lines.extend(detail["lines"])
        result["diagnosis"] = detail
    result["display_text"] = "\n".join(lines)
    if not only_batch:
        from investor_core.personal_execution import (
            review_agenda,
            review_state,
            review_text,
            reviews,
        )

        tracked = reviews(path, packet, quotes, end)
        result["advice_execution"] = tracked
        result["full_text"] = result["display_text"]
        result["display_text"] = daily_summary(
            result, prior, separate_week=str(monday) in packet.get("application_weeks", {})
        )
        if tracked:
            result["full_text"] += "\n\n建议执行与对照复盘\n" + "\n".join(
                review_text(row, details=True) for row in tracked
            )
            previous_reviews = {
                r["version"]: review_state(r) for r in prior.get("advice_execution", [])
            }
            live_versions = {row["version"] for row in review_agenda(tracked, end)}
            changes = [
                review_text(row)
                for row in tracked
                if row["version"] in live_versions
                and previous_reviews.get(row["version"]) != review_state(row)
            ]
            result["display_text"] += "\n" + ("\n".join(changes) or "建议执行及可比结果均无变化。")
    return result
