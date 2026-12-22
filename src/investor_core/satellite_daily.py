"""S02 research-brief adapter. Only immutable shadow evidence is written."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal as D
from pathlib import Path
from typing import Protocol

from investor_core.personal_advice import save_once, version_key
from investor_core.personal_brief import Json, load
from investor_core.personal_discovery import LOCAL
from investor_core.personal_opportunity import classify
from investor_core.personal_weekly import impact
from investor_core.satellite_radar import RULES, candidates, clock, sense
from investor_core.satellite_replay import evaluate, gate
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
    if config.get("diagnosis"):
        diagnosis = load(packet.parent / config["diagnosis"])
        if diagnosis["compiled_on"] <= str(end):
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
        "holdings": holdings,
        "asof": snapshot["asof"],
    }


def observation(raw: Json, cut: datetime, portfolio: Json) -> Json:
    if raw["mode"] not in {"PUBLIC", "SYNTHETIC", "HISTORICAL"} or raw["reference"] != REFERENCE:
        raise ValueError("未知样本类型或参照")
    radar = sense(raw, cut)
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
        if raw.get("directory") and clock(raw["directory"]["known_at"]) <= cut
        else {},
        "observations": [],
    }
    if radar.get("blocked"):
        return result
    found = candidates(raw, radar, cut, portfolio)
    result["screen"] = found
    result["review"] = evaluate(raw, radar, portfolio)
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
        tool_block = gate(f, str(cut.date())) if f else "未核实映射、两季持仓及报价均齐备的工具"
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
        result["observations"].append({**record, "id": version_key(record)})
    return result


def render(result: Json) -> str:
    m = result["market"]
    kind = {"PUBLIC": "公开观察", "HISTORICAL": "历史回放", "SYNTHETIC": "合成验证"}[result["mode"]]
    lines = [f"{kind} · 截止 {result['cutoff']} · 仅影子研究"]
    if m.get("blocked"):
        return "\n".join([*lines, m["blocked"] + ", 无法判定。"])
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
    trials = result["review"]["trials"]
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
            if "foregone_gross_cny" in t:
                lines.append(
                    f"放弃后 60 日毛变动折合 {t['foregone_gross_cny']} 元, 不计为实际损益。"
                )
            comparison = t.get("tools", {})
            if comparison.get("end_cny"):
                values = comparison["end_cny"]
                lines.append(
                    f"组合期末持有 {values['hold']} 元, 只调新增 {values['new_only']} 元, "
                    f"部分替换 {values.get('replace_part', '不可行')}, "
                    f"留现 {values['exit_cash']} 元。"
                )
            for r in t["runs"]:
                style = "移动止盈" if r["style"] == "dynamic" else "分批兑现"
                lines.append(
                    f"{style} 单笔净变动 {r['net_cny']} 元, 费用 {r['fees']} 元, "
                    f"模拟账户最大回撤 {r['drawdown_pct']}%, {r['status']}。"
                    + ("窗口未满。" if not r["horizon_complete"] else "")
                )
                for order in r["exits"]:
                    lines.append(
                        f"{order['signal']} {order['reason']}, {order['pricing']} 计价, "
                        f"复核 {order['review_on'] or '未到期'}, 错过 {order['missed_cny']} 元。"
                        + ("期末继续持有更优。" if order["wrong_20"] else "")
                    )
    return "\n".join(lines)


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
    evidence_id = version_key({k: v for k, v in raw.items() if k not in {"usage", "captured_at"}})
    result["evidence_id"] = evidence_id
    result["snapshot"] = str(root / "snapshots" / (evidence_id + ".json"))
    save_once(Path(result["snapshot"]), raw)
    for signal in [
        *result["observations"],
        *(t["signal"] for t in result.get("review", {}).get("trials", [])),
    ]:
        key = version_key({"mode": raw["mode"], "signal": signal})
        save_once(
            root / "signals" / (key + ".json"),
            {"mode": raw["mode"], "signal": signal, "first_snapshot": evidence_id},
        )
    if prior:
        result["change"] = classify(
            {"id": evidence_id, "through": result["market"].get("window")},
            {"id": prior["evidence_id"], "through": prior["market"].get("window")},
        )
    result["display_text"] = render(result)
    record_id = version_key(
        {
            "evidence": evidence_id,
            "day": str(cut.date()),
            "rules": RULES,
            "portfolio": portfolio,
            "prior": prior["evidence_id"] if prior else None,
        }
    )
    result["record"] = str(root / "records" / (record_id + ".json"))
    save_once(Path(result["record"]), result)
    return result
