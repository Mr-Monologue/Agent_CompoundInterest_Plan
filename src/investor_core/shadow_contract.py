"""Closed semantic contracts for the public archive boundary.

Schemas describe *where* data may appear; these contracts describe what a
primitive or provider request may mean. A syntactically permitted value is
not independent proof of its public provenance; that remains the admitted
feed host's responsibility. No network or private data is read here.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, datetime, time
from decimal import Decimal
from urllib.parse import parse_qsl, urlsplit

from investor_core.shadow_quality import SSE_NOTICES

DENIED = "未核实的公开研究归档结构或来源, 已阻止外传"
CODE = r"[0-9]{6}"
DAY = r"20[0-9]{2}-[0-9]{2}-[0-9]{2}"
SOURCE = (
    r"(?:catalog|fixture|(?:wind|sina|sohu|profile|actions|eastmoney|tencent)"
    rf"-{CODE}|top-{CODE}-{DAY})"
)
STAMP = (
    DAY + r"T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
    r"(?:Z|[+-](?:0[0-9]|1[0-3]):[0-5][0-9]|[+-]14:00)"
)
DECIMAL = r"-?[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?"
SINA = "quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
SOHU = "q.stock.sohu.com/hisHq"
EAST = "push2his.eastmoney.com/api/qt/stock/kline/get"
TENCENT = "web.ifzq.gtimg.cn/appstock/app/fqkline/get"
CATALOG = "fund.eastmoney.com/js/fundcode_search.js"
TOP = "fundf10.eastmoney.com/FundArchivesDatas.aspx"
ACTIONS = r"fundf10\.eastmoney\.com/fhsp_([0-9]{6})\.html"
PROFILE = r"fundf10\.eastmoney\.com/jbgk_([0-9]{6})\.html"
FIXTURE = "feed.invalid"


def matches(pattern: str, value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def day(value: object) -> bool:
    if not isinstance(value, str) or not matches(DAY, value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def stamp(value: object) -> bool:
    if not isinstance(value, str) or not matches(STAMP, value):
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def clock(value: object) -> bool:
    if not isinstance(value, str) or not matches(r"[0-9]{2}:[0-9]{2}(?::[0-9]{2})?", value):
        return False
    try:
        time.fromisoformat(value)
    except ValueError:
        return False
    return True


def number(value: object) -> bool:
    if type(value) not in (int, float, str):
        return False
    text = str(value)
    if len(text) > 80 or not matches(DECIMAL, text):
        return False
    try:
        d = Decimal(text)
        return d.is_finite() and abs(d) <= Decimal("1e24")
    except ArithmeticError:
        return False


def integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 10**9


def digest(value: object) -> bool:
    return matches(r"[0-9a-f]{24}", value)


def boolean(value: object) -> bool:
    return type(value) is bool


def public_text(value: object) -> bool:
    """Explicit text slots for public labels or deterministic report presentation."""
    return (
        isinstance(value, str)
        and len(value) <= 16000
        and not re.search(r"[\x00-\x08\x0b-\x1f\x7f]", value)
        and not re.search(
            r"(?i)https?://|(?:[A-Z]:[\\/]|/(?:home|Users)/)|"
            r"订单号|交易流水号|客户编号|确认份额|实付金额",
            value,
        )
        and not value.lstrip().startswith(("{", "[", '"'))
    )


Rule = Callable[[object], bool]


def exact(*choices: object) -> Rule:
    return lambda value: value in choices


def pattern(regex: str) -> Rule:
    return lambda value: matches(regex, value)


def compact_day(value: object) -> bool:
    return (
        isinstance(value, str)
        and matches(r"20[0-9]{6}", value)
        and day(value[:4] + "-" + value[4:6] + "-" + value[6:])
    )


def count_param(value: object) -> bool:
    return isinstance(value, str) and matches(r"[1-9][0-9]{0,3}", value) and 1 <= int(value) <= 1000


# The URL is a structured request, not free text. Each route has its own
# parameter grammar; optional parameters preserve legacy public receipts.
ROUTES: dict[str, dict[str, Rule]] = {
    "mcp.windalice.com/vserver_fund_data/mcp/": {},
    SINA: {
        "symbol": pattern(r"(?:sh|sz)" + CODE),
        "scale": exact("240"),
        "ma": exact("no"),
        "datalen": count_param,
    },
    SOHU: {
        "code": pattern("cn_" + CODE),
        "start": compact_day,
        "end": compact_day,
        "stat": exact("0"),
        "order": exact("D"),
        "period": exact("d"),
        "rt": exact("json"),
    },
    EAST: {
        "secid": pattern(r"[01]\." + CODE),
        "klt": exact("101"),
        "fqt": exact("0", "1", "2"),
        "beg": compact_day,
        "end": compact_day,
        "lmt": count_param,
        "fields1": exact("f1,f2,f3,f4,f5,f6"),
        "fields2": exact("f51,f52,f53,f54,f55,f56,f57"),
    },
    TENCENT: {"param": pattern(r"(?:sh|sz)" + CODE + r",day,,,20,")},
    CATALOG: {},
    TOP: {
        "type": exact("jjcc"),
        "code": pattern(CODE),
        "topline": count_param,
        "year": pattern(r"20[0-9]{2}"),
        "month": exact("3", "6", "9", "12"),
    },
    FIXTURE: {},
}


def source_request(value: dict[str, object]) -> tuple[str, dict[str, str]]:
    """Validate the complete metadata envelope, including all query values."""
    if (
        not value.keys() <= {"url", "retrieved_at", "sha256"}
        or not isinstance(value.get("url"), str)
        or ("retrieved_at" in value and not stamp(value["retrieved_at"]))
        or ("sha256" in value and not matches(r"[0-9a-f]{64}", value["sha256"]))
    ):
        raise ValueError(DENIED)
    raw = str(value["url"])
    # Reject parser normalization of whitespace/control characters.
    if not raw.isascii() or re.search(r"[\s\x00-\x1f\x7f]", raw) or len(raw) > 2048:
        raise ValueError(DENIED)
    try:
        url = urlsplit(raw)
        route = url.netloc + url.path
        specification = ROUTES.get(route)
        if matches(PROFILE, route) or matches(ACTIONS, route):
            specification = {}
        pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
        params = dict(pairs)
        if specification is None:
            raise ValueError(DENIED)
        if (
            url.scheme != "https"
            or url.fragment
            or url.username is not None
            or len(pairs) != len(params)
            or not params.keys() <= specification.keys()
            or any(not specification[key](item) for key, item in params.items())
        ):
            raise ValueError(DENIED)
        for start in ("start", "beg"):
            if start in params and "end" in params and params[start] > params["end"]:
                raise ValueError(DENIED)
    except ValueError:
        raise ValueError(DENIED) from None
    return route, params


def registered_source(key: str, value: dict[str, object]) -> bool:
    """Bind every registry role (not only quotes) to its public resource identity.

    Returns whether this resource may be referenced by a normalized daily quote.
    """
    route, params = source_request(value)
    if not stamp(value.get("retrieved_at")):
        raise ValueError(DENIED)
    if key == "fixture" and route == FIXTURE:
        return True
    if not matches(r"[0-9a-f]{64}", value.get("sha256")):
        raise ValueError(DENIED)
    if (
        matches("wind-" + CODE, key)
        and value["url"] == "https://mcp.windalice.com/vserver_fund_data/mcp/"
    ):
        return True
    if matches("actions-" + CODE, key) and route == f"fundf10.eastmoney.com/fhsp_{key[8:]}.html":
        return False
    if key == "catalog" and route == CATALOG:
        return False
    if (
        key.startswith("profile-")
        and matches(PROFILE, route)
        and route.endswith("/jbgk_" + key[8:] + ".html")
    ):
        return False
    if key.startswith("top-") and route == TOP:
        code, period = key[4:10], key[11:]
        if (
            day(period)
            and period[5:] in {"03-31", "06-30", "09-30", "12-31"}
            and params
            == {
                "type": "jjcc",
                "code": code,
                "topline": "10",
                "year": period[:4],
                "month": str(int(period[5:7])),
            }
        ):
            return False
    kind, _, code = key.partition("-")
    symbol = ("sh" if code.startswith("5") else "sz") + code
    quotes = {
        "sina": (SINA, "symbol", symbol),
        "sohu": (SOHU, "code", "cn_" + code),
        "eastmoney": (EAST, "secid", ("1." if symbol.startswith("sh") else "0.") + code),
        "tencent": (TENCENT, "param", symbol + ",day,,,20,"),
    }
    if matches(CODE, code) and kind in quotes:
        expected_route, field, expected = quotes[kind]
        if (
            route == expected_route
            and params.keys() == ROUTES[expected_route].keys()
            and params.get(field) == expected
        ):
            return True
    raise ValueError(DENIED)


# Explicit primitive classes. Containers are still validated by the structural
# schema; a newly introduced scalar slot needs a contract before export.
SCALARS: dict[str, Rule] = {}


def fields(names: str, rule: Rule) -> None:
    for name in names.split():
        if name in SCALARS:
            raise RuntimeError("duplicate public scalar contract: " + name)
        SCALARS[name] = rule


fields("weekly_channel", exact("支付宝"))
fields("weekly_day", exact(2))
fields("code direction proxy reference priority public_code", pattern(CODE))
fields(
    "locked_day query_date day days dates valuation asof available cancel_on control_end "
    "earliest_pricing end "
    "first_capture fixed_review_day gap_on "
    "horizon_end period review_on start through until "
    "verified_start window calendar_conflicts calendar_gaps holidays missed coverage_gaps "
    "on_time_public_days unavailable_requests trading_day",
    day,
)
fields(
    "reviewed_at disclosed_at captured_at known_at opened_at retrieved_at universe_at plan_at",
    stamp,
)
fields("cutoff", lambda value: stamp(value) or clock(value))
fields(
    "application confirmation pricing",
    lambda value: day(value) or value in ("NAV", "EXCHANGE_CLOSE"),
)
fields("close_binding digest evidence evidence_id id initial new ongoing due", digest)
fields("sha256 session", pattern(r"[0-9a-f]{64}"))
fields(
    "manager_verified wind_robust active archive_allowed buy sell eligible calendar_verified "
    "channels_verified "
    "disclosures_verified complete close_complete close_confirmed closed final is_final "
    "valuation_only "
    "market_closed funded historical_membership horizon_complete live price_only public_only "
    "regular_due selected simulation_only wrong_20",
    boolean,
)
fields(
    "admitted_count amount_coverage apply_delay breadth budget_excluded confirm days_to_double "
    "hits horizon latency_calendar_days listed_equity_etf low_vol_families matched n other "
    "outside_equity_etf pending requests retained_names settle signal_life timeout_s total "
    "touched_double unavailable verified_days wrong_exits windows coverage missing "
    "not_allocated sessions",
    integer,
)
fields(
    "volume "
    "account_end account_principal account_return_pct amount arm before_explicit_fees buy_fee "
    "candidate_vs_reference_pp cash_control cash_interest change_pct concentration delta "
    "distribution "
    "double_pct drawdown_pct edge20 edge5 entry_move entry_units equity exit_slippage fee fees "
    "giveback_pct gross_cny invested_pct legacy_missed_cny mae_pct max_risk_cny "
    "median_days_to_touch "
    "median_pct mfe_pct min_redeem_units min_remaining_units minimum missed_cny net net_cny "
    "net_vs_hold_cny occupied opening opening_cash period_fees premium price price_only_cny "
    "price_rebound_cny principal profit_retained_pct proxy_overlap receivable reserved "
    "return20 return5 "
    "return_pct return_pp risk rounding_cny sell_fee spendable start_price stop trail turnover_pct "
    "uninvested_cny unit_nav units value volatility_pct worst_pct public_number",
    number,
)
fields("admitted", lambda value: boolean(value) or integer(value))
fields("cash market", lambda value: boolean(value) or number(value))
fields("limit", number)
PRICE_BASES = ("TOTAL_RETURN", "UNIT_NAV", "ETF_PRICE_ONLY")
fields("data_version", exact(*PRICE_BASES))
fields("basis", public_text)
fields(
    "calendar_basis",
    exact(*SSE_NOTICES.values(), "沪深 300 ETF 有报价的交易日, 未取得独立交易所日历", "样本交易日"),
)
fields("currency", exact("CNY"))
fields("calendar", exact("CN"))
fields("mode", exact("PUBLIC", "PUBLIC_REPLAY", "HISTORICAL", "SYNTHETIC"))
fields("venue", exact("ETF", "OTC"))
fields("dividends", exact("TOTAL_RETURN", "ETF_PRICE_ONLY", "UNIT_NAV", "UNKNOWN"))
fields("session_status", exact("CLOSED"))
fields("timezone", exact("Asia/Shanghai"))
fields("quality", exact("WARNING", "UNVERIFIED", "OK"))
fields("style exit", exact("dynamic", "staged"))
fields(
    "entry modes signals", lambda value: value in ("breakout", "recovery", "cash") or digest(value)
)
fields(
    "version legacy_version review_version",
    lambda value: digest(value) or value in ("S02.1", "S03.1", "S02-R1"),
)
fields("signal", day)
fields("sequence", lambda value: integer(value) or public_text(value))
fields("allocation dynamic staged regular", lambda value: boolean(value) or public_text(value))
fields("account account_id", pattern(r"[0-9a-f]{32}|fixture"))
fields(
    "record snapshot previous",
    lambda value: matches(
        r"(?:shadow://|[^\r\n]*/|[^\r\n]*\\)(?:reports|snapshots)[/\\][0-9a-f]{24}\.json",
        value,
    ),
)
fields(
    "source", lambda value: digest(value) or matches(SOURCE, value) or value == "controlled-test"
)
fields("amount_source sources", pattern(SOURCE))
fields("url", lambda value: isinstance(value, str))  # source_request checks the entire envelope.
fields(
    "action actions alternatives bias blocked change cost cost_basis counter "
    "decision display_text evaluation invalidate invalidation kind labels no_action profile "
    "public_status reason regular_block review review_status status strength tool_block trade "
    "trigger weekly_text public_reason",
    public_text,
)
fields(
    "name family target public_label",
    lambda value: (
        isinstance(value, str) and len(value) <= 160 and "\n" not in value and public_text(value)
    ),
)
fields("category", exact("宽基", "行业", "主题", "风格"))
fields("outside exit_blocked", lambda value: boolean(value) or public_text(value))
fields("realized_double", boolean)
fields("reinvest", number)


fields("dependency_rule", lambda value: value == "S04-NAV-2")


def primitive(role: str, value: object) -> None:
    # Optional absence carries no content; provider required fields and
    # observation semantics are checked separately.
    if value is None:
        return
    rule = SCALARS.get(role)
    if rule is None or not rule(value):
        raise ValueError(DENIED)
