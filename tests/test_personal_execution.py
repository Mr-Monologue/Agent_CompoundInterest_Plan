"""Isolated advice lifecycle, including the normal CLI. No production database."""

import hashlib
import json
from datetime import date, datetime

import pytest

from investor_core import personal_advice, personal_execution
from investor_core.daily_client import main
from investor_core.personal_execution import reviews, track_advice

WEEK = ["2025-05-05", "2025-05-11"]
DAY = "2025-05-09"
CODE = "999111"
REF = "isolated-order-1"


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def setup(tmp_path, monkeypatch, capsys, request):
    now = datetime.fromisoformat("2025-05-05T09:00:00+08:00")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    def clock(stamp):
        nonlocal now
        now = datetime.fromisoformat(stamp + "+08:00")
        return now.isoformat()

    monkeypatch.setattr(personal_advice, "datetime", Clock)
    monkeypatch.setattr(personal_execution, "datetime", Clock)
    packet = write(tmp_path / "daily.json", {})
    monkeypatch.setenv("VALUE_DCA_PERSONAL_PACKET", str(packet))

    def cli(*args):
        monkeypatch.setattr(
            "sys.argv",
            ["investor-assistant", "--json", "research-brief", "--personal", *map(str, args)],
        )
        main()
        return json.loads(capsys.readouterr().out)

    observed = {"checked_at": now.isoformat(), "source": "isolated channel evidence"}
    terms = {
        "week": WEEK,
        "budget_cny": "100",
        "comparison_cny": "100",
        "orders": dict(observed, week=WEEK, occupied_cny=0, remaining_nasdaq_cny=0),
        "research": dict(observed, finding="isolated evidence"),
        "channels": {
            CODE: dict(
                observed,
                available_cny=100,
                min_cny=1,
                fee_basis="amount-specific quote",
                fee_source="fee schedule",
            )
        },
        "candidates": {"buy": {CODE: "60", "cash": "40"}, "hold": {"cash": "100"}},
        "preferred": "buy",
        "reason": "fixture",
        "tradeoff": "fixture cost",
        "reconsider_if": "terms change",
        "entry_rule": "morning application Monday",
        "review_on": DAY,
        "cash_rule": "nominal for candidates",
        "valuation_rules": {
            "valuation_on": DAY,
            "cash_basis": "nominal",
            "share_rounding": "half_up_2dp",
            "distributions": "cash",
            "entries": {
                CODE: {
                    "apply_at": WEEK[0] + "T10:00:00+08:00",
                    "nav_date": WEEK[0],
                    "fees_by_gross_cny": {"60.00": "0.60"},
                }
            },
        },
    }
    if getattr(request, "param", None) == "discovery":
        args, _, _ = screen_fixture(tmp_path, packet, cli, monkeypatch)
        terms["research"] = cli(*args)["discoveries"][0]["research"]
        terms["outcome_test"] = {"alternative": "hold", "minimum_edge_cny": "5.00"}
    proposal = write(tmp_path / "proposal.json", terms)
    original = cli("--record-advice", proposal)
    assert cli("--record-advice", proposal) == original
    stamp = clock("2025-05-05T09:05:00")
    decision = {
        "kind": "decision",
        "version": original["version"],
        "observed_at": stamp,
        "source": "fixture statement",
        "choice": "modified",
        "statement": "只买50元",
    }
    event_file = write(tmp_path / "event.json", decision)
    choice = cli("--track-advice", event_file)
    assert cli("--track-advice", event_file) == choice
    stamp = clock("2025-05-05T09:10:00")
    order = {
        "code": CODE,
        "external_order_number": REF,
        "platform_status": "交易进行中",
        "submitted_at": stamp,
        "requested_cny": "50.00",
    }
    orders = write(tmp_path / "orders.json", {"week": WEEK, "orders": [order]})
    link = {
        "kind": "order_link",
        "version": original["version"],
        "decision": choice["id"],
        "observed_at": stamp,
        "order_ref": REF,
        "orders_file": orders.name,
        "source": "explicit identification of this application",
    }
    write(event_file, link)
    assert cli("--track-advice", event_file) == cli("--track-advice", event_file)
    (row,) = reviews(packet, {}, {}, date.fromisoformat(WEEK[0]))
    assert row["actual"]["orders"][0]["status"] == "交易进行中"
    assert row["actual"]["value_cny"] is None
    return tmp_path, packet, cli, clock, original, terms, link, order


def prepare_outcome(context):
    root, packet, _, clock, recommendation, _, link, order = context
    clock("2025-05-12T12:00:00")
    receipt = root / "receipt.txt"
    receipt.write_text("isolated final receipt")
    nav_source = write(
        root / "nav.json",
        {
            "fund_code": CODE,
            "source_url": "issuer",
            "row": [WEEK[0], "1.0000"],
            "query_time": "2025-05-12T12:00:00+08:00",
        },
    )
    order.update(
        platform_status="买入成功",
        nav_date=WEEK[0],
        nav="1.0000",
        confirmed_shares="49.50",
        fee_cny="0.50",
        confirmed_amount_cny="49.50",
        confirmed_on="2025-05-12",
        confirmation_evidence=receipt.name,
        nav_date_basis="isolated NAV match",
        nav_date_note="receipt omits NAV date",
        nav_date_source={
            "evidence": nav_source.name,
            "sha256": checksum(nav_source),
            "url": "issuer",
            "queried_on": "2025-05-12",
        },
        posted_status="平台已确认、尚未生产入账",
    )
    write(
        root / link["orders_file"],
        {
            "orders": [order, order],
            "week": WEEK,
            "budget_cny": 100,
            "additional_planned_cny": 0,
            "carry_forward_cny": 0,
            "held_cny": {"002340_manual": 50, "nasdaq_shared": 0},
            "updated_on": "2025-05-12",
            "corrections": [],
            "evidence": {"final_receipts": {REF: {"sha256": checksum(receipt)}}},
        },
    )
    quotes = {
        CODE: {
            "code": CODE,
            "source": {"url": "issuer", "retrieved_at": "2025-05-12"},
            "observations": [{"date": WEEK[0], "nav": "1"}, {"date": DAY, "nav": "1.10"}],
        }
    }
    outcome = {
        "version": recommendation["version"],
        "observed_on": "2025-05-12",
        "quotes": quotes,
        "actual": {
            "order_refs": [REF],
            "source": "matched all applications",
            "through": DAY,
            "cash_source": "cash statement",
            "cash_income_cny": "0.05",
            "events_source": "checked full period against receipts",
        },
        "fund_actions": {
            CODE: {
                "from": WEEK[0],
                "through": DAY,
                "source": "issuer distribution record",
                "events": [],
            }
        },
    }
    evidence_file = write(root / "endpoint.json", outcome)
    config = {
        "orders": link["orders_file"],
        "order_refs": [REF],
        "events": [],
        "snapshot": "snapshot.json",
        "diagnosis": "research.json",
        "baseline_note": "fixture",
        "advice_outcomes": {recommendation["version"]: evidence_file.name},
    }
    write(packet, config)
    write(root / config["snapshot"], {"asof": WEEK[0], "holdings": []})
    write(
        root / config["diagnosis"],
        {
            "funds": {},
            "compiled_on": WEEK[0],
            "scope": "isolated",
            "geography": "unknown",
            "next_holdings": "next disclosure",
        },
    )
    return outcome, config, evidence_file


def test_cli_confirmed_execution_and_equal_principal_comparison(setup):
    root, packet, cli, *_ = setup
    _, config, evidence_file = prepare_outcome(setup)
    result = cli("--end", "2025-05-12", "--quotes", evidence_file)
    (review,) = result["advice_execution"]
    assert review["actual"]["held_principal_cny"] == "50.00"
    assert review["actual"]["value_cny"] == "104.50"
    assert review["actual"]["orders"][0]["confirmed_on"] == "2025-05-12"
    assert review["week"] == WEEK and len(review["actual"]["orders"]) == 1
    assert review["candidates"]["buy"]["value_cny"] == "105.34"
    assert review["candidates"]["hold"]["value_cny"] == "100.00"
    assert review["preferred_minus_alternative_cny"] == {"hold": "5.34"}
    assert review["actual_minus_preferred_cny"] == "-0.84"
    assert "实际相对首选 -0.84 元" in result["display_text"]
    assert "假设首选相对“hold”5.34 元" in result["full_text"]
    baseline = write(root / "previous.json", result)
    repeated = cli("--end", "2025-05-12", "--quotes", evidence_file, "--previous", baseline)
    assert repeated["advice_execution"] == [review] and "均无变化" in repeated["display_text"]
    (earlier,) = reviews(packet, config, {}, date.fromisoformat(DAY))
    assert earlier["actual"]["orders"][0]["status"] == "交易进行中"
    assert earlier["actual_minus_preferred_cny"] is None


def test_late_endpoint_and_loss_do_not_override_reason(setup):
    _, packet, _, *_ = setup
    outcome, config, file = prepare_outcome(setup)
    quote = outcome["quotes"][CODE]
    quote["observations"].pop()
    outcome["reassessment"] = {
        "finding": "unchanged terms",
        "source": "separate disclosure",
        "conclusion": "未触发反证, 维持原安排",
    }
    write(file, outcome)
    end = date(2025, 5, 12)
    assert reviews(packet, config, {}, end)[0]["actual_minus_preferred_cny"] is None
    late = {CODE: dict(quote, observations=[{"date": DAY, "nav": "0.9"}])}
    (row,) = reviews(packet, config, late, end)
    assert row["preferred_minus_alternative_cny"] == {"hold": "-6.54"}
    assert row["reassessment"]["conclusion"] == "未触发反证, 维持原安排"
    late[CODE]["observations"].append({"date": WEEK[0], "nav": "2"})
    assert reviews(packet, config, late, end)[0]["actual_minus_preferred_cny"] is None


def test_version_binding_and_conflicting_reuse(setup):
    root, packet, cli, clock, original, terms, link, _ = setup
    terms["preferred"] = "hold"
    stamp = clock("2025-05-05T09:20:00")
    revised = cli("--record-advice", write(root / "revision.json", terms))
    assert revised["previous_version"] == original["version"]
    event = root / "event.json"
    with pytest.raises(ValueError, match="another advice version"):
        track_advice(
            packet, write(event, dict(link, version=revised["version"], observed_at=stamp))
        )
    decision = {
        "kind": "decision",
        "version": revised["version"],
        "observed_at": stamp,
        "source": "fixture",
        "choice": "candidate",
        "candidate": "hold",
        "statement": "hold",
    }
    picked = track_advice(packet, write(event, decision))
    with pytest.raises(ValueError, match="predates"):
        track_advice(
            packet,
            write(
                event,
                dict(link, version=revised["version"], observed_at=stamp, decision=picked["id"]),
            ),
        )
    with pytest.raises(ValueError, match="already linked"):
        track_advice(packet, write(event, dict(link, source="conflicting claim")))
    with pytest.raises(ValueError, match="not found"):
        track_advice(packet, write(event, dict(link, order_ref="missing ref")))
    a, b = reviews(packet, {}, {}, date.fromisoformat(WEEK[0]))
    assert len(a["actual"]["orders"]) == 1 and not b["actual"]["orders"]
    assert b["actual"]["value_cny"] is None


def test_missing_evidence_and_verified_dividends_affect_only_supported_rows(setup):
    root, packet, *_ = setup
    outcome, config, path = prepare_outcome(setup)
    event = {
        "event_id": "cash1",
        "kind": "cash_dividend",
        "record_on": "2025-05-06",
        "paid_on": DAY,
        "source": "issuer payout",
        "net_cny_per_share": "0.10",
    }
    outcome["fund_actions"][CODE]["events"] = [event, event]
    outcome["events"] = [
        {
            "event_id": "actual1",
            "order_reference": REF,
            "kind": "cash_dividend",
            "date": DAY,
            "verified": True,
            "source": "specific receipt",
            "net_cash": "4.95",
            "shares": "0",
        }
    ]
    write(path, outcome)
    (row,) = reviews(packet, config, {}, date(2025, 5, 12))
    assert (
        row["actual"]["value_cny"] == "109.45" and row["candidates"]["buy"]["value_cny"] == "111.28"
    )
    outcome["actual"].pop("cash_source")
    outcome["quotes"][CODE]["observations"][-1]["date"] = "2025-05-12"
    write(path, outcome)
    (row,) = reviews(packet, config, {}, date(2025, 5, 12))
    assert row["actual"]["value_cny"] is None and row["candidates"]["buy"]["value_cny"] is None
    assert row["candidates"]["hold"]["value_cny"] == "100.00"
    assert all(v is None for v in row["preferred_minus_alternative_cny"].values())
    (root / "receipt.txt").write_text("tampered")
    with pytest.raises(ValueError, match="checksum"):
        reviews(packet, config, {}, date(2025, 5, 12))


@pytest.mark.parametrize("condition", ["capacity", "fee", "different_day", "legacy"])
def test_unexecutable_or_unrecorded_terms_have_no_retrospective_value(setup, condition):
    root, packet, cli, _, _, terms, *_ = setup
    entry = terms["valuation_rules"]["entries"][CODE]
    if condition == "capacity":
        terms["channels"][CODE]["available_cny"] = 10
    elif condition == "fee":
        entry["fees_by_gross_cny"] = {}
    elif condition == "different_day":
        entry.update(apply_at="2025-05-06T10:00:00+08:00", nav_date="2025-05-06")
    else:
        terms.pop("valuation_rules")
    revision = cli("--record-advice", write(root / "revised.json", terms))
    outcome, config, path = prepare_outcome(setup)
    outcome["version"] = revision["version"]
    config["advice_outcomes"] = {revision["version"]: path.name}
    write(path, outcome)
    row = next(
        r
        for r in reviews(packet, config, {}, date(2025, 5, 12))
        if r["version"] == revision["version"]
    )
    assert row["candidates"]["buy"]["value_cny"] is None and row["candidates"]["buy"]["gaps"]
    assert row["preferred_minus_alternative_cny"]["hold"] is None


def test_refund_requires_separate_cash_evidence(setup):
    root, packet, *_ = setup
    outcome, config, path = prepare_outcome(setup)
    order_file = root / config["orders"]
    data = json.loads(order_file.read_text(encoding="utf8"))
    order = data["orders"][0]
    order.update(platform_status="已撤销")
    order.pop("confirmed_on")
    data["orders"] = [order]
    write(order_file, data)
    day = date(2025, 5, 12)
    (row,) = reviews(packet, config, {}, day)
    assert row["actual"]["value_cny"] is None
    outcome["actual"]["returned_orders"] = {
        REF: {"source": "refund receipt", "on": DAY, "net_spent_cny": 0}
    }
    write(path, outcome)
    (row,) = reviews(packet, config, {}, day)
    assert row["actual"]["value_cny"] == "100.05"
    assert row["actual"]["held_principal_cny"] == "100.00"
    assert row["actual"]["linked_confirmed_gross_cny"] == "0.00"


def test_replay_after_entry_preserves_original_and_rejects_backdating(setup):
    root, packet, cli, clock, original, terms, *_ = setup
    clock("2025-05-05T10:01:00")
    assert cli("--record-advice", root / "proposal.json") == original
    terms["reason"] = "new reason after the agreed entry time"
    with pytest.raises(ValueError, match="prospective"):
        personal_advice.record_advice(packet, write(root / "late.json", terms))


def test_later_user_statement_links_only_explicitly_to_an_existing_application(setup):
    root, packet, _, clock, original, _, link, order = setup
    stamp = clock("2025-05-05T10:00:00")
    order_file = write(
        root / "more.json",
        {"week": WEEK, "orders": [dict(order, external_order_number="isolated-order-2")]},
    )
    draft = {
        "kind": "decision",
        "version": original["version"],
        "source": "user after trading",
        "observed_at": stamp,
        "choice": "modified",
        "timing": "reported_after_order",
        "statement": "另有一笔申请",
    }
    event = root / "later.json"
    selected = track_advice(packet, write(event, draft))
    track_advice(
        packet,
        write(
            event,
            dict(
                link,
                order_ref="isolated-order-2",
                orders_file=order_file.name,
                decision=selected["id"],
                observed_at=stamp,
            ),
        ),
    )
    (row,) = reviews(packet, {}, {}, date.fromisoformat(WEEK[0]))
    assert len(row["actual"]["orders"]) == 2
    assert "事后说明" in personal_execution.review_text(row)


def screen_fixture(root, packet, cli, monkeypatch):
    from investor_core import personal_discovery

    monkeypatch.setattr(personal_discovery, "datetime", personal_advice.datetime)
    write(packet, {"snapshot": "holdings.json"})
    write(root / "holdings.json", {"asof": "2025-04-23", "holdings": [{"code": "999222"}]})
    days = ["2025-04-25", "2025-04-28", "2025-04-29", "2025-04-30"]
    quotes = {
        code: {
            "code": code,
            "source": {"url": "isolated/" + code},
            "observations": [
                {"date": day, "nav": price} for day, price in zip(days, prices, strict=True)
            ],
        }
        for code, prices in [(CODE, [10, 9, 11, 12]), ("999222", [10, 8, 10, 13])]
    }
    file = write(root / "screen.json", {"quotes": quotes})
    args = (
        "--question",
        "有什么值得关注",
        "--start",
        days[0],
        "--end",
        days[-1],
        "--fund",
        CODE,
        "--compare-to",
        "999222",
        "--quotes",
        file,
    )
    return args, quotes, file


@pytest.mark.parametrize("setup", ["discovery"], indirect=True)
def test_discovery_to_frozen_decision_to_due_and_next_week(setup):
    _, _, cli, _, original, *_ = setup
    outcome, _, evidence = prepare_outcome(setup)
    args = ("--question", "现在需要复盘什么", "--quotes", evidence)
    early = cli(*args, "--end", "2025-05-08")
    assert early["review_agenda"][0]["status"] == "未到期"
    assert early["review_agenda"][0]["outcome_check"]["met"] is None
    waiting = cli(*args, "--end", DAY)
    assert waiting["review_agenda"][0]["status"] == "待补证"
    assert waiting["review_agenda"][0]["outcome_check"]["met"] is None
    result = cli(*args, "--end", "2025-05-12")
    review = result["advice_execution"][0]
    assert review["version"] == original["version"]
    assert review["research"]["observation"]["reference"] == "999222"
    assert review["research"]["observation"]["window"] == ["2025-04-25", "2025-04-30"]
    item = result["review_agenda"][0]
    assert item["outcome_check"]["met"] is True
    assert item["days_past_due"] == 3 and item["status"] == "待补证"
    assert item["gaps"] == ["原判断缺复核证据: terms change"]
    assert review["actual_minus_preferred_cny"] == "-0.84"
    assert "回撤较浅" in result["display_text"]
    outcome["reassessment"] = {
        "finding": "isolated contrary evidence",
        "source": "new disclosure",
        "conclusion": "原论点被削弱",
    }
    write(evidence, outcome)
    next_week = cli("--question", "本周怎么投", "--end", "2025-05-12", "--quotes", evidence)
    assert next_week["review_agenda"][0]["status"] == "已复核"
    assert "原论点被削弱" in next_week["display_text"]
    assert "当周尚无正式建议版本" in next_week["display_text"]
    assert next_week["application_week"]["remaining"] is None


def test_discovery_dates_conflicts_and_repeat_without_orders(setup, monkeypatch):
    root, packet, cli, *_ = setup
    args, quotes, file = screen_fixture(root, packet, cli, monkeypatch)
    first = cli(*args)
    assert first["screen"][CODE]["recovered_on"] == "2025-04-29"
    assert first["discoveries"][0]["change_gap_pp"] == "-10.00"
    assert first["discoveries"][0]["drawdown_gap_pp"] == "10.00"
    previous = write(root / "scan.json", first)
    quotes[CODE]["observations"][0]["nav"] = "10.000"
    quotes[CODE]["source"]["retrieved_at"] = "2025-05-05"
    write(file, {"quotes": quotes})
    repeat = cli(*args, "--previous", previous)
    assert repeat["discoveries"][0]["state"] == "已见"
    quotes[CODE]["observations"].pop(1)
    write(file, {"quotes": quotes})
    broken = cli(*args)
    assert not broken["discoveries"] and CODE + "/999222" in broken["gaps"]
    quotes[CODE]["observations"].append({"date": "2025-04-25", "nav": "100"})
    write(file, {"quotes": quotes})
    broken = cli(*args)
    assert not broken["discoveries"] and CODE in broken["gaps"]
    assert "999222" in broken["screen"]


def test_revision_without_choice_never_assumes_cash(setup):
    root, _, cli, clock, original, terms, *_ = setup
    clock("2025-05-05T09:20:00")
    terms["outcome_test"] = {"alternative": "hold", "minimum_edge_cny": "6.00"}
    revised = cli("--record-advice", write(root / "revision.json", terms))
    _, _, file = prepare_outcome(setup)
    result = cli("--question", "哪些建议到期", "--quotes", file, "--end", "2025-05-12")
    old, new = result["review_agenda"]
    assert {old["version"], new["version"]} == {original["version"], revised["version"]}
    pending = next(a for a in (old, new) if a["version"] == revised["version"])
    assert pending["status"] == "待补证" and "未取得实际选择" in pending["gaps"][0]
    assert result["advice_execution"][-1]["actual_minus_preferred_cny"] is None
