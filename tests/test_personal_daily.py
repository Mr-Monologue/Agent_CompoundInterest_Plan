import json
from datetime import date

from investor_core.personal_daily import account_week, application_snapshot, remaining


def test_new_week_needs_its_own_coverage_and_reconciles_same_order(tmp_path):
    end = date(2025, 5, 5)
    packet = {"regular_weekly_budget_cny": 120, "application_weeks": {}}
    old = {"budget_cny": 120, "additional_planned_cny": 0}
    week = application_snapshot(tmp_path, packet, end, old)
    remaining(week, {}, [])
    assert week["week"] == ["2025-05-05", "2025-05-11"]
    assert week["carry"] == "0.00" and week["remaining"] is None
    packet["application_weeks"][week["week"][0]] = "orders.json"
    order = {
        "external_order_number": "sample",
        "code": "999111",
        "requested_cny": "60",
        "platform_status": "部分确认",
        "submitted_at": "2025-05-05T08:01:00+08:00",
        "released_cny": 5,
        "settlement_source": "separate refund receipt",
    }
    prior = dict(order, external_order_number="previous", submitted_at="2025-05-04T08:00:00+08:00")
    facts = {
        "week": week["week"],
        "checked_at": "2025-05-05T09:00:00+08:00",
        "source": "fixture",
        "orders": [order, order, prior],
        "scheduled_cny": 10,
        "complete": True,
    }
    (tmp_path / "orders.json").write_text(json.dumps(facts))
    current = application_snapshot(tmp_path, packet, end, old)
    core_order = {
        "external_reference": "sample",
        "instrument_code": "999111",
        "requested_amount": "60",
        "budget_occupied": "55",
    }
    remaining(current, {"week": {"items": [core_order]}}, [])
    assert current["occupied"] == "55.00" and current["remaining"] == "55.00"
    remaining(current, {"week": {"items": [dict(core_order, budget_occupied="60")]}}, [])
    assert current["conflict"] and current["remaining"] is None


def test_core_requires_matched_identity_and_readback():
    class Client:
        def scope(self):
            return {"portfolio_id": "test", "account_id": "fixture"}

        def get(self, path, **params):
            if path == "/ready":
                return {"ready": True}
            assert params == {**self.scope(), "application_week": "2025-05-05"}
            return {"week_start": "2025-05-05", "items": [], "totals": {}}

    client = Client()
    assert not account_week(client, {}, "2025-05-05")["connected"]
    assert account_week(client, {"core_identity": client.scope()}, "2025-05-05")["connected"]
