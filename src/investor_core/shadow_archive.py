"""Closed, read-only schema for public research exports. Local journals stay unrestricted."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from datetime import datetime

from investor_core.personal_brief import Json
from investor_core.personal_discovery import LOCAL
from investor_core.satellite_sources import PANEL
from investor_core.satellite_value import report as render_report
from investor_core.shadow_contract import (
    CODE,
    DAY,
    DENIED,
    PRICE_BASES,
    SOURCE,
    day,
    number,
    primitive,
    registered_source,
    source_request,
    stamp,
)
from investor_core.shadow_entry import check_binding
from investor_core.shadow_forward import check_payload
from investor_core.shadow_quality import SSE_NOTICES, calendar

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
verified views tracking_nav pending_valuation confirmed_by""",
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
fields("shadow_plan", "known_at priority regular weekly weekly_day weekly_channel")
fields("weekly", "amount instrument")
fields(
    "admitted_plan", "amount code dates instrument known_at start weekly weekly_day weekly_channel"
)
fields("dca", "amount code dates instrument known_at start")
fields("instrument", "code known_at source terms venue")
fields(
    "admission",
    """archive_allowed calendar_verified channels_verified conflicts disclosures_verified
known_at live source close_binding locked_day valuation_only
market_closed close_complete session_status
comparable market regular_block regular_due weekly_blocks satellite_blocks""",
)
fields(
    "series",
    "wind_robust basis calendar code conflicts currency rows complete is_final final closed "
    "close_confirmed status",
)
fields(
    "rows",
    """query_date retrieved_at disclosed_at manager_verified
volume amount amount_source basis day distribution known_at price source unit_nav reinvest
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
unavailable_requests verified_days verified_start tracking_nav dependency_rule reviewed_at
pending_valuation confirmed_by""",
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
    "prices": (DAY, "public_number"),
    "reinvest": (DAY, "public_number"),
    "tracking_nav": (DAY, "nav_requirements"),
    "pending_valuation": (DAY, "nav_requirements"),
    "nav_requirements": (CODE, "data_version"),
    "confirmed_by": (DAY, "evidence_id"),
    "verified": (DAY, "evidence_id"),
    "evidence": (DAY, "evidence_id"),
    "basket": (r"[0-9]{1,6}", "public_number"),
    "previous": (r"[0-9]{1,6}", "public_number"),
    "public_watch": (CODE, "trading_day"),
    "decision_days": (CODE, "trading_day"),
    "invalid": (CODE, "trading_day"),
    "retained": (CODE, "trading_day"),
    "basis_gaps": (CODE, "trading_day"),
    "weekly_blocks": (CODE, "public_reason"),
    "satellite_blocks": (CODE, "public_reason"),
    "gaps": (rf"{SOURCE}|{CODE}", "public_reason"),
    "excluded": (CODE, "public_reason"),
}
# Lists are a declared container kind, not a way to smuggle a collection
# into a scalar slot. Some result roles are an intentional union (e.g. cash).
LIST_ROLES = {
    "weekly",
    "actions",
    "all",
    "alternatives",
    "blocked",
    "blocked_orders",
    "calendar_conflicts",
    "calendar_gaps",
    "cash",
    "conflicts",
    "coverage",
    "coverage_gaps",
    "dates",
    "days",
    "days_to_double",
    "due",
    "dynamic",
    "entry",
    "events",
    "exit",
    "exit_reviews",
    "exits",
    "funds",
    "gaps",
    "holidays",
    "independent",
    "items",
    "labels",
    "leaders",
    "ledger",
    "missed",
    "missing",
    "modes",
    "new",
    "no_action",
    "observations",
    "offer",
    "on_time_public_days",
    "ongoing",
    "orders",
    "priority",
    "regular",
    "rows",
    "runs",
    "sequence",
    "signals",
    "sources",
    "staged",
    "trading_day",
    "unavailable_requests",
    "weekly_cases",
    "window",
    "windows",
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


def provider(value: Json) -> str:
    route, _ = source_request(value)
    return route.split("/", 1)[0]


def unique_fields(pairs: list[tuple[str, object]]) -> Json:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError(DENIED)
    return result


PUBLIC_STATUS = (
    "开放申购",
    "暂停申购",
    "限大额",
    "暂停大额申购",
    "封闭期",
    "暂停赎回",
    "开放赎回",
    "暂停申赎",
    "未知",
    "待核",
)


def channel_terms(value: Json) -> None:
    """Terms come from outside the journal. Never accept a free-text receipt."""
    for key, item in value.items():
        if item is None:
            continue
        if key == "public_status":
            valid = item in PUBLIC_STATUS
        elif key == "pricing":
            valid = item in ("NAV", "EXCHANGE_CLOSE")
        elif key == "dividends":
            valid = item in ("TOTAL_RETURN", "ETF_PRICE_ONLY", "UNIT_NAV", "UNKNOWN")
        elif key in ("buy", "sell", "eligible"):
            valid = type(item) is bool
        elif key in ("apply_delay", "settle", "confirm"):
            valid = type(item) is int and item >= 0
        elif key in ("cutoff", "known_at", "until"):
            pattern = {
                "cutoff": r"\d\d:\d\d(?::\d\d)?",
                "known_at": DAY + r"T[0-9:Z+.-]+",
                "until": DAY,
            }
            valid = re.fullmatch(pattern[key], str(item)) is not None
        else:
            valid = (
                re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?", str(item)) is not None
            )
        if not valid:
            raise ValueError(DENIED)


# A retained row needs its exact earlier evidence, not just a matching provider name.
History = dict[tuple[str, str], set[str]]


def row_identity(row: Json) -> str:
    return json.dumps(row, sort_keys=True, separators=(",", ":"))


def check_quotes(
    series: Json,
    code: str,
    registered: set[str],
    *,
    captured: datetime | None = None,
    retained: set[str] | None = None,
    ranges: dict[str, tuple[str, str]] | None = None,
) -> None:
    statuses = ("CLOSED", "FINAL", "COMPLETE", "收盘")
    if (
        series.get("code") != code
        or not isinstance(series.get("rows"), list)
        or series.get("status", "CLOSED") not in statuses
        or ("basis" in series and series["basis"] not in PRICE_BASES)
    ):
        raise ValueError(DENIED)
    seen = set()
    for row in series["rows"]:
        if (
            not isinstance(row, dict)
            or not row.get("source")
            or not day(row.get("day"))
            or not stamp(row.get("known_at"))
            or not number(row.get("price"))
            or float(row["price"]) <= 0
            or ("basis" in row and row["basis"] not in PRICE_BASES)
            or row.get("status", "CLOSED") not in statuses
            or ("unit_nav" in row and (not number(row["unit_nav"]) or float(row["unit_nav"]) <= 0))
            or (
                "distribution" in row
                and (not number(row["distribution"]) or float(row["distribution"]) < 0)
            )
            or not isinstance(row.get("reinvest", {}), dict)
            or any(
                not day(d) or d > row["day"] or not number(factor) or float(factor) < 1
                for d, factor in row.get("reinvest", {}).items()
            )
            or (
                "amount" in row
                and row["amount"] is not None
                and (not number(row["amount"]) or float(row["amount"]) < 0)
            )
        ):
            raise ValueError(DENIED)
        known = datetime.fromisoformat(row["known_at"]).astimezone(LOCAL)
        if (
            row["day"] in seen
            or row["day"] > known.date().isoformat()
            or (captured is not None and known > captured)
        ):
            raise ValueError(DENIED)
        seen.add(row["day"])
        for key in ("source", "amount_source"):
            if key in row:
                ref = row[key]
                if not isinstance(ref, str) or (
                    ref not in registered and (not retained or row_identity(row) not in retained)
                ):
                    raise ValueError(DENIED)
                if ranges and ref in ranges:
                    start, end = ranges[ref]
                    if not start <= row["day"].replace("-", "") <= end and (
                        not retained or row_identity(row) not in retained
                    ):
                        raise ValueError(DENIED)
                if ref != "fixture" and not ref.endswith("-" + code):
                    raise ValueError(DENIED)


def checked_sources(raw: Json, history: History | None = None) -> set[str]:
    """Each raw observation needs a matching source in its own evidence packet."""
    if not stamp(raw.get("captured_at")) or raw.get("basis") not in PRICE_BASES:
        raise ValueError(DENIED)
    captured = datetime.fromisoformat(raw["captured_at"]).astimezone(LOCAL)
    if raw.get("calendar_basis") in SSE_NOTICES.values():
        proof = calendar(captured.date())
        if proof["source"] != raw["calendar_basis"] or raw.get("holidays") != proof["holidays"]:
            raise ValueError(DENIED)
    current: set[str] = set()
    ranges = {}
    for key, spec in raw["sources"].items():
        if registered_source(key, spec):
            current.add(key)
            _, params = source_request(spec)
            if "end" in params:
                ranges[key] = (params.get("beg", params.get("start", "")), params["end"])
        if datetime.fromisoformat(spec["retrieved_at"]) > captured:
            raise ValueError(DENIED)
    for code, series in raw["paths"].items():
        if (
            series.get("calendar") != "CN"
            or series.get("currency") != "CNY"
            or series.get("basis", raw["basis"]) not in PRICE_BASES
        ):
            raise ValueError(DENIED)
        retained = raw.get("retained", {}).get(code)
        prior = (
            history.get((code, retained))
            if history and retained and retained < str(captured.date())
            else None
        )
        check_quotes(series, code, current, captured=captured, retained=prior, ranges=ranges)
    if "fixture" not in raw["sources"]:
        for code, desc in raw.get("directions", {}).items():
            if PANEL.get(code) != (desc.get("category"), desc.get("name")):
                raise ValueError(DENIED)
    codes = set()
    for instrument in raw.get("funds", []):
        if not isinstance(instrument, dict) or instrument.get("code") in codes:
            raise ValueError(DENIED)
        codes.add(instrument.get("code"))
    weekly = [leg["instrument"] for leg in raw.get("shadow_plan", {}).get("weekly", [])]
    for instrument in [*raw.get("funds", []), raw.get("original"), *weekly]:
        if instrument is not None:
            source = instrument.get("source")
            code = instrument.get("code")
            if (
                not code
                or (
                    source != "fixture"
                    and "known_at" in instrument
                    and datetime.fromisoformat(instrument["known_at"]) > captured
                )
                or source not in raw["sources"]
                or source not in ("fixture", "profile-" + str(code))
            ):
                raise ValueError(DENIED)
    return current


def inspect(role: str, value: object) -> None:
    if role in {"provider", "raw", "state", "result", "series"} and not isinstance(value, dict):
        raise ValueError(DENIED)
    if role == "terms" and value is not None:
        if not isinstance(value, dict):
            raise ValueError(DENIED)
        channel_terms(value)
    if isinstance(value, list):
        if role not in LIST_ROLES:
            raise ValueError(DENIED)
        for item in value:
            inspect(role, item)
    elif isinstance(value, dict):
        if role in MAPS:
            pattern, subrole = MAPS[role]
            for key, item in value.items():
                if not re.fullmatch(pattern, key) or (pattern == DAY and not day(key)):
                    raise ValueError(DENIED)
                inspect(subrole, item)
                if role == "sources":
                    registered_source(key, item)
                if role == "points" and item.get("day") != key:
                    raise ValueError(DENIED)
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
            elif role == "four_weeks" and key == "missing":
                if not isinstance(item, list) or not all(day(d) for d in item):
                    raise ValueError(DENIED)
                continue
            elif role == "directory" and key == "previous":
                child = "trading_day"
            elif role == "count" and key == "excluded":
                if not all(
                    isinstance(n, int)
                    and k
                    in {
                        "跟踪标的不符",
                        "方向映射或持仓缺失",
                        "报价缺失或冲突",
                        "请求额度用尽",
                        "无份额跟踪证据",
                        "无跟踪标的",
                        "incomplete same-quarter holdings",
                        "ValueError",
                        "ReadTimeout",
                        "HTTPStatusError",
                    }
                    for k, n in item.items()
                ):
                    raise ValueError(DENIED)
                continue
            inspect(child, item)
    else:
        primitive(role, value)


def checked_report(value: Json) -> None:
    """Presentation is derived, not an open note field in the archive.

    Keep every original report byte and version. Reject mismatches rather than
    silently rewriting old evidence under a different renderer.
    """
    try:
        result = value["result"]
        expected = deepcopy(result)
        # S03 reports predate these optional diagnostics. Re-render a copy only.
        for key in ("calendar_gaps", "calendar_conflicts", "basis_gaps"):
            expected.setdefault(key, [])
        render_report(expected, value["state"])
        if any(expected[k] != result[k] for k in ("display_text", "weekly_text")):
            raise ValueError(DENIED)
    except (KeyError, TypeError, ArithmeticError, ValueError, IndexError):
        raise ValueError(DENIED) from None


def validate_file(
    name: str, content: str, sources: set[str] | None = None, history: History | None = None
) -> bool:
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
            rf"book/(?:(?:reports|records|snapshots)/[a-f0-9]{{24}}"
            rf"|series/{CODE}/{DAY}|continuity/(?:first|restored))\.json",
            name,
        ):
            raise ValueError(DENIED)
    inspect(role, value)
    if role == "snapshots":
        if not isinstance(value.get("raw"), dict):
            raise ValueError(DENIED)
        current = checked_sources(value["raw"], history)
        if sources is not None:
            sources.update(current)
    elif role == "series":
        check_quotes(value, name.split("/")[2], sources or set())
    elif role == "records":
        checked_report(value)
        state = value["state"]
        for key in ("marks", "fills", "price_observations"):
            for code, points in state.get(key, {}).items():
                check_quotes({"code": code, "rows": list(points.values())}, code, sources or set())
    return True


def public_archive(files: dict[str, str], *, allow_fixture: bool = False) -> dict[str, str]:
    """Single export admission for an entire immutable journal packet.

    Bind generated presentation to records, so even an interrupted first
    report cannot become an unattested outbound note.
    """
    try:
        return _public_archive(files, allow_fixture=allow_fixture)
    except (AttributeError, IndexError, KeyError, TypeError, ArithmeticError, ValueError):
        raise ValueError(DENIED) from None


def _public_archive(files: dict[str, str], *, allow_fixture: bool) -> dict[str, str]:
    sources: set[str] = set()
    accepted = {}
    snapshots = {}
    evidence = {
        json.loads(body)["result"]["evidence_id"]
        for name, body in files.items()
        if name.startswith("book/records/")
    }
    history: History = {}
    for name, body in files.items():
        if name.startswith("book/snapshots/"):
            snapshots[name] = json.loads(body).get("raw", {})
    for name in sorted(
        snapshots, key=lambda n: datetime.fromisoformat(snapshots[n]["captured_at"])
    ):
        validate_file(name, files[name], sources, history)
        accepted[name] = files[name]
        if name.split("/")[-1][:-5] in evidence:
            raw = snapshots[name]
            date_key = (
                datetime.fromisoformat(raw["captured_at"]).astimezone(LOCAL).date().isoformat()
            )
            for code, series in raw["paths"].items():
                history.setdefault((code, date_key), set()).update(
                    row_identity(r) for r in series["rows"]
                )
    for name, body in files.items():
        if name not in snapshots and validate_file(name, body, sources):
            accepted[name] = body
    bound: dict[str, Json] = {}
    for name, content in accepted.items():
        if not allow_fixture and (
            (name == "book/initial.json" and json.loads(content).get("account") == "fixture")
            or (
                name.startswith("book/snapshots/")
                and "fixture" in json.loads(content)["raw"]["sources"]
            )
        ):
            raise ValueError(DENIED)
        if name.startswith("book/records/"):
            result = json.loads(content)["result"]
            snapshot = snapshots.get("book/snapshots/" + result["evidence_id"] + ".json")
            if not snapshot or result["brief"].get("sources") != snapshot["sources"]:
                raise ValueError(DENIED)
            check_binding(snapshot, result["account_id"])
            report_name = "book/reports/" + result["record"].replace(chr(92), "/").split("/")[-1]
            if report_name in bound:
                raise ValueError(DENIED)
            bound[report_name] = result
    reports = {name for name in accepted if name.startswith("book/reports/")}
    if reports != set(bound) or any(
        json.loads(accepted[name]) != result for name, result in bound.items()
    ):
        raise ValueError(DENIED)
    return accepted
