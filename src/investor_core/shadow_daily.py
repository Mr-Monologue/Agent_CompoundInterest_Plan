"""On-demand continuity and question-specific views of the existing journal."""

from __future__ import annotations

import hashlib
import os
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from investor_core.personal_advice import save_once
from investor_core.personal_brief import Json, load
from investor_core.satellite_journal import DAILY, open_book, run
from investor_core.satellite_value import NAMES, cases, delta_text
from investor_core.shadow_forward import check_mandate
from investor_core.shadow_github import LOCATION, GitHubArchive, bound_account
from investor_core.shadow_store import LOST, Local, Objects, PrivateObject, checkout, seed, validate

QUESTIONS = (
    "今天市场有什么变化",
    "有没有我没有持有的新机会",
    "昨天的判断怎么样了",
    "卫星仓现在应该关注什么",
    "本周影子投资表现怎么样",
    "相比不操作和常规定投多赚或少赚多少钱",
    "最近有哪些错误入场、错误退出和错过的机会",
)


def answer(r: Json, query: str, continuity: str, state: Json) -> Json:
    market = r["brief"]["market"]
    quoted, total = market.get("coverage", ["未知", "未知"])
    count = r["forward"]["verified_days"]
    day = r["cutoff"][:10]
    labels = {
        "PUBLIC": "公开研究",
        "PUBLIC_REPLAY": "公开回放",
        "HISTORICAL": "历史回放",
        "SYNTHETIC": "合成验证",
    }
    lines = [
        f"{labels[r['mode']]} · 数据日 {r['valuation'] or '未知'}"
        f" · 截止 {r['cutoff']} · {r['status']}",
        f"报价 {quoted}/{total}, 成交额 {market.get('amount_coverage', '未知')}/{total}"
        f"。{continuity}。有效前瞻 {count} 日。",
        f"证据限制 · 仅影子研究, 取数缺项 {len(r['brief']['gaps'])}"
        f", 行情缺项 {len(market.get('gaps', {}))}。个人成交未验证。",
    ]
    admission = r["forward"].get("admission", {})
    if "weekly_blocks" in admission:
        lines.append("周三定投预算日" if admission["regular_due"] else "今日非周三定投预算日")
        for code, why in admission["weekly_blocks"].items():
            lines.append(f"{code} · {why}")
    if count:
        lines.append(r["forward"]["four_weeks"]["status"] + "。")
    for locked, codes in sorted(r["forward"].get("tracking_nav", {}).items()):
        lines.append(f"{locked} 仅跟踪净值待核实 {'、'.join(sorted(codes))}, 不影响当日估值。")
    pending = r["forward"].get("pending_valuation", {})
    for locked, codes in sorted(pending.items()):
        details = "、".join(sorted(codes)) or "四路径估值或日历"
        lines.append(f"{locked} 首判已锁定, 待确认 {details}, 暂不计入有效观察。")
    if not count and not pending:
        lines.append("未满足真实跨会话恢复及数据准入条件, 本次不计前瞻。")
    if market.get("basis") == "ETF_PRICE_ONLY":
        lines.append("ETF 仅价格观察, 不能替代分红复权总回报。")
    for k in ("calendar_gaps", "calendar_conflicts", "basis_gaps"):
        if r.get(k) and not (k == "basis_gaps" and market.get("basis") == "ETF_PRICE_ONLY"):
            lines.append("日历或价格口径待核 · " + "、".join(r[k]))
    observations = r["brief"]["observations"]
    paths = r.get("comparison", {}).get("paths", {})
    if query == QUESTIONS[0]:
        lines.extend(
            line
            for line in r["display_text"].splitlines()[1:]
            if not line.startswith(("报价 ", "日历或价格口径", "仅本地索引"))
        )
        if r.get("revision"):
            lines.append("含同日更新, 原判断与已锁定交易未改。")
    elif query == QUESTIONS[1]:
        held = r["brief"].get("held", [])
        if not held:
            lines.append("没有可核实的个人持仓清单, 不能确认哪些尚未持有。")
        candidates = [
            x
            for x in observations
            if x.get("candidate") and x["candidate"]["code"] not in held and not x["held_proxy"]
        ]
        for obs in candidates:
            lines.append(
                f"{obs['basis']['name']} 公开候选 {obs['candidate']['code']}"
                f" · {obs['decision']}。{obs['basis']['counter']}"
            )
        if not candidates:
            lines.append("无可确认的新候选。")
    elif query == QUESTIONS[2]:
        review = r["last_review"]
        if review["day"] != str(date.fromisoformat(day) - timedelta(days=1)):
            lines.append("昨天没有事前判断, 不补造。")
        if review["day"]:
            lines.append(f"最近一次事前判断 {review['day']}。以下只比较价格, 未扣费。")
            for x in review["items"]:
                lines.append(
                    f"{x['name']} · {x['decision']}"
                    f" · 此后 {x['change_pct']}%, 等值 2000 元变动 {x['price_only_cny']} 元。"
                )
            if not review["items"]:
                lines.append("缺少可比端点, 未评价。")
    elif query == QUESTIONS[3]:
        for style in ("dynamic", "staged"):
            m = paths.get(style, {})
            lines.append(
                f"{NAMES[style]} · 占用 {m.get('occupied', '未知')} 元"
                f", 仓位 {m.get('invested_pct', '未知')}%。"
            )
            for code, position in m.get("positions", {}).items():
                lines.append(f"{code} · {position['units']} 份, 核查退出申请和到账。")
        lines.extend(
            f"{x['basis']['name']} · {x['decision']}。{x['basis']['counter']}" for x in observations
        )
        lines.append("下次共同收盘复核趋势失效、盈利保护及渠道受理。")
    elif query == QUESTIONS[4]:
        lines.append(r["weekly_text"])
    elif query == QUESTIONS[5]:
        for label, comparison in (
            ("累计", r.get("comparison")),
            ("本周", r.get("weekly_comparison")),
        ):
            if not comparison:
                lines.append(label + "缺少共同端点, 差额未知。")
                continue
            for style in ("dynamic", "staged"):
                m = comparison["paths"][style]
                lines.append(
                    f"{label} {NAMES[style]} · 相对不操作 {delta_text(m, 'cash')}"
                    f", 相对常规定投 {delta_text(m, 'regular')}。"
                )
        if not paths.get("regular", {}).get("equity"):
            lines.append("未取得可比定投约定或同端点估值。")
    elif query == QUESTIONS[6]:
        start = str(date.fromisoformat(day) - timedelta(days=27))
        notes = []
        for item in cases(r["projection"], start, day):
            if (
                not item["funded"]
                and item["price_only_cny"]
                and Decimal(item["price_only_cny"]) > 0
            ):
                item["labels"].append("未入场后上涨, 仅价格观察")
            if set(item["labels"]) & {"入场错误", "退出过早", "未入场后上涨, 仅价格观察", "受阻"}:
                notes.append(
                    f"{item['day']} {item['code']} {NAMES[item['style']]} · "
                    f"{'、'.join(item['labels'])}"
                    f"。价格对照 {item['price_only_cny'] or '未知'} 元。"
                )
        for d, decision in state["decisions"].items():
            if d < start or not r["valuation"]:
                continue
            for obs in decision["observations"]:
                if any(s["proxy"] == obs["direction"] for s in decision["orders"]):
                    continue
                code = obs["direction"]
                marks = state["marks"].get(code, {})
                target = r["valuation"]
                if target in marks and target > d and d in marks and not state["invalid"].get(code):
                    move = Decimal(marks[target]["price"]) / Decimal(marks[d]["price"]) - 1
                    if move > 0:
                        notes.append(
                            f"{d} {obs['basis']['name']} 放弃后上涨 {move:.2%}, "
                            "仅价格观察, 不认定可成交。"
                        )
        lines.append("最近 28 个自然日 · 错误入场、退出过早与错过机会分列。")
        lines.extend(notes[-12:] or ["无已确认案例, 缺数或未到期不判胜负。"])
        lines.append("20 日退出复核、60 日评价未到期继续跟踪。")
    else:
        lines.append(r["display_text"])
    return {**r, "continuity": continuity, "display_text": "\n".join(lines)}


def session_check(root: Path, pin: str) -> bool:
    """A protected host identifier and separate acceptance are both mandatory."""
    session = os.getenv("INVESTOR_SHADOW_SESSION")
    if not session:
        return False
    key = hashlib.sha256(session.encode()).hexdigest()
    record = root / "continuity" / "first.json"
    first = save_once(record, {"session": key, "account": pin})
    if first["account"] != pin:
        raise ValueError(LOST)
    if first["session"] != key:
        save_once(root / "continuity" / "restored.json", {"account": pin, "session": key})
    return (
        (root / "continuity" / "restored.json").exists()
        and load(root / "continuity" / "restored.json")["account"] == pin
        and os.getenv("INVESTOR_SHADOW_ACCEPTED") == pin
    )


def respond(
    root: Path | None,
    end: date,
    quotes: Path | None,
    personal: Path | None,
    query: str,
    initialize: bool = False,
) -> Json:
    weekly = query not in (*QUESTIONS[:4], DAILY)
    location = os.getenv("INVESTOR_SHADOW_STORE")
    if not location:
        if initialize:
            raise ValueError("未配置私有存储")
        local = root or Path(__file__).resolve().parents[2] / ".recovery" / "s03"
        if not (local / "initial.json").exists() and (not quotes or root is None):
            raise ValueError(LOST)
        result = run(local, end, quotes, personal, weekly)
        if query not in QUESTIONS:
            return result
        state, _ = open_book(local.resolve())
        return answer(result, query, "本地索引已校验, 跨会话未验证", state)
    pin = os.getenv("INVESTOR_SHADOW_ACCOUNT")
    if location.startswith("github:") and location != LOCATION:
        raise ValueError(LOST)
    remote = location == LOCATION or location.startswith("https://")
    if remote and (personal or quotes):
        raise ValueError("云端仅允许公开研究")
    anchor = os.getenv("INVESTOR_SHADOW_GENESIS")
    if location == LOCATION and anchor:
        original = bound_account(anchor)
        if pin and pin != original:
            raise ValueError(LOST)
        pin = original
    if remote and (not pin or os.getenv("CI") or os.getenv("GITHUB_ACTIONS")):
        raise ValueError("缺少已绑定私有账户或运行环境不符")
    store: Objects
    if location == LOCATION:
        store = GitHubArchive(pin or "")
    else:
        store = PrivateObject(location) if remote else Local(Path(location))
    if initialize:
        if not root or not weekly or quotes or personal:
            raise ValueError("仅可从已有研究目录初始化存储并回读周报")
        validate(root)
        if remote and load(root / "initial.json")["mode"] != "PUBLIC":
            raise ValueError("云端仅允许公开研究")
        seed(store, root, pin)
    elif root:
        raise ValueError("已绑定存储, 不能另选账户目录")
    with checkout(store, pin) as work:
        accepted = bool(remote and pin and session_check(work, pin))
        approved = None
        if accepted and not quotes and not weekly and os.getenv("INVESTOR_SHADOW_FEED"):
            from investor_core.wind_entry import verify_wind

            approved = load(Path(os.environ["INVESTOR_SHADOW_FEED"]))
            verify_wind(approved)
            check_mandate(approved, open_book(work)[0].get("admitted_plan"))
        if remote and not weekly and approved is None:
            raise ValueError("缺少已核验 Wind 收盘包, 禁止回退至第三方行情归档")
        result = run(
            work,
            end,
            quotes,
            personal,
            weekly,
            approved_packet=approved,
            portable=True,
            restored_account=pin if accepted else None,
        )
        state, _ = open_book(work)
        label = (
            "私有对象跨会话已验收"
            if accepted
            else "私有对象已回读, 跨会话未验收"
            if remote
            else "隔离存储已回读, 非真实跨会话"
        )
        out = answer(result, query, label, state)
        for field, folder in (
            ("snapshot", "snapshots"),
            ("record", "reports"),
            ("previous", "reports"),
        ):
            if out.get(field):
                name = out[field].replace(chr(92), "/").split("/")[-1]
                out[field] = f"shadow://{folder}/{name}"
    return out
