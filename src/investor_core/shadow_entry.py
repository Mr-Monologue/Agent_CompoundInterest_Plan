"""Prepare a source-bound close on the protected feed host. Never grant data rights."""

from __future__ import annotations

import hashlib
import html
import re
from datetime import date, datetime
from decimal import Decimal as D

from investor_core.personal_brief import Json
from investor_core.satellite_radar import clock
from investor_core.shadow_contract import registered_source, source_request
from investor_core.wind_window import sessions


def action_evidence(
    code: str, body: bytes, receipt: Json, cut: datetime
) -> tuple[Json, list[Json]]:
    """Verify the captured disclosure locally. No HTML belongs in the journal."""
    if (
        receipt["url"] != f"https://fundf10.eastmoney.com/fhsp_{code}.html"
        or hashlib.sha256(body).hexdigest() != receipt["sha256"]
    ):
        raise ValueError("分红拆分凭证不符")
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", body.decode())).split())
    _, start, rest = text.partition("分红发放日 ")
    history, middle, rest = rest.partition("拆分详情")
    _, heading, rest = rest.partition("拆分折算比例 ")
    splits, end, _ = rest.partition("分红送配公告")
    events = re.findall(r"\d{4}年 [0-9-]{10} ([0-9-]{10}) 每10份派现金([.0-9]+)元", history)
    first = sessions(cut.date())[0]
    dates = re.findall(r"\d{4}-\d{2}-\d{2}", splits)
    if (
        code not in text[:200]
        or not all((start, middle, heading, end))
        or len(events) != history.count("年 ")
        or (not events and "暂无分红信息" not in history)
        or (not dates and "暂无" not in splits)
        or any(date.fromisoformat(d) >= first for d in dates)
        or len(dates) < splits.count("年 ")
    ):
        raise ValueError("分红拆分不完整或需另行复权")
    return receipt, [
        dict(ex_date=d, cash_per_unit=str(D(amount) / 10))
        for d, amount in events
        if first <= date.fromisoformat(d) <= cut.date()
    ]


def total_return_window(
    path: Json, bars: Json, sources: Json, actions: Json, distributions: list[Json], cut: datetime
) -> Json:
    """Use only a verified, split-free and ex-dividend-free ETF window.

    bars is the decoded Sina response. The host supplies the independently
    checked distribution/split receipt and resolved Sohu turnover rows.
    No back-adjustment of a live position is inferred from a price chart.
    """
    code = path["code"]
    days = list(map(str, sessions(cut.date())))
    price_key, amount_key = "sina-" + code, "sohu-" + code
    if (
        days[-1] != str(cut.date())
        or path.get("conflicts")
        or path.get("dividends")
        or distributions != []
        or actions.get("url") != f"https://fundf10.eastmoney.com/fhsp_{code}.html"
        or not re.fullmatch("[a-f0-9]{64}", actions.get("sha256", ""))
        or not registered_source(price_key, sources[price_key])
        or not registered_source(amount_key, sources[amount_key])
    ):
        raise ValueError("需完整复权凭证或存在行情冲突")
    receipts = [actions, sources[price_key], sources[amount_key]]
    times = [clock(v["retrieved_at"]) for v in receipts]
    if any(t.date() != cut.date() or t.hour < 15 or t > cut for t in times):
        raise ValueError("非当日已知收盘证据")
    _, query = source_request(sources[amount_key])
    rows = path["rows"][-21:]
    if [r["day"] for r in rows] != days or sorted(bars)[-21:] != days:
        raise ValueError("交易日窗口不完整")
    normalized = []
    for i, row in enumerate(rows):
        day = row["day"]
        bar = bars[day]
        if any(
            row.get(k, True) is not True
            for k in ("complete", "is_final", "final", "closed", "close_confirmed")
        ) or row.get("status", "CLOSED") not in {"CLOSED", "FINAL", "COMPLETE", "收盘"}:
            raise ValueError("未定稿行情")
        close, low, high, volume = (D(str(bar[k])) for k in ("close", "low", "high", "volume"))
        if not (
            all(v.is_finite() for v in (close, low, high, volume))
            and 0 < low <= close <= high
            and close == D(row["price"])
            and volume > 0
            and volume % 1 == 0
        ):
            raise ValueError("量价冲突")
        point = dict(day=day, price=str(close), source=price_key, known_at=max(times).isoformat())
        if i >= 11:
            if (
                row.get("amount_source", row["source"]) != amount_key
                or not query["start"] <= day.replace("-", "") <= query["end"]
                or row.get("amount") is None
            ):
                raise ValueError("成交额凭证未覆盖交易日")
            amount = D(str(row["amount"]))
            if not amount.is_finite() or not low * volume <= amount <= high * volume:
                raise ValueError("成交额与成交量、日内价格区间不符")
            point.update(amount=str(amount), amount_source=amount_key)
        normalized.append(point)
    return {**path, "basis": "TOTAL_RETURN", "rows": normalized}


def prepare_close(
    raw: Json,
    prices: Json,
    actions: Json,
    mandate: Json,
    profiles: Json,
    cut: datetime,
    *,
    weekly_terms: Json | None = None,
) -> Json:
    """Stage evidence for host review. Never copy an earlier authorization.

    Use fresh market sources, not an old snapshot's retained rows. Keep
    availability errors separate from conflicts and only retire a transport
    gap after the complete replacement series has passed all checks.
    """
    from copy import deepcopy

    from investor_core.satellite_sources import PANEL
    from investor_core.shadow_archive import checked_sources
    from investor_core.shadow_forward import validate_weekly
    from investor_core.shadow_quality import calendar

    packet = deepcopy(raw)
    packet.pop("admission", None)
    end = cut.date()
    notice = calendar(end)
    if (
        raw["mode"] != "PUBLIC"
        or raw.get("sample") is not None
        or raw["basis"] != "ETF_PRICE_ONLY"
        or clock(raw["captured_at"]).hour < 15
        or clock(raw["captured_at"]) > cut
        or clock(raw["captured_at"]).date() != end
        or set(raw["directions"]) != set(PANEL)
        or not notice["source"]
        or raw["calendar_basis"] != notice["source"]
        or raw["holidays"] != notice["holidays"]
    ):
        raise ValueError("市场或日历证据不符")
    codes = set(PANEL)
    for fund in raw["funds"]:
        if fund["venue"] != "ETF":
            raise ValueError("不得以场内收盘价代替净值")
        codes.add(fund["code"])
    if set(raw["paths"]) != codes or any(c != p["code"] for c, p in raw["paths"].items()):
        raise ValueError("路径与标的不符")
    for code in sorted(codes):
        receipt, body = actions[code]
        proof, events = action_evidence(code, body, receipt, cut)
        packet["paths"][code] = total_return_window(
            raw["paths"][code], prices[code], raw["sources"], proof, events, cut
        )
        packet["sources"]["actions-" + code] = proof
        for provider in ("sohu", "sina", "eastmoney", "tencent"):
            key = provider + "-" + code
            if packet["gaps"].get(key) == "HTTPStatusError":
                del packet["gaps"][key]
    packet.pop("retained", None)
    packet["captured_at"] = cut.isoformat()
    packet["basis"] = "TOTAL_RETURN"
    legs = []
    for code, amount in mandate["amounts"].items():
        key = "profile-" + code
        packet["sources"][key] = profiles[code]
        legs.append(
            dict(
                amount=amount,
                instrument=dict(
                    code=code,
                    venue="OTC",
                    source=key,
                    known_at=profiles[code]["retrieved_at"],
                    terms=(weekly_terms or {}).get(code),
                ),
            )
        )
    packet["shadow_plan"] = dict(
        known_at=mandate["known_at"],
        weekly_day=mandate["weekday"],
        weekly_channel=mandate["channel"],
        weekly=legs,
    )
    validate_weekly(packet["shadow_plan"], cut)
    checked_sources(packet)
    return packet


def review_id(packet: Json, account: str) -> str:
    """Content binding only. Data rights and verification come from the protected host."""
    from investor_core.personal_advice import version_key

    proof = packet["admission"]
    return version_key(
        {
            "account": account,
            "packet": {
                **packet,
                "admission": {k: v for k, v in proof.items() if k != "close_binding"},
            },
        }
    )


def check_binding(packet: Json, account: str) -> None:
    """Recheck the host's reviewed digest at ingestion and on archive readback."""
    sources = packet.get("sources", {})
    wind_codes = {k[5:] for k in sources if k.startswith("wind-")}
    if wind_codes:
        from investor_core.wind_entry import verify_wind

        verify_wind(packet)
    receipts = {k[8:] for k in sources if k.startswith("actions-")}
    if not wind_codes and not receipts and "close_binding" not in packet.get("admission", {}):
        return
    required = (
        wind_codes
        | set(packet["directions"])
        | {f["code"] for f in packet.get("funds", []) if f["venue"] == "ETF"}
    )
    if (
        not account
        or required != receipts
        or not packet.get("admission")
        or packet["admission"].get("archive_allowed") is not True
        or not packet["admission"].get("source")
        or packet["admission"].get("close_binding") != review_id(packet, account)
    ):
        raise ValueError("复权证据未绑定获准账户和完整收盘包")


def close_review(packet: Json, cut: datetime) -> Json:
    """Evidence for the host review, never a substitute for its archive authorization."""
    from investor_core.satellite_radar import candidates, gate, sense
    from investor_core.shadow_forward import closing_data
    from investor_core.shadow_quality import calendar

    public = closing_data(packet, cut)
    radar = sense(public, cut)
    period = public["directory"]["period"]
    previous = public["directory"]["previous"]
    refs = public["sources"]
    end = str(cut.date())
    examined = candidates(public, radar, cut, {}, approved_feed=True)
    disclosed = {}
    for f in public["funds"]:
        code, proxy = f["code"], f["proxy"]
        required = [
            "catalog",
            "profile-" + code,
            "profile-" + proxy,
            f"top-{proxy}-{period}",
            f"top-{code}-{period}",
            f"top-{code}-{previous}",
        ]
        disclosed[code] = (
            code in examined["tools"]
            and len(f["basket"]) == len(f["previous"]) == 10
            and all(k in refs and clock(refs[k]["retrieved_at"]) <= cut for k in required)
        )
    trades = {f["code"]: gate(f, end) for f in public["funds"]}
    for leg in public["shadow_plan"]["weekly"]:
        f = leg["instrument"]
        trades[f["code"]] = gate(f, end, D(leg["amount"]))
    notice = calendar(cut.date())
    return {
        "calendar_verified": bool(
            notice["source"]
            and public["calendar_basis"] == notice["source"]
            and public["holidays"] == notice["holidays"]
        ),
        "complete_close": bool(
            not radar.get("blocked")
            and radar["sessions"][-1] == end
            and radar["coverage"][0] == radar["coverage"][1] == radar["amount_coverage"]
            and not public.get("gaps")
            and not set(radar["gaps"]).intersection(public["directions"])
        ),
        "disclosures": disclosed,
        "trades": trades,
        "missing_nav": [
            leg["instrument"]["code"]
            for leg in public["shadow_plan"]["weekly"]
            if end not in radar["paths"].get(leg["instrument"]["code"], {})
        ],
        "archive_allowed": packet.get("admission", {}).get("archive_allowed") is True,
    }
