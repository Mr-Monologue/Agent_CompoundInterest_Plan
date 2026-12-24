"""Public export contracts: schema, primitives, provider protocols and transport gate.

All invalid values are invented; no personal materials, network or credentials.
"""

import copy
import json
from pathlib import Path

import pytest
from test_satellite_s04_r1 import advance as advance
from test_satellite_s04_r2 import Memory
from test_satellite_s04_r3 import packet

from investor_core.personal_advice import save_once, version_key
from investor_core.shadow_archive import inspect, validate_file
from investor_core.shadow_contract import (
    CATALOG,
    EAST,
    SINA,
    SOHU,
    TENCENT,
    TOP,
    registered_source,
)
from investor_core.shadow_store import PrivateObject, checkout, index, pack, seed

STAMP = "2026-12-22T18:00:00+08:00"
MARKER = "FICTIONAL-PRIVATE-MARKER"
DIGEST = "a" * 64


def excerpt():
    p = Path(__file__).parent / "fixtures" / "s02_public_20261222.json"
    raw = json.loads(p.read_text(encoding="utf-8"))
    raw.pop("excerpt_of")
    return raw


def snapshot(root, raw):
    snap = {"raw": raw}
    save_once(root / "snapshots" / (version_key(snap) + ".json"), snap)


def setup(root, account="fixture"):
    initial = save_once(root / "initial.json", {"account": account, "mode": "PUBLIC"})
    save_once(index(root) / "pending", {"initial": version_key(initial)})


def mutate(raw, kind):
    data = copy.deepcopy(raw)
    code = "510300"
    row = data["paths"][code]["rows"][-1]
    provider = data["sources"]["sina-" + code]
    if kind == "digest":
        provider["sha256"] = MARKER
    elif kind == "digest_type":
        provider["sha256"] = [DIGEST]
    elif kind == "digest_missing":
        del provider["sha256"]
    elif kind == "time":
        provider["retrieved_at"] = MARKER
    elif kind == "date_impossible":
        provider["retrieved_at"] = "2026-02-30T18:00:00+08:00"
    elif kind == "time_missing":
        del provider["retrieved_at"]
    elif kind == "time_no_zone":
        provider["retrieved_at"] = "2026-12-22T18:00:00"
    elif kind == "query":
        provider["url"] = provider["url"].replace("datalen=120", "datalen=" + MARKER)
    elif kind == "query_encoded":
        provider["url"] = provider["url"].replace("datalen=120", "datalen=%46%41%4b%45")
    elif kind == "query_duplicate":
        provider["url"] += "&datalen=10"
    elif kind == "query_range":
        provider["url"] = provider["url"].replace("datalen=120", "datalen=9999")
    elif kind == "query_extra":
        provider["url"] += "&unknown=123"
    elif kind == "query_missing":
        provider["url"] = provider["url"].replace("&ma=no", "")
    elif kind == "catalog_role":
        data["sources"]["catalog"] = copy.deepcopy(provider)
    elif kind == "profile_identity":
        data["sources"]["profile-159253"]["url"] = (
            "https://fundf10.eastmoney.com/jbgk_159254.html"
        )
    elif kind == "holdings_identity":
        data["sources"]["top-159253-2026-09-30"]["url"] = (
            data["sources"]["top-159253-2026-09-30"]["url"].replace("month=9", "month=6")
        )
    elif kind == "source_role":
        data["funds"][0]["source"] = "profile-512800"
    elif kind == "point_amount":
        row["amount"] = MARKER
    elif kind == "point_price_type":
        row["price"] = True
    elif kind == "point_price_value":
        row["price"] = "-1"
    elif kind == "point_stamp_array":
        row["known_at"] = [row["known_at"]]
    elif kind == "point_missing_day":
        del row["day"]
    elif kind == "raw_time_type":
        data["captured_at"] = ["2026-12-22T18:00:00+08:00"]
    elif kind == "raw_number":
        data["usage"]["requests"] = MARKER
    elif kind == "map_value":
        data["directions"]["512800"]["basket"]["600036"] = MARKER
    else:
        raise AssertionError(kind)
    return data


KINDS = [
    "digest",
    "digest_type",
    "digest_missing",
    "time",
    "date_impossible",
    "time_missing",
    "time_no_zone",
    "query",
    "query_encoded",
    "query_duplicate",
    "query_range",
    "query_extra",
    "query_missing",
    "catalog_role",
    "profile_identity",
    "holdings_identity",
    "source_role",
    "point_amount",
    "point_price_type",
    "point_price_value",
    "point_stamp_array",
    "point_missing_day",
    "raw_time_type",
    "raw_number",
    "map_value",
]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("increment", [False, True])
def test_egress_contract_before_put(tmp_path, kind, increment):
    root = tmp_path / "book"
    store = Memory()
    setup(root)
    good = excerpt()
    if increment:
        snapshot(root, good)
        seed(store, root)
    before = store.writes.copy()
    bad = mutate(good, kind)
    if increment:
        with pytest.raises(ValueError, match="阻止外传"), checkout(store) as restored:
            snapshot(restored, bad)
    else:
        snapshot(root, bad)
        assert pack(root)  # isolated local operations remain unrestricted
        with pytest.raises(ValueError, match="阻止外传"):
            seed(store, root)
    assert store.writes == before


def test_valid_egress_can_continue(tmp_path):
    root = tmp_path / "book"
    setup(root)
    store = Memory()
    raw = excerpt()
    snapshot(root, raw)
    seed(store, root)
    assert len(store.writes) == 1
    with checkout(store) as restored:
        raw["captured_at"] = STAMP
        snapshot(restored, raw)
    assert len(store.writes) == 2
    with checkout(store):
        pass
    assert len(store.writes) == 2


@pytest.mark.parametrize(
    "key,route,query,quote",
    [
        ("catalog", CATALOG, "", False),
        ("profile-512800", "fundf10.eastmoney.com/jbgk_512800.html", "", False),
        (
            "top-512800-2026-09-30", TOP,
            "?type=jjcc&code=512800&topline=10&year=2026&month=9", False,
        ),
        ("sina-512800", SINA, "?symbol=sh512800&scale=240&ma=no&datalen=120", True),
        (
            "sohu-512800", SOHU,
            "?code=cn_512800&start=20261201&end=20261222&stat=0&order=D&period=d&rt=json",
            True,
        ),
        (
            "eastmoney-512800", EAST,
            "?secid=1.512800&klt=101&fqt=0&beg=20261201&end=20261222&lmt=10"
            "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57",
            True,
        ),
        ("tencent-512800", TENCENT, "?param=sh512800,day,,,20,", True),
    ],
)
def test_provider_protocol_registry(key, route, query, quote):
    spec = {"url": "https://" + route + query, "retrieved_at": STAMP, "sha256": DIGEST}
    assert registered_source(key, spec) is quote


@pytest.mark.parametrize(
    "role,value",
    [
        ("price", MARKER),
        ("price", {"private": MARKER}),
        ("price", [1, 2]),
        ("known_at", [STAMP]),
        ("account", MARKER),
        ("source", MARKER),
        ("sequence", {"private": MARKER}),
        ("verified_days", True),
        ("code", "123456abc"),
        ("opened_at", "2026-13-22T18:00:00+08:00"),
        ("rows", MARKER),
        ("session", "short"),
    ],
)
def test_scalar_contract_is_closed(role, value):
    with pytest.raises(ValueError, match="阻止外传"):
        inspect(role, value)


def test_duplicate_json_fields_rejected():
    with pytest.raises(ValueError, match="阻止外传"):
        validate_file("book/initial.json", '{"mode":"PUBLIC","mode":"PUBLIC"}')


def test_unbound_pending_report_cannot_escape(tmp_path):
    root = tmp_path / "book"
    setup(root)
    report = root / "reports" / ("a" * 24 + ".json")
    save_once(report, {"display_text": MARKER})
    assert pack(root)
    store = Memory()
    with pytest.raises(ValueError, match="阻止外传"):
        seed(store, root)
    assert store.writes == []


@pytest.mark.parametrize("field", ["display_text", "weekly_text"])
def test_record_presentation_must_be_derived(tmp_path, advance, field):
    root = tmp_path / "book"
    advance(root, packet(0))
    record = next((root / "records").glob("*.json"))
    content = json.loads(record.read_text(encoding="utf-8"))
    content["result"][field] = MARKER
    with pytest.raises(ValueError, match="阻止外传"):
        validate_file("book/records/" + record.name, json.dumps(content), {"fixture"})


def test_reserved_fixture_cannot_enter_real_object_protocol(tmp_path, monkeypatch):
    root = tmp_path / "book"
    setup(root, account="a" * 32)
    snapshot(root, packet(0))
    # No transport is contacted: source admission must happen before the first GET.
    store = PrivateObject("https://isolated.invalid/object")

    def unexpected():
        raise AssertionError("real transport must not be touched")

    monkeypatch.setattr(store, "read", unexpected)
    with pytest.raises(ValueError, match="阻止外传"):
        seed(store, root)


def test_real_protocol_accepts_public_excerpt_without_fixture(tmp_path):
    root = tmp_path / "book"
    setup(root, account="a" * 32)
    snapshot(root, excerpt())
    assert pack(root, public_only=True)
