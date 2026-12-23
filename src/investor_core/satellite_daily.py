"""S02 research-brief adapter. Only immutable shadow evidence is written."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal as D
from pathlib import Path
from typing import Protocol

from investor_core.personal_advice import save_once, version_key
from investor_core.personal_brief import Json, load, money
from investor_core.personal_discovery import LOCAL
from investor_core.personal_opportunity import classify
from investor_core.personal_weekly import impact
from investor_core.satellite_radar import (
    RULES,
    at_cut,
    candidates,
    clock,
    portfolio_at,
    sense,
    visible,
)
from investor_core.satellite_replay import STAKE, evaluate, summary
from investor_core.satellite_sources import REFERENCE, Feed

QUESTION = "今天市场有什么变化,有没有我没持有的机会"


class Provider(Protocol):
    def market(self, end: date) -> Json: ...
    def discover(self, packet: Json, leaders: list[str], end: date) -> None: ...


def context(packet: Path | None, end: date) -> Json:
    if not packet:
        return {}
    config = load(packet)
    snapshot = load(packet.parent / config["snapshot"])
    if date.fromisoformat(snapshot["asof"][:10]) > end:
        raise ValueError("持仓快照晚于研究截止日")
    holdings = snapshot["holdings"]
    prior = config.get("discovery", {})
    if isinstance(prior, str):
        prior = load(packet.parent / prior)
    baskets = {}
    baskets_at = None
    if config.get("diagnosis"):
        diagnosis = load(packet.parent / config["diagnosis"])
        baskets_at = diagnosis.get("known_at") or diagnosis["compiled_on"]
        if diagnosis["compiled_on"][:10] <= str(end):
            for holding in holdings:
                code = holding["code"]
                report = diagnosis["funds"].get(code, {})
                if report.get("positions") and report["period"] <= str(end):
                    baskets[code] = {pos["code"]: pos["pct_nav"] for pos in report["positions"]}

    return {
        "held": [h["code"] for h in holdings],
        "watch": sorted(
            set(prior.get("watch", []))
            | {pair["candidate"] for pair in config.get("research_pairs", [])}
        ),
        "baskets": baskets,
        "baskets_at": baskets_at,
        "holdings": holdings,
        "asof": snapshot["asof"],
        "known_at": snapshot.get("known_at"),
    }


def observation(
    raw: Json, cut: datetime, portfolio: Json, *, replay: bool = True, approved_feed: bool = False
) -> Json:
    if raw["mode"] not in {"PUBLIC", "SYNTHETIC", "HISTORICAL"} or raw["reference"] != REFERENCE:
        raise ValueError("未知样本类型或参照")
    radar = sense(raw, cut)
    original_context = portfolio
    portfolio = portfolio_at(portfolio, cut)
    result: Json = {
        "mode": raw["mode"],
        "cutoff": cut.isoformat(),
        "rules": RULES,
        "simulation_only": True,
        "suitability": None,
        "quality": "WARNING",
        "market": {k: v for k, v in radar.items() if k not in {"paths", "sessions"}},
        "sources": raw["sources"],
        "gaps": raw.get("gaps", {}),
        "usage": raw.get("usage", {}),
        "directory": raw["directory"]
        if raw.get("directory")
        and raw["directory"].get("known_at")
        and at_cut(raw["directory"], cut)
        else {},
        "observations": [],
    }
    if radar.get("blocked"):
        return result
    found = candidates(raw, radar, cut, portfolio, approved_feed=approved_feed)
    result["screen"] = found
    if replay:
        result["review"] = evaluate(raw, radar, original_context, cut)
    result["market"]["basis"] = raw.get("basis", "样本给定")
    result["market"]["calendar_basis"] = raw.get("calendar_basis", "样本交易日")
    result["market"]["currency"] = "CNY"
    result["market"]["retained"] = raw.get("retained", {})
    result["market"]["latency_calendar_days"] = (
        cut.date() - date.fromisoformat(radar["window"][-1])
    ).days
    result["screen"]["admitted_count"] = sum(len(v) for v in found["admitted"].values())
    through = radar["window"][-1]
    if portfolio.get("holdings"):
        daily_quotes = {
            "nav": {
                c: {
                    "observations": [
                        {"date": d, "nav": r["price"]} for d, r in v.items() if d <= through
                    ]
                }
                for c, v in radar["paths"].items()
            },
            "div": {c: {"events": []} for c in radar["paths"]},
        }
        result["price_impact"] = impact(portfolio["holdings"], daily_quotes, through)
    for row in radar["leaders"]:
        code = row["code"]
        offers = found["admitted"].get(code, [])
        f = offers[0] if offers else None
        tool_block = (
            found["tools"][f["code"]]["blocked"] if f else "未核实映射、两季持仓及报价均齐备的工具"
        )
        refusal = tool_block
        if row["strength"] != "走强" or not row["signals"]:
            refusal = "未满足突破或回调重新走强条件"
        held = portfolio.get("held", [])
        if code in held:
            refusal = "核心或存量代理只预警"
        price_change = None
        if f:

            def move(instrument: str) -> D:
                path = radar["paths"][instrument]
                return D(path[through]["price"]) / D(path[radar["window"][1]]["price"]) - 1

            price_change = str(round(100 * (move(f["code"]) - move(REFERENCE)), 2))
        record = {
            "direction": code,
            "day": through,
            "mode": raw["mode"],
            "basis": row,
            "candidate": f,
            "tool_block": tool_block,
            "decision": refusal or "仅影子模拟",
            "alternatives": ["突破跟随", "回调重新走强", "不参与"],
            "rules": RULES,
            "reference": raw["paths"][REFERENCE]["code"],
            "candidate_vs_reference_pp": price_change,
            "held_proxy": code in held if portfolio else None,
            "universe_at": result["directory"].get("known_at"),
        }
        if f and raw["mode"] == "PUBLIC":
            record["price_control"] = {
                "start": radar["window"][1],
                "end": through,
                "principal": money(STAKE),
                "gross_cny": money(STAKE * move(f["code"])),
                "basis": "事后假设期初等值持有, 仅价格, 未计分红及费用, 非当时入围或成交",
            }
        result["observations"].append({**record, "id": version_key(record)})
    return result


def render(result: Json) -> str:
    m = result["market"]
    kind = {"PUBLIC": "公开观察", "HISTORICAL": "历史回放", "SYNTHETIC": "合成验证"}[result["mode"]]
    lines = [f"{kind} · 截止 {result['cutoff']} · 仅影子研究"]
    if m.get("blocked"):
        return "\n".join([*lines, m["blocked"] + ", 无法判定。", *review_lines(result)])
    count, total = m["coverage"]
    begin, short, end = m["window"]
    directory = result["directory"]
    lines.append(
        f"{begin} 至 {end} 共 20 个交易日, 近 5 日从 {short} 起。"
        f"覆盖 {count}/{total} 个价格代理, 近 5 日上涨 {m['breadth']} 个。"
        f"成交额覆盖 {m['amount_coverage']}/{total}。"
    )
    if directory.get("total"):
        lines.append(
            f"目录 {directory['total']} 份, 股票 ETF {directory['listed_equity_etf']} 个。"
            + directory["bias"]
            + "。"
        )
    if result["mode"] == "PUBLIC":
        lines.append("场内溢价、个人资格、限额、费用和到账时间未核实, 无法确认能否及时参与。")
    if "price_impact" in result:
        week = result["price_impact"]["week"]
        lines.append(
            f"快照一周价格覆盖 {week['coverage_pct']}%, "
            f"覆盖部分变动 {week['covered_return_pct'] or '未知'}%, 不推算个人收益。"
        )
    if not any(x["decision"] == "仅影子模拟" for x in result["observations"]):
        lines.append("没有同时满足入场和工具条件的机会。")
    for rec in result["observations"]:
        row = rec["basis"]
        amount = row["turnover_pct"]
        lines.append(
            f"{row['name']} ({row['code']}) 相对{row['strength']}。"
            f"5 日 {row['return5']}%, 相对沪深 300 ETF {row['edge5']} 个百分点, "
            f"20 日 {row['return20']}%, 相对 {row['edge20']} 个百分点。"
            f"日波动 {row['volatility_pct']}%, 最大回撤 {row['drawdown_pct']}%, "
            + (f"成交额较前 5 日变化 {amount}%。" if amount else "成交额缺数。")
        )
        lines.append(
            row["counter"]
            + "。"
            + (
                "核心持仓只预警。"
                if rec["held_proxy"]
                else "无个人持仓证据, 无法核实增量。"
                if rec["held_proxy"] is None
                else "当前快照未持有方向代理。"
            )
        )
        count_info = directory.get("counts", {}).get(row["code"])
        if count_info:
            matches = count_info["matched"]
            lines.append(
                f"名称初筛 {matches} 个, 核查 {matches - count_info['budget_excluded']} 个, "
                f"研究入围 {len(result['screen']['admitted'].get(row['code'], []))} 个。"
            )
        f = rec["candidate"]
        if f:
            shared = "、".join(f"{c} {v}%" for c, v in f["held_overlap"].items())
            lines.append(
                f"研究候选 {f['code']} {f['name']}, 跟踪 {f['target']}, "
                f"{f['period']} 前十合计 {f['concentration']}%, "
                f"与方向代理重合下限 {f['proxy_overlap']}%, 两期保留 {f['retained_names']} 只。"
                + f"近 5 日相对参照 {rec['candidate_vs_reference_pp']} 个百分点。"
                + ("在样本持仓及观察池外。" if f["outside"] else "")
                + (
                    f"与已知持仓的披露重合下限为 {shared}。"
                    if f["held_overlap"]
                    else "持仓穿透增量未知。"
                )
            )
        if rec.get("price_control"):
            control = rec["price_control"]
            lines.append(
                f"{control['basis']}。{control['start']} 至 {control['end']} "
                f"{control['principal']} 元毛变动 {control['gross_cny']} 元。"
            )
        if row["signals"]:
            lines.append(
                "、".join(
                    "突破跟随" if x == "breakout" else "回调后重新走强" for x in row["signals"]
                )
                + "进入研究。"
            )
        lines.append(
            f"{rec['decision']}。来源 {', '.join(row['sources'])}"
            + (f", {f['source']} 及两季持仓。" if f else "。")
        )
    lines.extend(
        [
            "下一共同收盘复核 5 日相对强弱、披露与可买性。突破或回调重强仅有效 5 个交易日。",
            "假设初亏 15% 或连续两日低于 20 点均线失效, "
            "盈利 20% 起移动止盈或分批兑现, 最长 60 个交易日。",
            "价格变化不能证实资金流或因果。场内价格与场外净值分开, 核心仓只预警, 未产生实盘指令。",
        ]
    )
    if result["gaps"] or m["gaps"]:
        lines.append(
            f"WARNING 来源或覆盖缺项 {len(result['gaps']) + len(m['gaps'])} 项, 详见 JSON。"
        )
    lines.extend(review_lines(result))
    return "\n".join(lines)


def follow_public(result: Json, prior: Json | None, raw: Json, cut: datetime) -> None:
    """Carry first evidence forward. Later prices can only inform a price comparison."""
    review = result.setdefault("review", {"trials": []})
    previous = (prior or {}).get("review", {}).get("trials", [])
    paths, _ = visible(raw, cut)

    def key(trial: Json) -> tuple[str, str, str]:
        signal = trial["signal"]
        return signal["day"], signal["code"], signal["fund"]["proxy"]

    saved = {key(t): dict(t) for t in previous}
    counts = {"new": 0, "tracking": 0, "archived": 0}
    for t in review["trials"]:
        saved.setdefault(key(t), t)
    known = {key(t) for t in previous}
    for k, t in saved.items():
        day, code, _ = k
        signal = t["signal"]
        if k not in known:
            t["first_snapshot"] = result["snapshot"]
            t["first_cutoff"] = result["cutoff"]
        path = paths.get(code, {})
        # Keep the reference sessions already observed, even if a new public
        # snapshot is shorter. Once known, the end date never shifts again.
        horizon = signal["rules"]["horizon"]
        end = t.get("evaluation_end")
        if not end:
            sessions = sorted(
                set(t.get("evaluation_sessions", []))
                | {d for d in paths.get(REFERENCE, {}) if d > day}
            )[:horizon]
            t["evaluation_sessions"] = sessions
            end = sessions[-1] if len(sessions) == horizon else None
            t["evaluation_end"] = end
        status = "new" if k not in known and day == str(cut.date()) else "tracking"
        unavailable = not path or result["market"].get("blocked")
        if end or unavailable:
            status = "archived"
        target = end or (t["evaluation_sessions"][-1] if t["evaluation_sessions"] else None)
        control = t.get("price_control", {})
        if target and signal.get("tool_quotes"):
            if target in path and (end or not unavailable):
                start = D(signal["tool_quotes"][-1]["price"])
                change = D(path[target]["price"]) / start - 1
                gross = money(STAKE * change)
                if (
                    control.get("through") != target
                    or control.get("price") != path[target]["price"]
                ):
                    if end and control.get("through") == end and prior:
                        t["supersedes_record"] = prior.get("record")
                    t["price_control"] = {
                        "through": target,
                        "price": path[target]["price"],
                        "gross_cny": gross,
                        "basis": "仅价格对照, 假设信号收盘等值 2000 元, 未计费用分红, 非成交",
                        "known_at": path[target]["known_at"],
                    }
                t.pop("gap_on", None)
            elif control.get("through") != target:
                t["gap_on"] = target
        # R1 also archives temporarily unavailable trials. Only a priced end is final.
        t["evaluation_status"] = (
            "matured"
            if end and t.get("price_control", {}).get("through") == end
            else "missing"
            if unavailable or t.get("gap_on")
            else "tracking"
        )
        counts[status] += 1
        t["tracking_status"] = status
    trials = sorted(
        saved.values(), key=lambda t: ("new", "tracking", "archived").index(t["tracking_status"])
    )
    review.update(
        trials=trials,
        counts=counts,
        stats=summary(trials),
        status="仅跟踪价格, 不追认申请" if trials else "无可验证历史信号",
    )


def review_lines(result: Json) -> list[str]:
    lines: list[str] = []
    counts = result.get("review", {}).get("counts")
    if counts:
        lines.append(
            f"今日新增 {counts['new']} 个, 既有跟踪 {counts['tracking']} 个, "
            f"已归档 {counts['archived']} 个。"
        )
    trials = result.get("review", {}).get("trials", [])
    if trials:
        lines.append(
            f"独立信号 {len(trials)} 个, 不可执行 {sum(bool(t['blocked']) for t in trials)} 个。"
        )
        for t in trials[:3]:
            s = t["signal"]
            modes = "/".join("突破跟随" if x == "breakout" else "回调重强" for x in s["modes"])
            lines.append(
                f"{s['day']} {s['code']} {modes}。不参与保留 {t['cash_control']} 元。"
                + (t["blocked"] or "")
            )
            if t.get("tracking_status"):
                labels = {"new": "今日新增", "tracking": "既有跟踪", "archived": "已归档"}
                lines.append(
                    f"{labels[t['tracking_status']]}。首查 {t.get('first_cutoff', '未知')}。"
                )
            if t.get("evaluation_end"):
                label = "已到期评价" if t["evaluation_status"] == "matured" else "到期待补数"
                lines.append(f"固定评价日 {t['evaluation_end']}, {label}。")
            elif t.get("evaluation_status") == "missing":
                lines.append("暂缺资料, 未确认到期。")
            if t.get("price_control"):
                control = t["price_control"]
                lines.append(
                    f"{control['basis']}。截至 {control['through']} "
                    f"毛变动 {control['gross_cny']} 元。"
                )
            if t.get("gap_on"):
                lines.append(f"{t['gap_on']} 缺数或冲突, 未更新依赖项。")
            if "foregone_gross_cny" in t:
                lines.append(
                    f"放弃后 60 日毛变动折合 {t['foregone_gross_cny']} 元, 不计为实际损益。"
                )
            comparison = t.get("tools", {})
            if comparison:
                values = comparison["end_cny"]
                labels = {
                    "hold": "持有",
                    "new_only": "只调新增",
                    "replace_part": "部分替换",
                    "exit_cash": "留现",
                }
                for route, label in labels.items():
                    value = (
                        values[route] + " 元" if route in values else comparison["reasons"][route]
                    )
                    lines.append(f"组合期末{label} {value}。")
            for r in t["runs"]:
                style = "移动止盈" if r["style"] == "dynamic" else "分批兑现"
                lines.append(
                    f"{style} 单笔净变动 {r['net_cny']} 元, 费用 {r['fees']} 元, "
                    f"模拟账户最大回撤 {r['drawdown_pct']}%, {r['status']}。"
                    + ("窗口未满。" if not r["horizon_complete"] and not r["exit_blocked"] else "")
                )
                for blocked in r["blocked_orders"]:
                    lines.append(
                        f"{blocked['day']} {blocked['units']} 份退出受阻, "
                        f"{blocked['reason']}。此笔未成交, 该路径不计翻倍样本。"
                    )
                for order in r["exits"]:
                    phase = order["review_on"] or "未满 20 日, 阶段值"
                    progress = order["progress"]
                    lines.append(
                        f"{order['signal']} {order['reason']}, {order['pricing']} 计价, "
                        f"复核 {phase}, 纯价格反弹 {progress['price_rebound_cny']} 元, "
                        f"退出费 {order['fee']} 元, 相对持有净差 {progress['net_vs_hold_cny']} 元。"
                        + ("期末继续持有更优。" if order["wrong_20"] else "")
                    )
    return lines


def brief(
    end: date,
    root: Path,
    quotes: Path | None = None,
    personal: Path | None = None,
    previous: Path | None = None,
    provider: Provider | None = None,
) -> Json:
    now = datetime.now(LOCAL)
    prior = load(previous) if previous else None
    if quotes:
        raw = load(quotes)
        cut = min(clock(raw["captured_at"]), datetime.combine(end, time.max, LOCAL))
        if raw["mode"] == "PUBLIC" and clock(raw["captured_at"]) > cut:
            raise ValueError("不能使用事后目录回填历史观察")
    else:
        if end != now.date():
            raise ValueError("历史查询需要当时快照")
        source = provider or Feed(root)
        raw = source.market(end)
        leaders = sense(raw, datetime.now(LOCAL))["leaders"]
        if leaders:
            source.discover(raw, [r["code"] for r in leaders], end)
        cut = datetime.now(LOCAL)
        raw["captured_at"] = cut.isoformat()
    portfolio = (
        context(personal, cut.date())
        if personal
        else raw.get("sample", {})
        if raw["mode"] == "SYNTHETIC"
        else {}
    )
    if prior and (clock(prior["cutoff"]) > cut or prior["mode"] != raw["mode"]):
        raise ValueError("历史检查类型或时间不符")
    result = observation(raw, cut, portfolio)
    evidence_id = version_key(raw)
    result["evidence_id"] = evidence_id
    result["snapshot"] = str(root / "snapshots" / (evidence_id + ".json"))
    save_once(Path(result["snapshot"]), raw)
    if raw["mode"] == "PUBLIC":
        follow_public(result, prior, raw, cut)
    signals = [(item, evidence_id) for item in result["observations"]]
    for t in result.get("review", {}).get("trials", []):
        first = Path(t["first_snapshot"]).stem if "first_snapshot" in t else evidence_id
        signals.append((t["signal"], first))
    for signal, first in signals:
        identity = signal
        if raw["mode"] == "PUBLIC":
            identity = {k: signal.get(k) for k in ("day", "direction", "code", "rules")}
            identity["proxy"] = signal.get("fund", {}).get("proxy")
        key = version_key({"mode": raw["mode"], "signal": identity})
        save_once(
            root / "signals" / (key + ".json"),
            {"mode": raw["mode"], "signal": signal, "first_snapshot": first},
        )
    if prior:
        result["change"] = classify(
            {"id": version_key(result["observations"]), "through": result["market"].get("window")},
            {"id": version_key(prior["observations"]), "through": prior["market"].get("window")},
        )
    result["display_text"] = render(result)
    record_id = version_key({"result": result, "portfolio": portfolio})
    result["record"] = str(root / "records" / (record_id + ".json"))
    save_once(Path(result["record"]), result)
    return result
