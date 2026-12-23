"""Closed, read-only schema for public research exports. Local journals stay unrestricted."""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qsl, urlsplit

from investor_core.personal_brief import Json
from investor_core.shadow_forward import check_payload

DENIED = "未核实的公开研究归档结构或来源, 已阻止外传"

# Keys are journal roles, not a global vocabulary. In particular only a decision
# may contain simulated orders, and each must have the locked signal shape.
SCHEMA: dict[str, frozenset[str]] = {}


def fields(roles: str, names: str) -> None:
    for role in roles.split():
        SCHEMA[role] = frozenset(names.split())


fields("initial", "account mode opened_at policy")
fields("index", "id")
fields("pending", "initial")
fields("continuity", "session account")
fields("records", "state result")
fields("snapshots", "context cutoff raw")
fields(
    "raw",
    """admission basis calendar calendar_basis captured_at currency directions directory
funds gaps holidays mode original paths reference retained shadow_plan sources usage""",
)
fields(
    "state",
    """account admitted_plan calendar_conflicts calendar_gaps channels days decision_days
decisions events fills holidays initial invalid marks policy price_observations public_watch signals
verified views""",
)
fields(
    "reports result",
    """account_id basis_gaps brief calendar_conflicts calendar_gaps change
comparison cutoff data_version digest display_text evidence_id forward last_review
latency_calendar_days
missed mode original personal_execution policy previous profile projection record revision sequence
simulation_only snapshot status timezone tracking uses_personal valuation weekly_cases
weekly_comparison
weekly_text""",
)
fields(
    "brief",
    """cutoff directory gaps held market mode observations quality rules screen
simulation_only sources suitability usage""",
)
fields(
    "policy",
    """allocation basis cash_interest dca external_flows opening_cash plan_at priority
regular rules sequence version""",
)
fields(
    "rules",
    """allocation arm entry exit horizon invalidate principal reference risk signal_life
stop trail version windows""",
)
fields("shadow_plan", "known_at priority regular")
fields("admitted_plan dca", "amount code dates instrument known_at start")
fields("instrument", "code known_at source terms venue")
fields(
    "admission",
    """archive_allowed calendar_verified channels_verified conflicts disclosures_verified
known_at live source market_closed close_complete session_status
comparable market regular_block regular_due satellite_blocks""",
)
fields(
    "series",
    "basis calendar code conflicts currency rows complete is_final final closed close_confirmed "
    "status",
)
fields(
    "rows",
    """amount amount_source basis day distribution known_at price source unit_nav reinvest
complete is_final final closed close_confirmed status""",
)
fields("provider", "retrieved_at sha256 url")
fields("direction", "basket category name target asof known_at")
fields(
    "directory",
    "bias counts known_at listed_equity_etf low_vol_families outside_equity_etf period previous "
    "total",
)
fields("count", "budget_excluded excluded matched other")
fields("usage", "cost historical_membership hits limit requests timeout_s")
fields(
    "terms",
    """apply_delay buy buy_fee confirm cutoff dividends eligible known_at limit minimum
pricing public_status sell sell_fee settle until premium min_redeem_units min_remaining_units""",
)
fields(
    "candidate fund funds offer",
    """active basket code concentration family held_overlap known_at
name outside period personal_eligible previous price_only proxy proxy_overlap public_only
retained_names
source target terms venue""",
)
fields("events", "day evidence kind status")
fields(
    "decision revision",
    """alternatives cash_control core_alerts cost_basis cutoff day evidence
holdings id invalidation no_action observations orders review signals version""",
)
fields(
    "orders signals signal",
    """allocation basis blocked code cutoff day evaluation evidence
fund id modes proxy rules start_price""",
)
fields("allocation", "dynamic staged")
fields(
    "observations",
    """alternatives basis candidate candidate_vs_reference_pp day decision
direction held_proxy id mode price_control reference rules tool_block universe_at""",
)
fields(
    "all leaders basis",
    """category code counter drawdown_pct edge20 edge5 name return20
return5 signals sources strength through turnover_pct volatility_pct""",
)
fields(
    "market",
    """all amount_coverage basis blocked breadth calendar_basis coverage currency gaps
latency_calendar_days leaders retained window""",
)
fields("price_control", "basis end gross_cny principal start")
fields("screen", "admitted admitted_count blocked excluded tools")
fields("tool", "admitted blocked earliest_pricing family proxy selected")
fields(
    "forward",
    """admission coverage_gaps evidence first_capture four_weeks on_time_public_days reason
unavailable_requests verified_days verified_start""",
)
fields("four_weeks", "comparison missing start status through")
fields("last_review", "day items source")
fields("items", "change_pct code decision name price_only_cny")
fields("tracking", "due new ongoing")
fields("comparison weekly_comparison", "end paths start")
fields("projection", "curves funded independent stats")
fields("comparable curves funded routes", "cash dynamic regular staged")
fields(
    "cash dynamic staged regular",
    """actions admitted amount before_explicit_fees by_entry cash
code dates day drawdown_pct end equity fees invested_pct market missing net_cny not_allocated
occupied
opening period_fees positions reason receivable reserved return_pct rounding_cny spendable units
vs_cash vs_regular""",
)
fields("position", "id units value")
fields("vs_cash vs_regular", "net_cny return_pp")
fields("stats by_entry", "breakout_dynamic breakout_staged recovery_dynamic recovery_staged")
fields(
    "breakout_dynamic breakout_staged recovery_dynamic recovery_staged",
    """days_to_double double_pct
median_days_to_touch median_pct missing n pending touched_double unavailable worst_pct""",
)
fields("independent", "blocked cancel_on control_end gap_on id price_only_cny runs signal through")
fields(
    "runs",
    """account_end account_principal account_return_pct application blocked_orders
confirmation days_to_double drawdown_pct execution exit_blocked exits fees gap_on giveback_pct
horizon_complete horizon_end ledger mae_pct max_risk_cny mfe_pct net_cny pricing principal
profit_retained_pct realized_double return_pct status style uninvested_cny wrong_exits""",
)
fields("ledger", "action cash day equity fees market receivable reserved trade units")
fields("execution", "entry_move exit_slippage fees")
fields(
    "exits",
    """application available confirmation fee entry_units fixed_review_day legacy_missed_cny
legacy_version missed_cny net net_vs_hold_cny pricing progress reason review_on review_status
review_version signal terms units wrong_20""",
)
fields("blocked blocked_orders", "application confirmation day reason signal terms trigger units")
fields("progress", "net_vs_hold_cny price_rebound_cny sessions through")
fields(
    "weekly_cases",
    """action blocked code day execution exit_reviews funded giveback_pct id
labels net_cny price_only_cny source style""",
)
fields("exit_reviews", "day delta end")

CODE = r"[0-9]{6}"
DAY = r"20[0-9]{2}-[0-9]{2}-[0-9]{2}"
SOURCE = rf"(?:catalog|fixture|(?:sina|sohu|profile|eastmoney|tencent)-{CODE}|top-{CODE}-{DAY})"
MAPS = {
    "sources": (SOURCE, "provider"),
    "directions": (CODE, "direction"),
    "paths": (CODE, "series"),
    "positions": (CODE, "position"),
    "tools": (CODE, "tool"),
    "counts": (CODE, "count"),
    "admitted": (CODE, "offer"),
    "decisions": (DAY, "decision"),
    "channels": (CODE, "term_dates"),
    "term_dates": (DAY + r"(?:T[0-9:+.]+)?", "terms"),
    "marks": (CODE, "points"),
    "fills": (CODE, "points"),
    "price_observations": (CODE, "points"),
    "points": (DAY, "rows"),
    "views": (CODE, "daily_views"),
    "daily_views": (DAY, "prices"),
    "prices": (DAY, "scalar"),
    "reinvest": (DAY, "scalar"),
    "verified": (DAY, "scalar"),
    "evidence": (DAY, "scalar"),
    "basket": (r"[0-9]{1,6}", "scalar"),
    "previous": (r"[0-9]{1,6}", "scalar"),
    "public_watch": (CODE, "scalar"),
    "decision_days": (CODE, "scalar"),
    "invalid": (CODE, "scalar"),
    "retained": (CODE, "scalar"),
    "basis_gaps": (CODE, "scalar"),
    "satellite_blocks": (CODE, "scalar"),
    "gaps": (rf"{SOURCE}|{CODE}", "scalar"),
    "excluded": (CODE, "scalar"),
}
EMPTY = {
    "context",
    "held",
    "held_proxy",
    "held_overlap",
    "core_alerts",
    "holdings",
    "uses_personal",
    "personal_execution",
    "personal_eligible",
    "suitability",
    "external_flows",
}
SINA = "quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
PROVIDERS = {
    SINA: "symbol scale ma datalen",
    "q.stock.sohu.com/hisHq": "code start end order period rt stat",
    "fund.eastmoney.com/js/fundcode_search.js": "",
    "fundf10.eastmoney.com/FundArchivesDatas.aspx": "type code topline year month",
    "push2his.eastmoney.com/api/qt/stock/kline/get": "secid klt fqt beg end lmt fields1 fields2",
    "web.ifzq.gtimg.cn/appstock/app/fqkline/get": "param",
    "feed.invalid": "",  # Reserved, non-routable normalized test feed.
}


def provider(value: Json) -> str:
    if not isinstance(value.get("url"), str):
        raise ValueError(DENIED)
    url = urlsplit(value["url"])
    route = url.netloc + url.path
    allowed = PROVIDERS.get(route)
    if re.fullmatch(r"fundf10\.eastmoney\.com/jbgk_[0-9]{6}\.html", route):
        allowed = ""
    if (
        url.scheme != "https"
        or url.fragment
        or allowed is None
        or any(
            k not in allowed.split() or not re.fullmatch(r"[A-Za-z0-9_,.]+", v)
            for k, v in parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
        )
    ):
        raise ValueError(DENIED)
    return url.netloc


def unique_fields(pairs: list[tuple[str, object]]) -> Json:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError(DENIED)
    return result


def inspect(role: str, value: object) -> None:
    if role in {"provider", "raw", "state", "result", "series"} and not isinstance(value, dict):
        raise ValueError(DENIED)
    if isinstance(value, list):
        for item in value:
            inspect(role, item)
    elif isinstance(value, dict):
        if role in MAPS:
            pattern, subrole = MAPS[role]
            for key, item in value.items():
                if not re.fullmatch(pattern, key):
                    raise ValueError(DENIED)
                inspect(subrole, item)
            return
        if role not in SCHEMA or not value.keys() <= SCHEMA[role]:
            raise ValueError(DENIED)
        if role in {"rows", "funds", "candidate", "offer", "fund", "instrument"}:
            for key in ("source", "amount_source"):
                if key in value and not re.fullmatch(SOURCE, str(value[key])):
                    raise ValueError(DENIED)
        if role == "raw" and (
            value.get("mode") != "PUBLIC"
            or not isinstance(value.get("sources"), dict)
            or not value["sources"]
            or not isinstance(value.get("paths"), dict)
        ):
            raise ValueError(DENIED)
        if role == "provider":
            provider(value)
        if (
            role in ("orders", "signals", "signal")
            and not {"id", "rules", "fund", "allocation", "evidence"} <= value.keys()
        ):
            raise ValueError(DENIED)
        for key, item in value.items():
            if key in EMPTY:
                if item:
                    raise ValueError(DENIED)
                continue
            child = key
            if key == "original":
                child = "instrument" if role == "raw" else "decision"
            elif key == "paths" and role != "raw":
                child = "routes"
            elif role == "count" and key == "excluded":
                if not all(
                    isinstance(n, int)
                    and k
                    in {
                        "跟踪标的不符",
                        "方向映射或持仓缺失",
                        "报价缺失或冲突",
                        "无份额跟踪证据",
                        "无跟踪标的",
                        "incomplete same-quarter holdings",
                        "ValueError",
                        "ReadTimeout",
                    }
                    for k, n in item.items()
                ):
                    raise ValueError(DENIED)
                continue
            inspect(child, item)
    elif isinstance(value, str) and value.lstrip().startswith(("{", "[", '"')):
        raise ValueError(DENIED)


def validate_file(name: str, content: str) -> bool:
    """Return False only for recognized, disposable web caches kept on the local host."""
    value = json.loads(content, object_pairs_hook=unique_fields)
    if not isinstance(value, dict):
        raise ValueError(DENIED)
    if re.search(r"(?i)\b(?:order_id|customer_id|trade_date|amount_cny)\b", content):
        raise ValueError(DENIED)
    check_payload(value)
    prefix, folder = name.split("/")[:2]
    if prefix == "index":
        role = "pending" if folder == "pending" else "index"
    elif folder == "initial.json":
        role = "initial"
        if value.get("mode") != "PUBLIC":
            raise ValueError(DENIED)
    elif folder == "cache":
        if set(value) != {"source", "raw"} or not isinstance(value["raw"], str):
            raise ValueError(DENIED)
        inspect("provider", value["source"])
        host = provider(value["source"])
        raw = value["raw"].strip()
        if host == "quotes.sina.cn":
            bars = json.loads(raw, object_pairs_hook=unique_fields)
            if not isinstance(bars, list) or not all(
                isinstance(b, dict)
                and set(b) == {"day", "open", "close", "high", "low", "volume"}
                and all(re.fullmatch(r"[0-9.-]+", str(v)) for v in b.values())
                for b in bars
            ):
                raise ValueError(DENIED)
        elif host == "q.stock.sohu.com":
            bars = json.loads(raw, object_pairs_hook=unique_fields)
            if not isinstance(bars, list) or not all(
                isinstance(b, dict)
                and set(b) == {"status", "hq", "code"}
                and type(b["status"]) is int
                and re.fullmatch(r"cn_[0-9]{6}", str(b["code"]))
                and all(
                    isinstance(row, list) and all(re.fullmatch(r"[0-9.+%-]+", str(v)) for v in row)
                    for row in b["hq"]
                )
                for b in bars
            ):
                raise ValueError(DENIED)
        elif host in {"fundf10.eastmoney.com", "fund.eastmoney.com"} and raw.startswith(
            ("<!DOCTYPE html", "var apidata=", "var r =")
        ):
            return False
        elif host in {"push2his.eastmoney.com", "web.ifzq.gtimg.cn"}:
            data = json.loads(raw, object_pairs_hook=unique_fields)
            if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
                raise ValueError(DENIED)
            body = data["data"]
            if host == "push2his.eastmoney.com":
                if not isinstance(body.get("klines"), list) or not re.fullmatch(
                    CODE, str(body.get("code"))
                ):
                    raise ValueError(DENIED)
            elif not body or not all(
                re.fullmatch(r"sh[0-9]{6}", key)
                and isinstance(item, dict)
                and isinstance(item.get("day"), list)
                and isinstance(item.get("qt"), dict)
                for key, item in body.items()
            ):
                raise ValueError(DENIED)
        else:
            raise ValueError(DENIED)
        return False
    else:
        role = folder
        if not re.fullmatch(
            rf"book/(?:(?:reports|records|snapshots)/[a-f0-9]{{24}}|series/{CODE}/{DAY}|continuity/(?:first|restored))\.json",
            name,
        ):
            raise ValueError(DENIED)
    inspect(role, value)
    return True
