"""Local bare Git only. Never call a real repository in CI."""

import json
import subprocess

import pytest
from test_satellite_s04_r4 import setup as make_root

from investor_core import shadow_github as gh
from investor_core.personal_advice import save_once
from investor_core.shadow_store import checkout, pack, seed

PIN = "a" * 32


@pytest.fixture
def local(tmp_path, monkeypatch):
    repo = tmp_path / "remote.git"
    repo.mkdir()
    monkeypatch.setattr(gh, "URL", str(repo))
    monkeypatch.setattr(gh, "_private", lambda folder: None)
    gh._git(repo, "init", "--bare", "-q")
    tree = gh._git(repo, "mktree").strip().decode()
    base = (
        gh._git(
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.org",
            "commit-tree",
            tree,
            "-m",
            "initial",
        )
        .strip()
        .decode()
    )
    gh._git(repo, "update-ref", "refs/heads/main", base)
    monkeypatch.setattr(gh, "BASE", base)

    def commit(folder, ref, head, data):
        blob = gh._git(repo, "hash-object", "-w", "--stdin", data=data).strip().decode()
        tree = (
            gh._git(repo, "mktree", data=f"100644 blob {blob}\t{gh.FILE}\n".encode())
            .strip()
            .decode()
        )
        oid = (
            gh._git(
                repo,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=t@example.org",
                "commit-tree",
                tree,
                "-p",
                head,
                "-m",
                "append",
            )
            .strip()
            .decode()
        )
        gh._git(repo, "update-ref", ref, oid, head)
        return oid

    monkeypatch.setattr(gh, "_commit", commit)
    root = tmp_path / "source"
    make_root(root, PIN)
    return gh.GitHubArchive(PIN), root


def test_history(local):
    store, root = local
    assert store.read() is None
    seed(store, root, PIN)
    body, sha = store.read()
    assert gh.bound_account(sha) == PIN
    store.put(body, sha)
    assert store.read() == (body, sha)
    with checkout(store, PIN) as work:
        save_once(work / "continuity/first.json", dict(account=PIN, session="b" * 64))
    new, latest = store.read()
    assert latest != sha and new != body
    with pytest.raises(ValueError):
        gh.bound_account(latest)
    assert store.read(sha) == (body, sha)
    with pytest.raises(ValueError, match=gh.CONFLICT):
        store.put(body, sha)
    with pytest.raises(ValueError, match=gh.LOST):
        store.put(body, latest)
    with pytest.raises(ValueError):
        store.read("HEAD")
    assert store.read() == (new, latest)


def test_race(local, monkeypatch):
    store, root = local
    real = gh._commit

    def race(folder, *args, **kwargs):
        if args[0] == store.ref:
            monkeypatch.setattr(gh, "_commit", real)
            save_once(root / "continuity/first.json", dict(account=PIN, session="c" * 64))
            store.put(pack(root), None)
        return real(folder, *args, **kwargs)

    monkeypatch.setattr(gh, "_commit", race)
    with pytest.raises(ValueError, match=gh.CONFLICT):
        store.put(pack(root), None)
    assert store.read()[0] == pack(root)


def test_denied(local, monkeypatch):
    store, root = local
    monkeypatch.setattr(gh, "_private", lambda f: pytest.fail("contacted remote"))
    body = pack(root)
    for bad in (body[:-1], b"bad"):
        with pytest.raises(ValueError):
            store.put(bad, None)
    with pytest.raises(ValueError):
        gh.GitHubArchive("other").put(body, None)
    save_once(root / "continuity/first.json", dict(account=PIN, session="b" * 64, order_id="fake"))
    with pytest.raises(ValueError):
        store.put(pack(root), None)


@pytest.mark.parametrize("branch", ["", "other", "main:other", "+main"])
def test_branch(branch):
    with pytest.raises(ValueError):
        gh.GitHubArchive(PIN, branch)


def test_private(tmp_path, monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(
        gh,
        "_run",
        lambda *a: json.dumps([1511189544, False, gh.REPO, "main", False, True]).encode(),
    )
    with pytest.raises(ValueError):
        gh._private(tmp_path)


def test_no_errors_exposed(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "fake-private-marker")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(ValueError, match=gh.FAILED) as result:
        gh._git(tmp_path, "fetch")
    assert "marker" not in str(result.value)


def test_canonical_header(local):
    store, root = local
    body = pack(root)
    modified = body[:35] + bytes([body[35] | 8]) + body[36:42] + b"unapproved\0" + body[42:]
    store.put(modified, None)
    assert store.read()[0] == body


def test_atomic_request(monkeypatch, tmp_path):
    def capture(folder, *args, data):
        assert "private-body" not in str(args)
        req = json.loads(data)
        assert req["variables"]["input"]["expectedHeadOid"] == gh.BASE
        assert "force" not in req["query"]
        assert req["variables"]["input"]["branch"]["branchName"] == "main"
        return b"a" * 40

    monkeypatch.setattr(gh, "_run", capture)
    assert gh._commit(tmp_path, "refs/heads/main", gh.BASE, b"private-body") == "a" * 40
