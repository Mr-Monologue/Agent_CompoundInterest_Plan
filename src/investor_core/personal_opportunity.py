"""Join the on-demand public scan to dated personal evidence without changing positions."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from investor_core.personal_advice import version_key
from investor_core.personal_brief import Json, load, money
from investor_core.personal_discovery import LOCAL
from investor_core.personal_increment import analyse
from investor_core.personal_scan import adjusted, collect
from investor_core.research_brief import INDEXES, PublicResearch


def _known(row: Json, end: date) -> bool:
    when = datetime.fromisoformat(row["checked_at"])
    return (
        when.utcoffset() is not None
        and when.astimezone(LOCAL).date() <= end
        and row.get("published", str(end)) <= str(end)
        and row.get("period", str(end)) <= str(end)
    )


def classify(current: Json, prior: Json) -> str:
    if not prior:
        return "首次核验"
    if {k: v for k, v in current.items() if k != "digest"} == {
        k: v for k, v in prior.items() if k != "digest"
    }:
        return "无实质变化"
    if (
        current.get("period") == prior.get("period")
        and current.get("digest")
        and current["digest"] == prior.get("digest")
        and current.get("holdings") != prior.get("holdings")
    ):
        return "原件解析订正, 不能认作调仓"
    if (
        current.get("through") == prior.get("through")
        and prior.get("late")
        and set(current.get("late", [])) < set(prior["late"])
    ):
        return "迟到净值补齐"
    if any(
        s and prior.get("status", {}).get(c) and prior["status"][c] != s
        for c, s in current.get("status", {}).items()
    ):
        return "渠道条件变化, 复核公告生效日"
    if current.get("through") == prior.get("through"):
        return "同一期间资料更新, 未认定新事件"
    return "新观察区间"


def exposures(raw: Json, spec: Json, portfolio: Json, codes: list[str]) -> Json:
    period = spec["period"]
    names: dict[str, list[str]] = {}
    conflicts = []
    for fund, data in portfolio["funds"].items():
        if data["period"] != period:
            continue
        for row in data["positions"]:
            names.setdefault(row["code"], []).append(fund)
        src = data.get("position_source")
        live = raw.get("top", {}).get(src)
        if live and live["period"] == period:
            saved = {i["code"]: Decimal(i["pct_nav"]) for i in data["positions"]}
            if saved != {i["code"]: Decimal(i["pct_nav"]) for i in live["rows"]}:
                conflicts.append(src)
    result: Json = {}
    for code in codes:
        report = spec["reports"].get(code, {})
        if not report or report["period"] != period:
            continue
        financial = Decimal(report["finance"])
        manufacturing = Decimal(report["manufacturing"])
        legs = [(code, Decimal(1))]
        if report.get("target"):
            weight = Decimal(report["target_pct"]) / 100
            legs.append((report["target"], weight))
            financial += weight * Decimal(report["target_finance"])
            manufacturing += weight * Decimal(report["target_manufacturing"])
        shared: Json = {}
        missing = []
        covered = Decimal(0)
        for source, ratio in legs:
            position = raw.get("top", {}).get(source)
            if not position or position.get("period") != period:
                missing.append(source)
                continue
            for item in position["rows"]:
                security = item["code"]
                covered += ratio * Decimal(item["pct_nav"])
                others = sorted(set(names.get(security, [])) - {code})
                if others:
                    shared[security] = {"name": item["name"], "also_in": others}
        result[code] = {
            "financial_pct": money(financial),
            "manufacturing_pct": money(manufacturing),
            "finance_cny": money(financial * Decimal(str(spec["allocation"]["002340"])) / 100),
            "manufacturing_cny": money(
                manufacturing * Decimal(str(spec["allocation"]["002340"])) / 100
            ),
            "known_top_pct": money(covered) if len(missing) < len(legs) else None,
            "missing_legs": missing,
            "shared": shared,
        }
    return {"period": period, "exposures": result, "disagreements": conflicts}


def retain(raw: Json, prior: Json) -> None:
    """Carry successful same-day public observations only, never restamp a failed feed."""
    if not prior or prior["end"] != raw["end"] or prior["checked_at"] > raw["checked_at"]:
        return
    for failure in raw["errors"]:
        kind, _, code = failure.partition("/")
        if kind == "directory" and prior.get("listing", {}).get("listed"):
            raw["listing"] = prior["listing"]
        elif code in prior.get(kind, {}):
            raw.setdefault(kind, {})[code] = prior[kind][code]
        else:
            continue
        raw.setdefault("retained", {})[failure] = prior.get("retained", {}).get(
            failure, prior["checked_at"]
        )


def summary(raw: Json, spec: Json, portfolio: Json, panel: Json, previous: Json) -> Json:
    end = date.fromisoformat(raw["end"])
    if (
        not _known(raw, end)
        or panel["observed_on"] > str(end)
        or portfolio["compiled_on"][:10] > str(end)
    ):
        raise ValueError("资料取得日晚于观察日")
    spec = spec.copy()
    for group in ("reports", "announcements"):
        spec[group] = {
            c: v
            for c, v in spec[group].items()
            if _known(v, end)
            and v["checked_at"] <= raw["checked_at"]
            and v.get("effective", "") <= str(end)
        }
    listing = raw["listing"]
    candidates = {v["A"]: k + "A" for k, v in listing["groups"].items() if "A" in v}
    selected = sorted(set(candidates) - set(spec["held"]) - set(spec["watch"]))
    codes = sorted(candidates)
    values = analyse(raw, spec, panel, codes)
    positions = exposures(raw, spec, portfolio, ["002340", *codes])
    friday = end - timedelta(days=(end.weekday() - 4) % 7)
    start = friday - timedelta(days=7)
    moves: Json = {}
    late = []
    universe = list(dict.fromkeys(["040046", "016452", *spec["held"], *spec["watch"], *codes]))
    for code in [*INDEXES, *universe]:
        if code in INDEXES:
            idx = raw.get("index", {}).get(code, {})
            series = {r["date"]: Decimal(r["close"]) for r in idx.get("observations", [])}
            if idx.get("status") == "SOURCE_CONFLICT":
                series = {}
        else:
            try:
                series = adjusted(raw["nav"][code], raw["div"][code])
            except (ValueError, ArithmeticError, KeyError):
                series = {}
        if str(friday) in series and str(start) in series:
            moves[code] = money((series[str(friday)] / series[str(start)] - 1) * 100)
        elif code in {"040046", "016452"}:
            late.append(code)
    status = {c: v["terms"]["申购状态"] for c, v in raw.get("fees", {}).items()}
    conflicts = [
        c for c, v in spec["announcements"].items() if c in status and status[c] != v["state"]
    ]
    for c, record in spec["announcements"].items():
        if record["checked_at"][:10] == str(end):
            status.setdefault(c, record["state"])
    status = {c: status.get(c) for c in universe}
    key = {
        "through": str(friday),
        "moves": moves,
        "late": late,
        "status": status,
        "conflicts": conflicts,
        "period": spec["period"],
        "holdings": positions,
        "digest": version_key({c: v["source"]["sha256"] for c, v in raw.get("top", {}).items()}),
        "terms": {c: v["terms"] for c, v in raw.get("fees", {}).items() if c in status},
        "increment": values["increment"],
    }
    state = classify(key, previous.get("facts", {}))
    prior_success = previous.get("last_success", {}).copy()
    for category in ("nav", "div", "top", "fees", "index"):
        for c, value in raw.get(category, {}).items():
            source = value.get("source") or value["sources"][0]
            if source["retrieved_at"][:10] > str(end) or any(
                r["date"] > str(end) for r in value.get("observations", [])
            ):
                raise ValueError("公开资料晚于截止日")
            prior_success[category + "/" + c] = source["retrieved_at"]
    allocation = spec["allocation"]
    amount = allocation["002340"]
    lines = []
    focus = next((c for c in selected if c in values["increment"]), None)
    if focus:
        example = values["increment"][focus]
        tests = example["tests"]
        plans = example["plans"]
        lines.append(
            f"{candidates[focus]}({focus})提供另一种红利敞口。只改002340新增{amount}元, "
            f"历史期末差 {plans['只换新增']['vs_original_cny']} 元, 滚动一年领先"
            f"{tests['rolling_12m_wins']}/{tests['windows']}。"
        )
        lines.append(
            "同本金期末值 "
            + "、".join(
                name + " " + plans[name]["end_cny"] + " 元"
                for name in ("原安排", "只换新增", "各半", "留现金")
            )
            + "。差额按未舍入值计算。分两次相对分两次原安排差 "
            + example["staged_gap_cny"]
            + " 元。"
        )
        terms = raw.get("fees", {}).get(focus, {}).get("terms", {})
        if terms:
            lines.append(
                f"公开渠道起购 {terms.get('申购起点') or '未知'}, 日限额 "
                f"{terms.get('日累计申购限额') or '未知'}, 申购费率 "
                f"{terms.get('购买手续费' + chr(65306)) or '未知'}。本人条件另核。"
            )
        sector = positions["exposures"].get(focus)
        base = positions["exposures"].get("002340")
        if sector and base:
            common = "、".join(i["name"] for i in sector["shared"].values()) or "未核实"
            lines.append(
                f"{spec['period']} 披露, {amount}元中制造业约从 {base['manufacturing_cny']} "
                f"变为 {sector['manufacturing_cny']} 元, 金融业从 {base['finance_cny']} "
                f"变为 {sector['finance_cny']} 元。可见同股 {common}。前十仅部分覆盖。"
            )
        lines.append("不据此换仓。若本人可买且扣费后跨区间仍改善、能接受金融集中, 再比较新增。")
    else:
        lines.append("本次未找到具备完整共同区间的新系列, 保留原安排, 先补数据。")
    alerts = []
    if conflicts:
        alerts.append("渠道来源冲突 " + "/".join(conflicts) + ", 核实生效日和本人受理前不分配。")
    if positions["disagreements"]:
        alerts.append(
            "同季持仓来源不一致 " + "/".join(positions["disagreements"]) + ", 以原件复核。"
        )
    if raw.get("index", {}).get("sh000001", {}).get("status") == "SOURCE_CONFLICT":
        alerts.append("市场来源冲突, 暂停比较指数。")
    if late:
        alerts.append("人民币QDII缺共同终点 " + "/".join(late) + ", 不补值或二次折汇。")
    if benchmark := spec["reports"].get("002340", {}).get("benchmark"):
        lines.append(benchmark + " 需区分基准生效前后的归因。")
    lines.append(
        f"{start} 至 {friday}, 上证综指 {moves.get('sh000001', '未知')}%, "
        f"医疗主题持仓003096 {moves.get('003096', '未知')}%, "
        f"002340 {moves.get('002340', '未知')}%。主题基金不代表全行业。"
        "一周表现不能验证选股能力, 下一步核现行基准下多期扣费贡献。"
    )
    lines.append(
        "纳指共享预算。"
        + ", ".join(c + " 公开渠道" + (status.get(c) or "待核") for c in ("040046", "016452"))
        + "。核本人额度、起购和费用后再决定, 恢复开放也不自动切换。"
    )
    scope = (
        f"公开目录 {listing['listed'] or '未取得'} 个份额, 筛选境内人民币中证红利低波指数及联接, "
        f"{len(listing['groups'])} 系列, {sum(map(len, listing['groups'].values()))} 份额。"
        "按A类做同口径研究, 其他风格、币种和本人交易条件未扫描。"
    )
    if values.get("dates"):
        scope += (
            f" {values['dates'][0]} 至 {values['dates'][-1]}, "
            f"{allocation['022463']}宽基、{allocation['000032']}信用债、"
            f"{allocation['cash']}现金和{amount}对照, "
            "名义现金, 除息日再投, 未计个人申赎费。重叠窗口非独立胜率。"
        )
    if raw["errors"] or values["gaps"]:
        scope += (
            f" {len(raw['errors'])} 项采集失败, 其中 {len(raw.get('retained', {}))} 项沿用原时间。"
        )
        scope += "、".join(f"{c} {v}" for c, v in values["gaps"].items())
    messages = [*lines, *alerts] if not conflicts else [*alerts, *lines]
    finding = "".join(messages)
    observation = {
        "window": [spec["start"], str(end)],
        "paths": {
            c: {r["date"]: r["nav"] for r in nav["observations"]}
            for c, nav in raw.get("nav", {}).items()
        },
        "facts": key,
        "sources": spec["reports"],
        "announcements": spec["announcements"],
        "input_id": version_key(raw),
        "allocation": allocation,
        "dividends": raw.get("div", {}),
        "quote_sources": {c: v.get("sources") for c, v in raw.get("nav", {}).items()},
        "finding": finding,
    }
    research = {
        "observation": observation,
        "observation_id": version_key(observation),
        "source": "天天基金目录、分红及净值, 季度报告与公告见随附来源索引。" + scope,
        "checked_at": raw["checked_at"],
        "finding": finding,
    }
    concise = [state + "。核实本人受理条件后再考虑新增。", *alerts, scope]
    return {
        "facts": key,
        "state": state,
        "last_success": prior_success,
        "held": spec["held"],
        "watch": spec["watch"],
        "theme": "制造业以外的现金分红风格, 需检查金融集中",
        "new_series": selected,
        "analysis": values,
        "research": research,
        "raw": raw,
        "display_text": "\n".join([state + "。" + messages[0], *messages[1:], "WARNING " + scope]),
        "weekly_text": "\n".join(
            concise if state == "无实质变化" else [state + "。" + finding, scope]
        ),
    }


def scan(packet: Path, end: date, replay: Path | None, prior: Path | None) -> Json:
    config = load(packet)
    root = packet.parent
    spec = load(root / config["discovery"])
    previous_path = prior or (root / spec["previous"] if spec.get("previous") else None)
    previous = load(previous_path) if previous_path else {}
    previous = previous.get("screen", previous)
    if previous and previous["raw"]["end"] > str(end):
        raise ValueError("未来观察不能作基线")
    if replay:
        saved = load(replay)
        raw = saved.get("screen", saved).get("raw")
        if not raw or raw["end"] != str(end):
            raise ValueError("需要同日公开采集包")
    else:
        raw = collect(spec, end, PublicResearch())
        retain(raw, previous.get("raw", {}))
    return summary(
        raw, spec, load(root / config["diagnosis"]), load(root / config["monthly_study"]), previous
    )
