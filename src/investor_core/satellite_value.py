"""Same-endpoint S03 attribution and daily/weekly answers."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

from investor_core.personal_brief import Json, money
from investor_core.satellite_account import metrics
from investor_core.satellite_radar import RULES
from investor_core.satellite_replay import CAPITAL, STAKE

NAMES = {
    "cash": "不操作",
    "regular": "既有定投",
    "dynamic": "卫星移动止盈",
    "staged": "卫星分批兑现",
}


def comparison(curves: Json, end: str, start: str) -> Json:
    out: Json = {}
    for name, rows in curves.items():
        prior = [r for r in rows if r["day"] < start]
        opening = prior[-1]["equity"] if prior else str(CAPITAL)
        relevant = [r for r in rows if start <= r["day"] <= end]
        m: Json = metrics(relevant, end, D(opening)) if opening else {"equity": None}
        if m["equity"] is not None:
            m["period_fees"] = money(D(m["fees"]) - (D(prior[-1]["fees"]) if prior else D(0)))
            m["before_explicit_fees"] = money(D(m["net_cny"]) + D(m["period_fees"]))
        m["opening"] = opening
        out[name] = m
    for style in RULES["exit"]:
        route = out[style]
        for key in ("cash", "regular"):
            base = out[key]
            delta = None
            if base["equity"] is not None and route["equity"] is not None:
                delta = {
                    "net_cny": money(D(route["net_cny"]) - D(base["net_cny"])),
                    "return_pp": money(D(route["return_pct"]) - D(base["return_pct"])),
                }
            route["vs_" + key] = delta
    return {"start": start, "end": end, "paths": out}


def cases(account: Json, start: str, end: str) -> list[Json]:
    rows = []
    for t in account.get("independent", []):
        s = t["signal"]
        for style in RULES["exit"]:
            run: Json = next((r for r in t["runs"] if r["style"] == style), {})
            if s["day"] < start and not any(
                start <= d <= end
                for d in [
                    run.get("horizon_end") if run.get("horizon_complete") else "",
                    *(o["pricing"] for o in run.get("exits", [])),
                    *(o["available"] or "" for o in run.get("exits", [])),
                    t.get("cancel_on", ""),
                    t.get("control_end") or "",
                    *(o["review_on"] or "" for o in run.get("exits", [])),
                    *(o["day"] for o in run.get("blocked_orders", [])),
                ]
            ):
                continue
            action = s["allocation"][style]
            reasons = []
            if t["blocked"] or run.get("exit_blocked"):
                reasons.append("受阻")
            if action != "预留" and not t["blocked"]:
                reasons.append("主动放弃" if "未定" in action else "资金限制")
            if run.get("exits") and run.get("net_cny") is not None and D(run["net_cny"]) < 0:
                reasons.append("入场错误")
            if run.get("wrong_exits"):
                reasons.append("退出过早")
            if D(run.get("giveback_pct") or 0) > 0:
                reasons.append("利润回吐")
            if run.get("exits") and run.get("net_cny") is not None and D(run["net_cny"]) > 0:
                reasons.append("盈利退出")
            rows.append(
                {
                    "day": s["day"],
                    "id": s["id"],
                    "code": s["code"],
                    "source": s["evidence"],
                    "style": style,
                    "action": action,
                    "labels": reasons,
                    "net_cny": run.get("net_cny"),
                    "blocked": t["blocked"] or run.get("blocked_orders"),
                    "price_only_cny": t["price_only_cny"],
                    "giveback_pct": run.get("giveback_pct"),
                    "execution": run.get("execution"),
                    "funded": action == "预留",
                    "exit_reviews": [
                        {"day": o["pricing"], "end": o["review_on"], "delta": o["net_vs_hold_cny"]}
                        for o in run.get("exits", [])
                    ],
                }
            )
    return rows


def delta_text(path: Json, key: str) -> str:
    diff = path.get("vs_" + key)
    return f"{diff['net_cny']} 元 ({diff['return_pp']} 个百分点)" if diff else "未知"


def report(result: Json, state: Json) -> None:
    previous = result["previous"]
    today = result["cutoff"][:10]
    day = date.fromisoformat(today)
    monday = str(day - timedelta(days=day.weekday()))
    decisions = state["decisions"]
    account = result["projection"]
    days = state["days"]
    mode = result["mode"]
    kind = {
        "PUBLIC": "按请求公开观察",
        "PUBLIC_REPLAY": "公开归档复读",
        "HISTORICAL": "历史回放",
        "SYNTHETIC": "合成验证",
    }[mode]
    brief = result["brief"]
    market = brief["market"]
    prior = [d for d in decisions if d < today]
    on_week = [d for d in decisions if monday <= d <= today]
    gaps = [d for d in days if d not in decisions]
    result["missed"] = gaps
    result["forward"] = {
        "on_time_public_days": list(decisions) if mode == "PUBLIC" else [],
        "first_capture": next(iter(decisions), None) if mode == "PUBLIC" else None,
        "coverage_gaps": gaps if mode == "PUBLIC" else [],
        "unavailable_requests": [
            x["day"] for x in state["events"] if x["status"] not in ("收盘", "估值确认")
        ]
        if mode == "PUBLIC"
        else [],
        "verified_start": None,
        "verified_days": 0,
        "reason": "未验证跨独立会话持久性, 工程验证不计四周",
    }
    header = f"{kind} · {result['cutoff']} · 仅研究 WARNING"
    daily = [
        header,
        result["change"]
        + "。"
        + ("已接续上次记录。" if previous else "首次记录或历史断档, 不推断此前账户。"),
    ]
    if not previous:
        daily.append(result["profile"] + "。")
    if gaps:
        daily.append(f"有 {len(gaps)} 个交易日未留事前判断, 未补写。")
    actions = result.get("original") or {}
    orders = actions.get("orders", [])
    tracking = result["tracking"]
    daily.append(
        f"新发现 {len(tracking['new'])} 个, 既有跟踪 {len(tracking['ongoing'])} 个, "
        f"已到评价日 {len(tracking['due'])} 个。"
    )
    if not orders:
        daily.append("没有可确认的新入场。" + (market.get("blocked") or "仅观察, 保留可用资金。"))
    if market.get("coverage"):
        count, total = market["coverage"]
        daily.append(
            f"报价 {count}/{total}, 上涨 {market['breadth']}, "
            f"成交额 {market['amount_coverage']}/{total}。"
        )
    for s in orders:
        daily.append(
            f"{s['code']} "
            + ("、".join("突破跟随" if m == "breakout" else "回调重强" for m in s["modes"]))
            + "。"
            + " / ".join(NAMES[k] + " " + v for k, v in s["allocation"].items())
            + "。"
        )
    for obs in brief["observations"]:
        basis = obs["basis"]
        f = obs["candidate"]
        daily.append(
            f"{basis['name']} 近 5 日 {basis['return5']}%, 相对参照 {basis['edge5']} 个百分点。"
            + (f"候选 {f['code']}。" if f else "")
            + ("核心持仓预警。" if obs["held_proxy"] else "")
            + obs["decision"]
            + "。"
            + basis["counter"]
            + "。"
        )
    daily.append(
        "存量只预警。"
        + (
            "公开候选的个人增量未知。"
            if brief["suitability"] is None and "price_impact" not in brief
            else "按快照核对覆盖, 个人成交未知。"
        )
    )
    for warning in actions.get("core_alerts", []):
        daily.append(f"存量 {warning['code']} {warning['reason']}。仅预警。")
    if result["revision"]:
        daily.append("同日新增资料仅作复核, 未改首判和原预留。")
    last = prior[-1] if prior else None
    check = []
    if last:
        for obs in decisions[last]["observations"]:
            code = obs["direction"]
            path = state["marks"].get(code, {})
            original = state.get("price_observations", {}).get(code, {}).get(last) or state[
                "fills"
            ].get(code, {}).get(last)
            if today in path and original and today not in state["invalid"].get(code, []):
                move = D(path[today]["price"]) / D(original["price"]) - 1
                check.append(
                    {
                        "code": code,
                        "name": obs["basis"]["name"],
                        "change_pct": money(100 * move),
                        "price_only_cny": money(STAKE * move),
                        "decision": obs["decision"],
                    }
                )
    result["last_review"] = {
        "day": last,
        "items": check,
        "source": decisions[last]["evidence"] if last else None,
    }
    yesterday = str(day - timedelta(days=1))
    if last != yesterday:
        daily.append("昨天没有已留档判断。")
    if last:
        daily.append(
            f"上次 {last} 的判断复核。"
            + (
                " ".join(
                    f"{x['name']} {x['decision']}, 此后 {x['change_pct']}%, "
                    f"按 2000 元价格毛变动 {x['price_only_cny']} 元。"
                    for x in check
                )
                or "缺同端点价格, 暂不能评价。"
            )
        )
    week = [
        header,
        f"本周留档 {len(on_week)} 日, "
        f"新信号 {sum(len(decisions[d]['orders']) for d in on_week)} 个。",
    ]
    if on_week:
        discovery = decisions[on_week[-1]]["observations"]
        week.extend(
            f"{x['basis']['name']} {x['basis']['strength']}。" + x["decision"] + "。"
            for x in discovery
        )
    if result["calendar_gaps"]:
        message = (
            "参照日历冲突, 待核实 " + "、".join(result["calendar_gaps"]) + ", 受影响差额未知。"
        )
        daily.append(message)
        week.append(message)
    if result["calendar_conflicts"]:
        message = "已锁定交易与日历冲突, 保留原交易链, 暂停再投入, 待核实 " + "、".join(
            result["calendar_conflicts"]
        )
        daily.append(message)
        week.append(message)
    if result["basis_gaps"]:
        message = "价格口径不可比, 仅保留价格观察, 受影响净额与差额未知。涉及 " + "、".join(
            result["basis_gaps"]
        )
        daily.append(message)
        week.append(message)
    if days:
        end = days[-1]
        result["comparison"] = comparison(account["curves"], end, days[0])
        weekly = comparison(account["curves"], end, max(monday, days[0])) if end >= monday else None
        result["weekly_comparison"] = weekly
        for style in RULES["exit"]:
            m = result["comparison"]["paths"][style]
            daily.append(
                NAMES[style] + f" 截至 {end} 权益 {m.get('equity') or '未知'} 元, "
                f"相对不操作 {delta_text(m, 'cash')}, 相对定投 {delta_text(m, 'regular')}。"
            )
            for action in account["curves"][style][-1]["actions"]:
                daily.append(f"{style} {action[0]} {action[1]}。")
            if last and days[-1] == today:
                previous_row = next(r for r in account["curves"][style] if r["day"] == last)
                if previous_row["equity"] and m.get("equity"):
                    account_move = money(D(m["equity"]) - D(previous_row["equity"]))
                    daily.append(f"{NAMES[style]} 相对上次账户权益变动 {account_move} 元。")
            if weekly:
                w = weekly["paths"][style]
                week.append(
                    NAMES[style] + f" 本周相对不操作 {delta_text(w, 'cash')}, "
                    f"相对定投 {delta_text(w, 'regular')}。"
                )
        if weekly:
            for name, r in weekly["paths"].items():
                if r["equity"] is not None:
                    week.append(
                        f"{NAMES[name]} 期末 {r['equity']} 元, 周收益 {r['return_pct']}%, "
                        f"回撤 {r['drawdown_pct'] or '未知'}%, "
                        f"费用 {r['period_fees']} 元, 仓位 {r['invested_pct']}%, "
                        f"可用 {r.get('spendable', r['cash'])} 元, 预留及应收 {r['occupied']} 元。"
                    )
    notes = cases(account, monday, today)
    result["weekly_cases"] = notes
    for note in notes[:4]:
        week.append(
            f"{note['day']} {note['code']} {NAMES[note['style']]} {note['action']}。"
            + ("、".join(note["labels"]) or "观察中")
            + f"。独立路径净变动 {note['net_cny'] or '未知'} 元, "
            f"价格对照 {note['price_only_cny'] or '未知'} 元。"
        )
        ex = note["execution"]
        if ex:
            week.append(
                f"该独立路径费用 {ex['fees']} 元, 受理空窗标的毛变动 "
                f"{ex['entry_move'] or '未知'} 元, 退出较触发日毛差 {ex['exit_slippage']} 元。"
            )
        if note["blocked"]:
            reason = note["blocked"]
            week.append(
                "受阻原因 " + (reason if isinstance(reason, str) else reason[0]["reason"]) + "。"
            )
        if note["exit_reviews"]:
            for item in note["exit_reviews"]:
                week.append(
                    f"{item['day']} 退出, 20 日复核 {item['end'] or '未完成'}, "
                    f"相对持有 {item['delta'] or '未知'} 元。"
                )
    if not notes and on_week:
        d = on_week[-1]
        decision = decisions[d]
        obs = decision["observations"]
        week.append(
            d + " 主动放弃新入场。" + (obs[0]["decision"] if obs else "没有可核实工具") + "。"
        )
        notes.append(
            {
                "day": d,
                "id": decision["id"],
                "source": decision["evidence"],
                "labels": ["主动放弃"],
                "blocked": None,
                "net_cny": None,
            }
        )
        if check:
            week.append(
                f"上次观察方向 {check[0]['name']} 的价格毛变动 {check[0]['price_only_cny']} 元。"
            )
    if not any(n.get("net_cny") is not None for n in notes):
        week.append("缺少本周有效交易样本, 不判胜负。")
    funded = sum(s["allocation"].get("dynamic") == "预留" for s in state["signals"])
    week.append(f"累计移动路径预留 {funded} 笔。受阻或放弃的价格对照不计入账户盈亏。")
    for key, stat in account.get("stats", {}).items():
        week.append(
            f"累计独立 {key} 到期 {stat['n']}, 未到期 {stat['pending']}, "
            f"缺数 {stat['missing']}, 受阻 {stat['unavailable']}, 翻倍率 "
            + (stat["double_pct"] + "%" if stat["n"] else "未知")
            + "。"
        )
    if not state["policy"]["dca"] and not state.get("admitted_plan"):
        week.append("缺少首日可核实的定投计划, 对应差额未知。")
    if not account or not days or days[-1] < monday:
        week.append("本周无共同估值端点, 两项差额未知。")
    reviews = [o for t in account.get("independent", []) for r in t["runs"] for o in r["exits"]]
    week.append(
        "独立退出复核 "
        + ", ".join(
            f"{name} {sum(o['review_status'] == name for o in reviews)} 笔"
            for name in ("已评价", "未到期", "缺数")
        )
        + "。"
    )
    next_step = (
        "优先核查缺数、工具资格及到账。"
        if gaps or brief["gaps"] or market.get("gaps") or any(n["blocked"] for n in notes)
        else "复核持仓趋势、盈利保护和退出后 20 日对照。"
    )
    week.append("下周" + next_step)
    daily.append("下一共同收盘" + next_step)
    result["display_text"] = "\n".join(daily)
    result["weekly_text"] = "\n".join(week)
