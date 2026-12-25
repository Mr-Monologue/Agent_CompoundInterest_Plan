"""Single private GitHub journal. No checkout, merge, credential arguments or force."""

from __future__ import annotations

import base64
import gzip
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from investor_core.personal_brief import load
from investor_core.shadow_store import CONFLICT, LOST, index, pack, restore, validate

REPO = "Mr-Monologue/ValueDCA-Research-Archive"
LOCATION = f"github://{REPO}/main"
URL = f"https://github.com/{REPO}.git"
BASE = "2f7e5a33b99ccafa9c5cd172f11f0fe9e64121d2"
FILE = "journal.s04"
TEST = "s04-cas"
FAILED = "私有归档不可用, 请核对身份和远端版本"


def _run(folder: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            (
                "GIT_CONFIG",
                "GIT_AUTHOR_",
                "GIT_COMMITTER_",
                "GIT_TRACE",
                "GIT_DIR",
                "GIT_INDEX",
                "GIT_WORK_TREE",
                "GIT_OBJECT",
                "GH_DEBUG",
                "GIT_CURL_VERBOSE",
            )
        )
    }
    env.update(GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1")
    try:
        return subprocess.run(
            args,
            cwd=folder,
            input=data or b"",
            capture_output=True,
            check=True,
            timeout=90,
            env=env,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise ValueError(FAILED) from None


def _private(folder: Path) -> None:
    if os.getenv("CI") or os.getenv("GITHUB_ACTIONS"):
        raise ValueError(FAILED)
    raw = _run(
        folder,
        "gh",
        "api",
        "--hostname",
        "github.com",
        f"repos/{REPO}",
        "--jq",
        "[.id,.private,.full_name,.default_branch,.archived,.permissions.push]",
    )
    if (
        raw.strip().replace(b" ", b"")
        != json.dumps([1511189544, True, REPO, "main", False, True], separators=(",", ":")).encode()
    ):
        raise ValueError(FAILED)


def _git(folder: Path, *args: str, data: bytes | None = None) -> bytes:
    return _run(
        folder,
        "git",
        "-c",
        "http.followRedirects=false",
        "-c",
        "push.followTags=false",
        "-c",
        "core.hooksPath=disabled-hooks",
        *args,
        data=data,
    )


def _sha(raw: bytes) -> str:
    if not re.fullmatch(rb"[0-9a-f]{40}", raw.strip()):
        raise ValueError(LOST)
    return raw.strip().decode()


def _verify(body: bytes, root: Path, pin: str) -> None:
    restore(body, root, pin)
    if load(root / "initial.json")["mode"] != "PUBLIC" or gzip.decompress(
        pack(root, public_only=True)[32:]
    ) != gzip.decompress(body[32:]):
        raise ValueError(LOST)


def _commit(folder: Path, ref: str, head: str, data: bytes) -> str:
    # GitHub advances this existing ref only if its current OID equals expectedHeadOid.
    query = """mutation($input: CreateCommitOnBranchInput!) {
      createCommitOnBranch(input: $input) { commit { oid } }
    }"""
    variables = {
        "branch": {"repositoryNameWithOwner": REPO, "branchName": ref.removeprefix("refs/heads/")},
        "expectedHeadOid": head,
        "message": {"headline": "Archive public research journal"},
        "fileChanges": {
            "additions": [{"path": FILE, "contents": base64.b64encode(data).decode("ascii")}]
        },
    }
    request = json.dumps({"query": query, "variables": {"input": variables}}).encode()
    return _sha(
        _run(
            folder,
            "gh",
            "api",
            "--hostname",
            "github.com",
            "graphql",
            "--input",
            "-",
            "--jq",
            ".data.createCommitOnBranch.commit.oid",
            data=request,
        )
    )


class GitHubArchive:
    """Each new version has exactly one parent, the previously read branch tip."""

    def __init__(self, pin: str, branch: str = "main"):
        if not pin or branch not in ("main", TEST):
            raise ValueError(LOST)
        self.pin = pin
        self.ref = "refs/heads/" + branch

    @staticmethod
    def _fetch(folder: Path, ref: str) -> str:
        _private(folder)
        _git(folder, "init", "--bare", "--quiet")
        if _git(folder, "ls-remote", "--get-url", URL).strip() != URL.encode():
            raise ValueError(FAILED)
        _git(folder, "fetch", "--no-tags", URL, ref)
        head = _sha(_git(folder, "rev-parse", "FETCH_HEAD"))
        _git(folder, "merge-base", "--is-ancestor", BASE, head)
        if _git(folder, "rev-list", "--merges", BASE + ".." + head):
            raise ValueError(LOST)
        return head

    def read(self, revision: str | None = None) -> tuple[bytes, str] | None:
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            head = self._fetch(folder, self.ref)
            if revision is not None:
                if not re.fullmatch("[0-9a-f]{40}", revision) or revision == BASE:
                    raise ValueError(LOST)
                _git(folder, "merge-base", "--is-ancestor", revision, head)
                head = revision
            if head == BASE:
                return None
            body = _git(folder, "cat-file", "blob", head + ":" + FILE)
            _verify(body, folder / "check", self.pin)
            return body, head

    def put(self, data: bytes, expected: str | None) -> None:
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            new = folder / "new"
            _verify(data, new, self.pin)
            head = self._fetch(folder, self.ref)
            if head != (BASE if expected is None else expected):
                raise ValueError(CONFLICT)
            if head != BASE:
                old = folder / "old"
                body = _git(folder, "cat-file", "blob", head + ":" + FILE)
                _verify(body, old, self.pin)
                if body[:32] == data[:32]:
                    return
                for src, dst in [(old, new), (index(old), index(new))]:
                    for path in src.rglob("*.json"):
                        target = dst / path.relative_to(src)
                        if not target.is_file() or path.read_bytes() != target.read_bytes():
                            raise ValueError(LOST)
            _private(folder)
            try:
                commit = _commit(folder, self.ref, head, pack(new, public_only=True))
            except ValueError:
                latest = _git(folder, "ls-remote", URL, self.ref).split(b"\t")[0]
                if latest != head.encode():
                    raise ValueError(CONFLICT) from None
                raise
            if (
                _sha(_git(folder, "ls-remote", "--exit-code", URL, self.ref).split(b"\t")[0])
                != commit
            ):
                raise ValueError(CONFLICT)


def bound_account(anchor: str) -> str:
    """Recover the original binding from a trusted first archive commit, never from tip."""
    if not re.fullmatch("[0-9a-f]{40}", anchor):
        raise ValueError(LOST)
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        head = GitHubArchive._fetch(folder, "refs/heads/main")
        _git(folder, "merge-base", "--is-ancestor", anchor, head)
        if _sha(_git(folder, "rev-parse", anchor + "^")) != BASE:
            raise ValueError(LOST)
        body = _git(folder, "cat-file", "blob", anchor + ":" + FILE)
        root = folder / "binding"
        restore(body, root)
        pin = validate(root)
        _verify(body, folder / "verified", pin)
        return pin
