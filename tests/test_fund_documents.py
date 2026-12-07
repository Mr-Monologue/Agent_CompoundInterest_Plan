import os
from pathlib import Path

import httpx
import pytest

from investor_core.fund_documents import collect_product


def response(content: bytes, status: int = 200) -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(status, content=content))


def test_cache_reuse_change_and_failed_refresh(request: pytest.FixtureRequest) -> None:
    # Windows sandbox may deny Python-created 0700 temporary directories.
    # An externally pre-created empty directory can be supplied for this test.
    supplied = os.environ.get("FUND_DOCUMENT_TEST_DIR")
    tmp_path = Path(supplied) if supplied else request.getfixturevalue("tmp_path")
    assert not any(tmp_path.iterdir())
    first = collect_product("022463", tmp_path, response(b"022463 original"))
    repeated = collect_product("022463", tmp_path, response(b"022463 original"))
    failure = collect_product("022463", tmp_path, response(b"failure", 503))
    wrong_identity = collect_product("022463", tmp_path, response(b"other fund"))
    changed = collect_product("022463", tmp_path, response(b"022463 changed"))
    assert first["changed"] is None and repeated["changed"] is False
    assert failure["status"] == wrong_identity["status"] == "REFRESH_FAILED"
    assert failure["changed"] is None and wrong_identity["changed"] is None
    assert failure["last_successful_check_at"] == repeated["source"]["retrieved_at"]
    assert failure["report_period"] is None
    assert changed["previous"]["sha256"] == first["source"]["sha256"]
    assert changed["changed"] is True
    (tmp_path / "022463" / changed["source"]["file"]).write_text("corrupt", encoding="utf-8")
    corrupt = collect_product("022463", tmp_path, response(b"failed", 503))
    assert corrupt["cache_error"] == "CACHE_INTEGRITY_FAILED"
    assert corrupt["previous"] is None and corrupt["last_successful_check_at"] is None
