"""Request-driven S03 journal. One immutable commit per distinct observation."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from pathlib import Path
from uuid import uuid4

from investor_core.personal_advice import save_once, version_key
from investor_core.personal_brief import Json, load
from investor_core.personal_discovery import LOCAL
from investor_core.satellite_account import POLICY, project
from investor_core.satellite_daily import context, observation
from investor_core.satellite_radar import (
    RULES,
    at_cut,
    clock,
    gate,
    portfolio_at,
    price_only,
    sense,
)
from investor_core.satellite_replay import channel_at
from investor_core.satellite_sources import REFERENCE, Feed
from investor_core.satellite_value import report
from investor_core.shadow_entry import check_binding
from investor_core.shadow_forward import (
    admit,
    closing_data,
    four_weeks,
    verified,
    weekly_identity,
)
from investor_core.shadow_quality import supplement

DAILY = "今天市场有什么变化,有没有新机会,昨天的判断怎么样"
WEEK = "这周发现了什么、做对和做错了什么、相对不操作和定投差多少钱、下周最值得核查什么"


def lock_policy(raw: Json, cut: datetime) -> Json:
    plan = raw.get("shadow_plan", {}) if raw["mode"] != "PUBLIC" else {}
    if plan and (not plan.get("known_at") or not at_cut(plan, cut)):
        plan = {}
    ranks = plan.get("priority", []) if raw["mode"] == "SYNTHETIC" else []
    if len(set(ranks)) != len(ranks):
        raise ValueError("模拟排序重复")
    regular = plan.get("regular")
    if regular:
        f = raw.get("original", {})
        t = f.get("terms")
        amount = D(str(regular["amount"]))
        if amount <= 0 or regular["dates"] != sorted(set(regular["dates"])):
            raise ValueError("定投预算无效")
        if (
            regular["code"] != f.get("code")
            or not at_cut(f, cut)
            or not t
            or not at_cut(t, cut)
            or gate({**f, "price_only": price_only(raw, f["code"])}, str(cut.date()), amount)
        ):
            regular = None
        else:
            regular = {**regular, "instrument": f}
    return {**POLICY, "priority": ranks, "dca": regular, "plan_at": plan.get("known_at")}


def open_book(root: Path) -> tuple[Json, Json]:
    """Atomic append-only index lives outside the account, so a lost directory is detectable."""
    index = root.parent / ("." + root.name + "-s03-index")
    commits = sorted(index.glob("*.json"))
    records = {
        p.relative_to(root / "records").with_suffix("").as_posix()
        for p in (root / "records").rglob("*.json")
    }
    indexed = [load(p).get("id") for p in commits]
    if commits and (
        any(p.name != f"{i:08}.json" for i, p in enumerate(commits, 1))
        or len(set(indexed)) != len(commits)
        or records != set(indexed)
    ):
        raise ValueError("研究断档, 索引与记录不一一对应或存在分叉")
    if not commits:
        if (root / "records").exists() and not (root / "initial.json").exists():
            raise ValueError("研究断档, 缺少账户标识")
        if (root / "initial.json").exists() and not (index / "pending").exists():
            raise ValueError("研究断档, 缺少索引, 不自动重开")
        if (index / "pending").exists() and not (root / "initial.json").exists():
            raise ValueError("研究断档, 首次写入中断, 请恢复初始账户")
        if (index / "pending").exists():
            initial = load(root / "initial.json")
            if load(index / "pending") != {"initial": version_key(initial)} or len(records) > 1:
                raise ValueError("研究断档, 无效的首笔事务")
            if records:
                key = next(iter(records))
                pending = load(root / "records" / (key + ".json"))
                if (
                    version_key(pending) != key
                    or pending["result"]["sequence"] != 1
                    or pending["state"]["initial"] != version_key(initial)
                    or pending["result"]["previous"] is not None
                ):
                    raise ValueError("研究断档, 首笔记录不一致")
        return {}, {}
    head = load(commits[-1])
    try:
        value = load(root / "records" / (head["id"] + ".json"))
        initial = load(root / "initial.json")
        if version_key(value) != head["id"] or value["state"]["account"] != initial["account"]:
            raise ValueError("研究断档, 账户记录不一致")
        if version_key(initial) != value["state"]["initial"]:
            raise ValueError("事前规则已改变")
        result = value["result"]
        if result["sequence"] != len(commits) or result["mode"] != initial["mode"]:
            raise ValueError("研究断档, 索引与账户不符")
        stored = root / "reports" / Path(result["record"].replace(chr(92), "/")).name
        if save_once(stored, result) != result:
            raise ValueError("研究断档, 报告被修改")
        evidence = load(root / "snapshots" / (value["result"]["evidence_id"] + ".json"))
        if version_key(evidence) != value["result"]["evidence_id"]:
            raise ValueError("证据已改变")
    except OSError as exc:
        raise ValueError("研究断档, 请恢复原账户、索引和证据, 不自动重开") from exc
    return value["state"], value["result"]


def publish(root: Path, state: Json, result: Json) -> None:
    index = root.parent / ("." + root.name + "-s03-index")
    value = {"state": state, "result": result}
    key = version_key(value)
    save_once(root / "records" / (key + ".json"), value)
    pointer = {"id": key}
    if save_once(index / f"{result['sequence']:08}.json", pointer) != pointer:
        raise ValueError("已有新版本, 请重新读取")


def live(root: Path, state: Json, end: date) -> Json:
    feed = Feed(root)
    raw = feed.market(end)
    supplement(feed, raw, end)
    radar = sense(raw, datetime.now(LOCAL))
    if radar["leaders"]:
        feed.discover(raw, [r["code"] for r in radar["leaders"]], end)
        # Only previously public instruments. Never query a private holding.
        for code in sorted(set(state.get("public_watch", {})) - raw["paths"].keys()):
            raw["paths"][code] = feed.prices(code, end)
    raw["usage"] = {
        **raw.get("usage", {}),
        "requests": feed.calls,
        "hits": feed.hits,
        "limit": feed.limit,
        "cost": "公开只读, 未采购",
        "timeout_s": 15,
    }
    raw["captured_at"] = datetime.now(LOCAL).isoformat()
    return raw


def quote_basis(raw: Json, code: str) -> str:
    series = raw["paths"][code]
    if price_only(raw, code):
        return "ETF_PRICE_ONLY"
    # visible() requires distributions and reinvests UNIT_NAV before ingestion.
    basis = series.get("basis", "TOTAL_RETURN")
    return "TOTAL_RETURN" if basis == "UNIT_NAV" else str(basis)


def continuous_nav(state: Json, code: str, path: Json, start: str) -> None:
    """Reinvest each ex-date once on the journal scale, independent of the feed window."""
    marks = state["marks"][code]
    history = {d: row for d, row in marks.items() if "unit_nav" in row}
    for day, row in path.items():
        if day >= start and (
            day not in history or clock(row["known_at"]) >= clock(history[day]["known_at"])
        ):
            history[day] = row
    factor = D(1)
    reinvest: Json = {}
    for day, row in sorted(history.items()):
        nav = D(str(row["unit_nav"]))
        cash = D(str(row["distribution"]))
        if cash:
            ratio = 1 + cash / nav
            factor *= ratio
            reinvest[day] = str(ratio)
        # Every immutable fill carries the ex-date factors known at that receipt.
        updated = {**row, "price": str(nav * factor), "reinvest": reinvest.copy()}
        # Revalue later marks on correction. Never amend a fill or an earlier decision view.
        if day in path:
            path[day] = updated
        elif day in marks:
            marks[day] = updated


def ingest_prices(state: Json, raw: Json, paths: Json, cut: datetime, timely: bool) -> None:
    days = state["days"]
    today = str(cut.date())
    for code, path in paths.items():
        marks = state["marks"].setdefault(code, {})
        fills = state["fills"].setdefault(code, {})
        basis = quote_basis(raw, code)
        if raw["paths"][code].get("basis") == "UNIT_NAV":
            continuous_nav(state, code, path, days[0])
        for d in path:
            if d < days[0] or d > days[-1]:
                continue
            point = {**path[d], "basis": basis}
            if basis != "TOTAL_RETURN" and d in fills:
                # A price-only feed cannot restate a verified historical total return.
                continue
            if d in marks and clock(point["known_at"]) < clock(marks[d]["known_at"]):
                continue
            marks[d] = point
            if basis != "TOTAL_RETURN":
                state.setdefault("price_observations", {}).setdefault(code, {}).setdefault(d, point)
            # Missing observations first received later must not drive an old exit.
            if basis == "TOTAL_RETURN":
                fills.setdefault(d, {**point, "known_at": cut.isoformat()})
            if d in state["invalid"].get(code, []):
                state["invalid"][code].remove(d)
        if (
            timely
            and today in path
            and today not in state["decisions"]
            and not state["calendar_gaps"]
            and not state["calendar_conflicts"]
            and basis == "TOTAL_RETURN"
        ):
            state["decision_days"].setdefault(code, []).append(today)


def settle_prices(state: Json, raw: Json, radar: Json, cut: datetime) -> None:
    """An off-cycle receipt can only supply outstanding day/instrument pairs."""
    paths: Json = {}
    for day, missing in (
        *state.get("pending_valuation", {}).items(),
        *state.get("tracking_nav", {}).items(),
    ):
        if raw["admission"].get("locked_day", day) != day:
            continue
        for code, basis in missing.items():
            point = radar["paths"].get(code, {}).get(day)
            if not point or raw["paths"][code]["basis"] != basis or code in radar["gaps"]:
                continue
            if day in state["fills"].get(code, {}):
                continue
            paths.setdefault(code, {})[day] = point
    if not paths:
        raise ValueError("没有可确认的待披露净值")
    ingest_prices(state, raw, paths, cut, False)


def ingest(state: Json, raw: Json, radar: Json, cut: datetime, timely: bool) -> None:
    today = str(cut.date())
    days = state["days"]
    if not days and not timely:
        return
    sessions = [d for d in radar["sessions"] if d < today or timely]
    if not days:
        days.append(today)
    extra = [d for d in sessions if d > days[-1]]
    if extra and days[-1] not in sessions and sessions[0] > days[-1]:
        raise ValueError("研究断档, 需补入覆盖上次端点的参照日历")
    # A weekday without *any* quotes still needs evidence of closure.
    # Only the unverified suffix may gain sessions. Older journals may have
    # settled orders past an undetected hole: keep their calendar immutable.
    holidays = state.setdefault("holidays", [])
    holidays[:] = sorted(set(holidays).union(raw.get("holidays", [])))
    pending = state.get("calendar_gaps", [])
    locked = pending[0] if pending else days[-1]
    additions = {d for d in sessions if d >= locked and d not in holidays}
    days[:] = sorted(set(days) | additions)
    missing = set()
    cursor = date.fromisoformat(days[0])
    end = date.fromisoformat(days[-1])
    while cursor < end:
        if cursor.weekday() < 5:
            missing.add(str(cursor))
        cursor += timedelta(days=1)
    missing.difference_update(days, holidays)
    state["calendar_gaps"] = sorted(d for d in missing if d >= locked)
    state["calendar_conflicts"] = sorted(
        {d for d in missing if d < locked}
        | set(days).intersection(holidays)
        | set(state.get("calendar_conflicts", [])).intersection(
            holidays, state["marks"].get(REFERENCE, {})
        )
        | {d for d in sessions if days[0] <= d <= locked and d in holidays}
    )
    if raw["mode"] == "PUBLIC":
        watch = state.setdefault("public_watch", {})
        for f in raw.get("funds", []):
            watch[f["code"]] = today
        if len(days) > RULES["horizon"]:
            state["public_watch"] = {
                c: d for c, d in watch.items() if d >= days[-RULES["horizon"] - 1]
            }
    ingest_prices(state, raw, radar["paths"], cut, timely)
    for code, series in raw["paths"].items():
        for d in series.get("conflicts", []):
            if d in days and d not in state["invalid"].setdefault(code, []):
                state["invalid"][code].append(d)
    first_close = timely and today not in state["decisions"]
    if first_close or today in state["decisions"]:
        scheduled = [leg["instrument"] for leg in raw.get("shadow_plan", {}).get("weekly", [])]
        for f in [*raw.get("funds", []), raw.get("original"), *scheduled]:
            if not f or not at_cut(f, cut):
                continue
            t = f.get("terms")
            if t and not at_cut(t, cut):
                continue
            changes = state["channels"].setdefault(f["code"], {})
            if first_close:
                changes[today] = t
                changes[today] = channel_at(changes, today, {})
            elif t and t.get("known_at"):
                # Do not replace the date-keyed first decision. A later receipt
                # is visible to subsequent sessions, including a missed one.
                received = cut.isoformat()
                prior = changes.get(received)
                if not prior or clock(t["known_at"]) >= clock(prior["known_at"]):
                    changes[received] = t
    if first_close:
        # The first close owns the exit decision. A later correction may
        # change valuations and future decisions, never this information set.
        for code in {s["code"] for s in state["signals"]}:
            state.setdefault("views", {}).setdefault(code, {})[today] = {
                d: point["price"]
                for d in days[-(RULES["horizon"] + 1) :]
                if (point := state["marks"].get(code, {}).get(d))
                and point.get("basis", "TOTAL_RETURN") == "TOTAL_RETURN"
                and d not in state["invalid"].get(code, [])
            }


def decide(state: Json, brief: Json, radar: Json, today: str, ref: str) -> Json:
    found = brief["screen"]
    actions = []
    for r in radar["all"]:
        if not r["signals"]:
            continue
        for f in found["admitted"].get(r["code"], []):
            code = f["code"]
            identity = {"day": today, "code": code, "proxy": r["code"], "rules": state["initial"]}
            actions.append(
                {
                    **identity,
                    "id": version_key(identity),
                    "fund": f,
                    "modes": r["signals"],
                    "blocked": found["tools"][code]["blocked"]
                    or (
                        "参照日历冲突"
                        if state.get("calendar_gaps") or state.get("calendar_conflicts")
                        else None
                    ),
                    "allocation": {},
                    "start_price": radar["paths"][code][today]["price"],
                    "basis": r,
                    "rules": RULES,
                    "evidence": ref,
                    "cutoff": brief["cutoff"],
                    "evaluation": "信号后60个参照日价格, 计价后60日净额, 退出后20日复核",
                }
            )
    return {
        "day": today,
        "cutoff": brief["cutoff"],
        "evidence": ref,
        "version": state["initial"],
        "id": version_key({"policy": state["initial"], "day": today}),
        "signals": [s["id"] for s in actions],
        "orders": actions,
        "observations": brief["observations"],
        "alternatives": ["保留现金", "既有定投", "移动止盈", "分批兑现"],
        "holdings": brief.get("price_impact"),
        "core_alerts": [
            {"code": r["code"], "reason": r["strength"] + " " + r["return5"] + "%"}
            for r in radar["all"]
            if r["code"] in brief.get("held", [])
        ],
        "cash_control": RULES["principal"],
        "no_action": [x["decision"] for x in brief["observations"]] if not actions else [],
        "cost_basis": "下一共同收盘比较等值2000元的价格变化, 未计费用分红",
        "invalidation": RULES["invalidate"],
        "review": "下次共同收盘核对相对强弱、披露和可受理性",
    }


def run(
    root: Path,
    end: date,
    quotes: Path | None = None,
    personal: Path | None = None,
    weekly: bool = False,
    *,
    approved_packet: Json | None = None,
    portable: bool = False,
    restored_account: str | None = None,
) -> Json:
    root = root.resolve()
    state, previous = open_book(root)
    if weekly:
        if not previous:
            raise ValueError("无可回读账户, 未生成周报")
        return {**previous, "display_text": previous["weekly_text"]}
    if previous and not quotes and previous["mode"] != "PUBLIC":
        raise ValueError("禁止混用账户, 未联网")
    if previous and bool(personal) != previous.get("uses_personal", False):
        raise ValueError("请保持原账户持仓输入类型")
    if not quotes and end != datetime.now(LOCAL).date():
        raise ValueError("不能补造往日公开判断")
    if not quotes and not previous and not (root / "initial.json").is_file():
        raise ValueError("研究断档, 不能自动重开公开账户")
    if approved_packet is not None and (
        quotes
        or not previous
        or previous["mode"] != "PUBLIC"
        or not portable
        or restored_account != state["account"]
    ):
        raise ValueError("准入只适用于已恢复的真实账户")
    if state.get("admitted_plan") and approved_packet is None:
        raise ValueError("已准入账户缺少当日受保护数据, 暂停推进")
    if approved_packet is not None:
        check_binding(approved_packet, state["account"])
    receipt = bool(approved_packet and approved_packet.get("admission", {}).get("valuation_only"))
    if receipt and (not state.get("admitted_plan") or not state.get("days")):
        raise ValueError("没有已锁定的前瞻账户")
    settlement = None
    if receipt and approved_packet:
        settlement = approved_packet["admission"].get("locked_day", state["days"][-1])
        if settlement not in state["decisions"]:
            raise ValueError("没有对应日收盘判断")
    plan = (
        admit(
            approved_packet,
            datetime.now(LOCAL),
            settlement_day=settlement,
        )
        if approved_packet is not None
        else None
    )
    raw = (
        approved_packet
        if approved_packet is not None
        else load(quotes)
        if quotes
        else live(root, state, end)
    )
    cut = min(clock(raw["captured_at"]), datetime.combine(end, time.max, LOCAL))
    today = str(cut.date())
    mode = ("PUBLIC_REPLAY" if quotes else "PUBLIC") if raw["mode"] == "PUBLIC" else raw["mode"]
    if previous and (mode != previous["mode"] or cut < clock(previous["cutoff"])):
        raise ValueError("禁止混用账户或乱序写入")
    if raw["mode"] == "PUBLIC" and cut < clock(raw["captured_at"]):
        raise ValueError("事后公开目录不可前移")
    portfolio = (
        context(personal, cut.date())
        if personal
        else raw.get("sample", {})
        if mode == "SYNTHETIC"
        else {}
    )
    portfolio = portfolio_at(portfolio, cut)
    packet = {"raw": raw, "context": portfolio, "cutoff": cut.isoformat()}
    key = version_key(packet)
    if plan:
        raw = closing_data(raw, cut)
    radar = sense(raw, cut)
    # Admission and execution must agree on a recaptured stale channel.
    # Resolve a copy only; the immutable packet retains the source terms.
    funds = []
    for fund in raw.get("funds", []):
        terms = fund.get("terms")
        changes = state.get("channels", {}).get(fund["code"], {})
        if changes and terms and terms.get("known_at") and at_cut(terms, cut):
            effective = channel_at({**changes, today: terms}, today, {})
            fund = {**fund, "terms": effective}
        funds.append(fund)
    if plan:
        prior = state.get("admitted_plan")
        if prior and (
            ("weekly" in prior) != ("weekly" in plan)
            or (
                weekly_identity(prior) != weekly_identity(plan)
                if "weekly" in plan
                else any(prior[k] != plan[k] for k in ("code", "dates", "amount", "known_at"))
            )
        ):
            raise ValueError("既有定投约定不可更换")
        if not prior and today not in state["decisions"]:
            state["admitted_plan"] = {**plan, "start": today}
    brief = observation(
        {**raw, "funds": funds}, cut, portfolio, replay=False, approved_feed=bool(plan)
    )
    brief["held"] = portfolio.get("held", [])
    valuation = radar["sessions"][-1] if radar["sessions"] else None
    closed = cut.weekday() >= 5 or today in raw.get("holidays", [])
    timely = (
        not receipt
        and not closed
        and not radar.get("blocked")
        and valuation == today
        and cut.hour >= 15
    )
    status = (
        "收盘"
        if timely
        else radar.get("blocked")
        or (
            "休市"
            if cut.weekday() >= 5 or today in raw.get("holidays", [])
            else "收盘未到或披露迟到"
        )
    )
    if receipt:
        status = "估值确认"
    if not radar["sessions"] and raw.get("gaps"):
        status = "断网或行情不可用"
    if REFERENCE in radar["gaps"] and radar["gaps"][REFERENCE] == "来源冲突":
        status = "参照来源冲突"
    if not state:
        initial = save_once(
            root / "initial.json",
            {
                "account": uuid4().hex,
                "mode": mode,
                "policy": lock_policy(raw, cut),
                "opened_at": cut.isoformat(),
            },
        )
        if initial["mode"] != mode or clock(initial["opened_at"]) > cut:
            raise ValueError("未完成首条记录, 请恢复原输入")
        save_once(
            root.parent / ("." + root.name + "-s03-index") / "pending",
            {"initial": version_key(initial)},
        )
        state = {
            "account": initial["account"],
            "initial": version_key(initial),
            "policy": initial["policy"],
            "signals": [],
            "decisions": {},
            "days": [],
            "marks": {},
            "fills": {},
            "invalid": {},
            "decision_days": {},
            "channels": {},
            "events": [],
        }
    if any(state["policy"].get(k) != v for k, v in POLICY.items()):
        raise ValueError("规则版本不一致")
    # Use the eligible evidence, not a fetch timestamp or hidden future row,
    # as the idempotency key. The immutable snapshot keeps the original times.
    digest = version_key(
        {
            "today": today,
            "evidence_schema": "S03-R2",
            # Terms can change even when the instrument is absent from the screen.
            "channel_facts": {
                f["code"]: f["terms"]
                for f in raw.get("funds", [])
                if f.get("terms") and at_cut(f, cut) and at_cut(f["terms"], cut)
            },
            "status": status,
            "portfolio": portfolio,
            "holidays": raw.get("holidays", []),
            "quote_basis": {c: quote_basis(raw, c) for c in radar["paths"]},
            "paths": {
                c: {d: {k: v for k, v in row.items() if k != "known_at"} for d, row in path.items()}
                for c, path in radar["paths"].items()
            },
            "market": radar["all"],
            "gaps": [radar["gaps"], brief["gaps"]],
            "screen": brief.get("screen"),
            "directory": brief["directory"],
            "original": raw.get("original"),
            "plan": raw.get("shadow_plan"),
        }
    )
    if previous and digest == previous["digest"]:
        return previous
    current = state["decisions"].get(today)
    if receipt:
        settle_prices(state, raw, radar, cut)
    else:
        ingest(state, raw, radar, cut, timely)
    if (
        plan
        and not state.get("verified")
        and (state["calendar_gaps"] or state["calendar_conflicts"])
    ):
        raise ValueError("首个真实前瞻日存在未核实日历, 未计入")
    settling = bool(plan and current)
    proposal = decide(state, brief, radar, today, key) if timely and not settling else None
    if proposal and not current:
        state["decisions"][today] = proposal
        state["signals"].extend(proposal["orders"])
    category = "资料订正" if settling else "新判断" if proposal else status
    if current and settling:
        brief["observations"] = current["observations"]
    elif receipt:
        brief["observations"] = []
    if current and proposal:

        def choices(v: Json) -> list[object]:
            return [(s["code"], s["modes"], s["blocked"]) for s in v["orders"]]

        category = "判断变化" if choices(current) != choices(proposal) else "资料订正"
    state["events"].append({"day": today, "status": status, "kind": category, "evidence": key})
    account = project(state)
    tracking: Json = {"new": [], "ongoing": [], "due": []}
    for t in account.get("independent", []):
        phase = (
            "due"
            if t["control_end"]
            else "new"
            if t["signal"]["day"] == today and not current
            else "ongoing"
        )
        tracking[phase].append(t["id"])
    result: Json = {
        "tracking": tracking,
        "account_id": state["account"],
        "mode": mode,
        "uses_personal": bool(personal),
        "policy": state["policy"],
        "sequence": len(state["events"]),
        "cutoff": cut.isoformat(),
        "timezone": "Asia/Shanghai",
        "latency_calendar_days": (cut.date() - date.fromisoformat(valuation)).days
        if valuation
        else None,
        "data_version": raw.get("basis", "样本给定"),
        "valuation": valuation,
        "status": status,
        "change": category,
        "evidence_id": key,
        "snapshot": str(root / "snapshots" / (key + ".json")),
        "digest": digest,
        "simulation_only": True,
        "previous": previous.get("record"),
        "brief": brief,
        "projection": account,
        "calendar_gaps": state.get("calendar_gaps", []),
        "calendar_conflicts": state.get("calendar_conflicts", []),
        "basis_gaps": {
            c: [d for d, p in marks.items() if p.get("basis", "TOTAL_RETURN") != "TOTAL_RETURN"]
            for c, marks in state["marks"].items()
            if any(p.get("basis", "TOTAL_RETURN") != "TOTAL_RETURN" for p in marks.values())
        },
        "original": state["decisions"].get(today),
        "revision": proposal if current else None,
        "profile": "私有存储已恢复, 仅计准入日" if plan else "仅本地索引, 跨会话持久性未验证",
        "personal_execution": None,
    }
    report(result, state)
    if plan and not receipt:

        def tool_block(f: Json, amount: D | None = None) -> str | None:
            if today not in radar["paths"].get(f["code"], {}):
                return "缺少有效收盘报价"
            return gate(f, today, amount)

        regular_status: Json
        if "weekly" in plan:
            blocks = {
                leg["instrument"]["code"]: reason
                for leg in plan["weekly"]
                if (reason := tool_block(leg["instrument"], D(leg["amount"])))
            }
            regular_status = {
                "regular_due": cut.weekday() == plan["weekly_day"],
                "weekly_blocks": blocks,
            }
        else:
            regular_status = {
                "regular_due": today in plan["dates"],
                "regular_block": tool_block(raw["original"], D(plan["amount"])),
            }
        result["forward"]["admission"] = {
            "market": timely,
            **regular_status,
            "satellite_blocks": {f["code"]: tool_block(f) for f in funds},
            "comparable": {
                k: v.get("equity") is not None for k, v in result["comparison"]["paths"].items()
            },
        }
    if plan:
        verified(state, result, current is None and bool(proposal), True, raw)
    if state.get("verified"):
        valid = sorted(state["verified"])
        result["forward"].update(
            verified_start=valid[0],
            verified_days=len(valid),
            evidence=state["verified"],
            reason="仅计已确认四路径估值的按时首判",
            four_weeks=four_weeks(state, result),
        )
        result["profile"] = "私有存储已恢复, 仅计准入日"
    if portable:
        result["snapshot"] = f"shadow://snapshots/{key}.json"
    save_once(root / "snapshots" / (key + ".json"), packet)
    name = version_key(result) + ".json"
    result["record"] = "shadow://reports/" + name if portable else str(root / "reports" / name)
    if not previous:
        # A crash can leave a fully written first report before its index.
        pending_reports = list((root / "reports").glob("*.json"))
        if pending_reports:
            saved = load(pending_reports[0])
            if (
                len(pending_reports) != 1
                or {**saved, "record": result["record"], "snapshot": result["snapshot"]} != result
            ):
                raise ValueError("首笔未完成, 请恢复原输入")
            result = saved
            name = pending_reports[0].name
    save_once(root / "reports" / name, result)
    publish(root, state, result)
    if not previous:
        (root.parent / ("." + root.name + "-s03-index") / "pending").unlink(missing_ok=True)
    return result


def review_cash_lock(root: Path, account: str) -> Json:
    """Append a dependency review for a previously admitted cash-only first close."""
    state, last = open_book(root)
    if not account or state.get("account") != account or last.get("mode") != "PUBLIC":
        raise ValueError("需恢复原公开研究账户")
    if last["forward"].get("reviewed_at"):
        return last
    if not state.get("admitted_plan"):
        raise ValueError("未准入的账户禁止追认")
    day = state["admitted_plan"]["start"]
    decision = state["decisions"][day]
    evidence = decision["evidence"]
    snapshot = load(root / "snapshots" / (evidence + ".json"))
    raw = snapshot["raw"]
    check_binding(raw, account)
    if (
        version_key(snapshot) != evidence
        or raw["captured_at"] != decision["cutoff"]
        or decision["cutoff"][:10] != day
        or state["days"][-1] != day
        or last["valuation"] != day
        or state.get("verified")
        or set(state.get("pending_valuation", {})) != {day}
        or state["calendar_gaps"]
        or state["calendar_conflicts"]
        or last["forward"].get("dependency_rule")
    ):
        raise ValueError("只允许复核旧版已准入的首判")
    original = next(
        load(path)["result"]
        for path in (root / "records").glob("*.json")
        if load(path)["result"]["evidence_id"] == evidence
    )
    admission = original["forward"]["admission"]
    if (
        original["original"] != decision
        or original["status"] != "收盘"
        or not admission["market"]
        or not raw.get("admission", {}).get("live")
        or admission["regular_due"]
        or not all(admission["comparable"].values())
        or original["calendar_gaps"]
        or original["calendar_conflicts"]
        or day not in original["forward"]["pending_valuation"]
    ):
        raise ValueError("缺少原始准入证据")
    for projection in (original["projection"], last["projection"], project(state)):
        for name in ("cash", "regular", "dynamic", "staged"):
            row = projection["curves"][name][-1]
            if (
                row["day"] != day
                or row.get("positions")
                or row["actions"]
                or D(row.get("units", "0"))
                or row["equity"] is None
                or D(row["cash"]) != D(row["equity"])
                or any(D(row[k]) for k in ("reserved", "receivable", "market", "fees"))
            ):
                raise ValueError("存在持仓、交易或未结算款项")
    now = datetime.now(LOCAL)
    if now < clock(last["cutoff"]):
        raise ValueError("复核时间不可早于原记录")
    state.setdefault("tracking_nav", {})[day] = state["pending_valuation"][day]
    state["pending_valuation"][day] = {}
    state["events"].append(
        dict(day=str(now.date()), status="估值确认", kind="估值确认", evidence=last["evidence_id"])
    )
    result = {
        **last,
        "previous": last["record"],
        "sequence": len(state["events"]),
        "cutoff": now.isoformat(),
        "latency_calendar_days": (now.date() - date.fromisoformat(day)).days,
        "status": "估值确认",
        "change": "估值确认",
        "original": decision,
        "revision": None,
    }
    del result["record"]
    report(result, state)
    verified(state, result, False, True, raw)
    if state.get("verified") != {day: evidence}:
        raise ValueError("未通过四路径复核")
    result["forward"].update(
        verified_start=day,
        verified_days=1,
        evidence=state["verified"],
        reason="仅计已确认四路径估值的按时首判",
        four_weeks=four_weeks(state, result),
        reviewed_at=now.isoformat(),
    )
    name = version_key(result) + ".json"
    result["record"] = "shadow://reports/" + name
    save_once(root / "reports" / name, result)
    publish(root, state, result)
    return result
