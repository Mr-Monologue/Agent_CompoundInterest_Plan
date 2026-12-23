"""All remote requests are intercepted. Processes are not independent cloud sessions."""

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import httpx
import pytest
from s03_sample import packet
from test_satellite_continuous import submit

from investor_core.satellite_journal import open_book, run
from investor_core.shadow_daily import QUESTIONS, session_check
from investor_core.shadow_store import Local, PrivateObject, checkout, index, pack, restore, seed


def repeat(book, i):
    raw = packet(i)
    src = book.parent / "quotes.json"
    src.write_text(json.dumps(raw), encoding="utf-8")
    result = run(book, date.fromisoformat(raw["captured_at"][:10]), src, portable=True)
    file = book / "reports" / Path(result["record"]).name
    assert json.loads(file.read_text(encoding="utf-8")) == result
    return result


def journal(tmp_path):
    root = tmp_path / "original"
    submit(root, packet(0))
    submit(root, packet(1))
    return root


def test_relocate_history_and_hidden_index(tmp_path):
    root = journal(tmp_path)
    body = pack(root)
    other = tmp_path / "new" / "account"
    restore(body, other)
    assert pack(other) == body and open_book(root) == open_book(other)
    assert len(list(index(other).glob("*.json"))) == 2
    initial = open_book(root)[1]
    assert submit(other, packet(1)) == initial
    next_day = submit(other, packet(2))
    assert next_day["previous"] == initial["record"]
    assert next_day["account_id"] == initial["account_id"]
    assert pack(other) != body
    with pytest.raises(ValueError):
        restore(body, tmp_path / "unbound", "other")


def test_integrity_loss(tmp_path):
    root = journal(tmp_path)
    body = pack(root)
    with pytest.raises(ValueError):
        restore(body[:-1], tmp_path / "lost")
    first = sorted(index(root).glob("*.json"))[0]
    first.write_text('{"id":"000"}')
    with pytest.raises(ValueError):
        pack(root)
    with pytest.raises(ValueError), checkout(Local(tmp_path / "absent.sqlite")):
        pytest.fail()
    assert not (tmp_path / "absent.sqlite").exists()


def test_interrupted_first_commit(tmp_path, monkeypatch):
    from investor_core import satellite_journal as journal_module

    root = tmp_path / "pending"
    with monkeypatch.context() as m:

        def interrupt(*args):
            raise OSError

        m.setattr(journal_module, "publish", interrupt)
        with pytest.raises(OSError):
            submit(root, packet(0))
    assert (index(root) / "pending").exists()
    store = Local(tmp_path / "private.sqlite")
    seed(store, root)
    with checkout(store) as book:
        assert (index(book) / "pending").exists()
        result = repeat(book, 0)
    with checkout(store) as book:
        assert not (index(book) / "pending").exists()
        assert repeat(book, 0) == result
        assert result["sequence"] == 1


def test_cas_and_rollback(tmp_path):
    store = Local(tmp_path / "private.sqlite")
    root = journal(tmp_path)
    seed(store, root)
    initial = store.read()
    with pytest.raises(ValueError, match="冲突"):
        seed(store, root)
    with pytest.raises(InterruptedError), checkout(store) as book:
        repeat(book, 2)
        raise InterruptedError
    assert store.read() == initial
    with pytest.raises(ValueError, match="冲突"), checkout(store) as loser:
        submit(loser, packet(3))
        with checkout(store) as winner:
            saved = submit(winner, packet(2))
    with checkout(store) as book:
        assert open_book(book)[1] == saved
    assert store.read()[1] == "2"


def test_private_object_transport(tmp_path, monkeypatch, caplog):
    import secrets

    key = secrets.token_hex()
    monkeypatch.setenv("INVESTOR_SHADOW_TOKEN", key)
    memory = []

    def serve(req):
        assert req.headers["Authorization"].split()[1] == key
        if req.method == "GET":
            if not memory:
                return httpx.Response(404)
            return httpx.Response(200, headers={"ETag": f'"{len(memory)}"'}, content=memory[-1])
        if not memory:
            assert req.headers["If-None-Match"] == "*"
        elif req.headers.get("If-Match") != f'"{len(memory)}"':
            return httpx.Response(412)
        memory.append(req.content)
        if len(memory) == 2:
            raise TimeoutError(key)
        return httpx.Response(201)

    store = PrivateObject("https://private.invalid/object", httpx.MockTransport(serve))
    seed(store, journal(tmp_path))
    with pytest.raises(ValueError, match="中断") as exc, checkout(store) as book:
        repeat(book, 2)
    assert key not in str(exc.value) + caplog.text
    with checkout(store) as book:
        assert repeat(book, 2)["sequence"] == 3
        assert all(key.encode() not in f.read_bytes() for f in book.rglob("*") if f.is_file())
    assert len(memory) == 2
    with pytest.raises(ValueError, match="冲突"):
        store.put(b"ignored", '"1"')
    for url in ("http://private.invalid", "https://private.invalid/path?key=x"):
        with pytest.raises(ValueError):
            PrivateObject(url)


def test_runtime_identity_alone_is_insufficient(tmp_path, monkeypatch):
    root = journal(tmp_path)
    pin = open_book(root)[0]["account"]
    monkeypatch.setenv("INVESTOR_SHADOW_SESSION", "one")
    monkeypatch.setenv("INVESTOR_SHADOW_ACCEPTED", pin)
    assert not session_check(root, pin) and not session_check(root, pin)
    monkeypatch.setenv("INVESTOR_SHADOW_SESSION", "two")
    monkeypatch.delenv("INVESTOR_SHADOW_ACCEPTED")
    assert not session_check(root, pin)
    monkeypatch.setenv("INVESTOR_SHADOW_ACCEPTED", pin)
    assert session_check(root, pin)


def test_seven_questions_separate_processes(tmp_path):
    source = journal(tmp_path)
    db = tmp_path / "account.sqlite"
    env = {**os.environ, "INVESTOR_SHADOW_STORE": str(db), "PYTHONUTF8": "1"}
    data = tmp_path / "sample.json"
    data.write_text(json.dumps(packet(2)), encoding="utf-8")

    def ask(n, question, *args):
        cwd = tmp_path / str(n)
        cwd.mkdir()
        cmd = [
            sys.executable,
            "-m",
            "investor_core.daily_client",
            "--json",
            "research-brief",
            "--question",
            question + "?",
            *map(str, args),
        ]
        return json.loads(subprocess.check_output(cmd, env=env, cwd=cwd, encoding="utf-8"))

    old = ask("seed", QUESTIONS[4], "--seed-shadow-store", "--research-state-dir", source)
    for n, question in enumerate(QUESTIONS):
        row = ask(n, question, *(["--quotes", data] if n < 4 else []))
        assert row["account_id"] == old["account_id"] and row["sequence"] == 3
        assert row["record"].startswith("shadow://")
        assert all(
            k in row["display_text"]
            for k in ("数据日", "报价", "隔离存储", "有效前瞻 0 日", "证据限制")
        )
    assert Local(db).read()[1] == "2"
