import copy
import os
from pathlib import Path

import pytest

from investor_core.research_state import compare_snapshots, make_snapshot, save_and_compare


def _snapshot():
    return make_snapshot("002340", [{"sha256": "a" * 64, "report_end": "2026-09-30",
                                    "url": "https://example.org/report.pdf", "value": "1"}],
                         "initial judgment", "verify data")


def test_separates_source_parser_and_method_changes():
    old = _snapshot()
    correction = copy.deepcopy(old)
    correction["parser_version"] = "p2"
    correction["facts"][0]["value"] = "2"
    assert compare_snapshots(old, correction)["changes"] == ["PARSER_RESULT_CHANGE_SAME_SOURCE"]
    new_report = copy.deepcopy(old)
    new_report["sources"][0]["sha256"] = "b" * 64
    same_facts = compare_snapshots(old, new_report)
    assert same_facts["source_changed"]
    assert not same_facts["changes"]
    new_report["facts"][0]["value"] = "2"
    assert compare_snapshots(old, new_report)["changes"] == ["NEW_SOURCE_FACT_CHANGE"]
    both = copy.deepcopy(new_report)
    both["parser_version"] = "p2"
    assert compare_snapshots(old, both)["changes"] == [
        "SOURCE_AND_PARSER_CHANGED_ATTRIBUTION_UNCERTAIN"]
    new_method = copy.deepcopy(old)
    new_method["method_version"] = "m2"
    new_method["judgment"] = "changed judgment"
    assert compare_snapshots(old, new_method)["changes"] == ["METHOD_JUDGMENT_CHANGE"]


def test_baseline_is_immutable_and_events_are_idempotent(request):
    supplied = os.environ.get("RESEARCH_STATE_TEST_DIR")
    directory = Path(supplied) if supplied else request.getfixturevalue("tmp_path")
    assert not any(directory.iterdir())
    old = _snapshot()
    assert save_and_compare(directory, old)["status"] == "BASELINE_CREATED"
    assert save_and_compare(directory, old)["status"] == "UNCHANGED"
    correction = copy.deepcopy(old)
    correction["facts"][0]["value"] = "2"
    assert save_and_compare(directory, correction)["event_created"]
    assert save_and_compare(directory, correction)["status"] == "UNCHANGED"
    assert len(list((directory / "events").iterdir())) == 1
    assert '"value": "1"' in (directory / "002340.baseline.json").read_text(encoding="utf-8")


def test_rejects_missing_source_hash():
    with pytest.raises(ValueError, match="SOURCE_HASH_REQUIRED"):
        make_snapshot("002340", [{"value": "1"}], "x", "y")
