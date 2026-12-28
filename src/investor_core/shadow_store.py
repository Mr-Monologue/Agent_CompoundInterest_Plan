"""Private, conditional object writes for complete S03 journals."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from investor_core.personal_advice import version_key
from investor_core.personal_brief import load
from investor_core.satellite_journal import open_book
from investor_core.shadow_archive import public_archive

LOST = "研究断档或版本校验失败, 禁止重开账户"
CONFLICT = "研究版本冲突, 请重新读取"
FILE = re.compile(
    r"(?:index/(?:pending|[0-9]{8}\.json)|book/(?:initial\.json|(?:snapshots|records|reports|cache|series|continuity)/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.json))"
)


class Objects(Protocol):
    def read(self) -> tuple[bytes, str] | None: ...
    def put(self, data: bytes, expected: str | None) -> None: ...


class Local:
    """Isolated versioned backend. A missing file never provisions a journal."""

    def __init__(self, path: Path) -> None:
        if not path.is_absolute():
            raise ValueError("隔离存储需要绝对路径")
        self.path = path

    def read(self) -> tuple[bytes, str] | None:
        if not self.path.exists():
            return None
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute(
                "SELECT body,version FROM objects ORDER BY version DESC LIMIT 1"
            ).fetchone()
            return (row[0], str(row[1])) if row else None

    def put(self, data: bytes, expected: str | None) -> None:
        if expected is None and not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.path.touch(mode=0o600)
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS objects(version INTEGER PRIMARY KEY, body BLOB)")
            last = db.execute("SELECT MAX(version) FROM objects").fetchone()[0]
            if (str(last) if last else None) != expected:
                raise ValueError(CONFLICT)
            db.execute("INSERT INTO objects(body) VALUES (?)", (data,))


class PrivateObject:
    """One pre-authorized versioned HTTPS object with strong ETag and conditional PUT."""

    def __init__(self, url: str, transport: httpx.BaseTransport | None = None):
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username
            or parts.query
            or parts.fragment
        ):
            raise ValueError("需要无凭据的私有 HTTPS 对象地址")
        self.url = url
        self.transport = transport

    def request(
        self, method: str, data: bytes | None = None, expected: str | None = None
    ) -> httpx.Response:
        token = os.getenv("INVESTOR_SHADOW_TOKEN")
        if not token:
            raise ValueError("未配置私有对象运行身份")
        headers = {"Authorization": "Bearer " + token}
        if method == "PUT":
            headers.update({"If-Match": expected} if expected else {"If-None-Match": "*"})
        try:
            with httpx.Client(transport=self.transport, trust_env=False, timeout=30) as client:
                response = client.request(method, self.url, content=data, headers=headers)
        except Exception:
            raise ValueError("私有存储请求中断, 重试前须重新读取") from None
        if response.status_code in (409, 412):
            raise ValueError(CONFLICT)
        if response.status_code not in (200, 201, 204) and not (
            method == "GET" and response.status_code == 404
        ):
            raise ValueError("私有存储不可用")
        return response

    def read(self) -> tuple[bytes, str] | None:
        response = self.request("GET")
        if response.status_code == 404:
            return None
        tag = response.headers.get("etag", "")
        if not re.fullmatch(r'"[^"]+"', tag):
            raise ValueError("缺少强版本标识")
        return response.content, tag

    def put(self, data: bytes, expected: str | None) -> None:
        self.request("PUT", data, expected)


def index(root: Path) -> Path:
    return root.parent / ("." + root.name + "-s03-index")


def validate(root: Path) -> str:
    """Check every committed version and link, not only the last report."""
    initial = load(root / "initial.json")
    idx = index(root)
    commits = sorted(idx.glob("*.json"))
    if not commits and not (idx / "pending").is_file():
        raise ValueError(LOST)
    if (idx / "pending").is_file() and load(idx / "pending") != {"initial": version_key(initial)}:
        raise ValueError(LOST)
    previous = None
    reports = set()
    for number, file in enumerate(commits, 1):
        key = load(file)["id"]
        if file.name != f"{number:08}.json" or not re.fullmatch("[0-9a-f]{24}", key):
            raise ValueError(LOST)
        item = load(root / "records" / (key + ".json"))
        r = item["result"]
        state = item["state"]
        name = r["record"].replace(chr(92), "/").split("/")[-1]
        reports.add(name)
        if (
            version_key(item) != key
            or state["initial"] != version_key(initial)
            or state["account"] != initial["account"]
            or r["account_id"] != initial["account"]
            or r["previous"] != previous
            or r["sequence"] != number
            or load(root / "reports" / name) != r
            or version_key(load(root / "snapshots" / (r["evidence_id"] + ".json")))
            != r["evidence_id"]
        ):
            raise ValueError(LOST)
        previous = r["record"]
    actual = {
        p.relative_to(root / "reports").as_posix() for p in (root / "reports").rglob("*.json")
    }
    if (commits and (actual != reports or len(reports) != len(commits))) or (
        not commits and len(actual) > 1
    ):
        raise ValueError(LOST)
    open_book(root)
    return str(initial["account"])


def pack(
    root: Path, *, public_only: bool = False, allow_fixture: bool = False, migrating: bool = False
) -> bytes:
    account = validate(root)
    files = {}
    for prefix, folder in (("book", root), ("index", index(root))):
        if folder.is_symlink():
            raise ValueError(LOST)
        for path in sorted(folder.rglob("*")):
            if path.is_symlink():
                raise ValueError(LOST)
            if not path.is_file():
                continue
            name = prefix + "/" + path.relative_to(folder).as_posix()
            if not FILE.fullmatch(name):
                raise ValueError("研究目录包含未批准文件")
            files[name] = path.read_text(encoding="utf-8")
    if public_only:
        files = public_archive(files, allow_fixture=allow_fixture)
        if migrating:
            from investor_core.satellite_radar import clock
            from investor_core.shadow_forward import check_mandate, validate_weekly

            for name, content in files.items():
                if name.startswith("book/snapshots/"):
                    raw = json.loads(content)["raw"]
                    plan = raw.get("shadow_plan") or {}
                    if "weekly" in plan:
                        check_mandate(raw, None)
                        validate_weekly(plan, clock(raw["captured_at"]))
    payload = json.dumps(
        {"schema": 1, "account": account, "files": files}, sort_keys=True, ensure_ascii=False
    ).encode()
    return hashlib.sha256(payload).digest() + gzip.compress(payload, mtime=0)


def restore(body: bytes, root: Path, pin: str | None = None) -> None:
    if root.exists() or index(root).exists():
        raise ValueError(CONFLICT)
    try:
        payload = gzip.decompress(body[32:])
        if hashlib.sha256(payload).digest() != body[:32]:
            raise ValueError(LOST)
        obj = json.loads(payload)
        if obj["schema"] != 1 or (pin and obj["account"] != pin):
            raise ValueError(LOST)
        for name, value in obj["files"].items():
            if not FILE.fullmatch(name) or {"..", "."}.intersection(name.split("/")):
                raise ValueError(LOST)
            prefix, tail = name.split("/", 1)
            path = (root if prefix == "book" else index(root)) / tail
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8", newline="") as stream:
                stream.write(value)
        if validate(root) != obj["account"]:
            raise ValueError(LOST)
    except Exception:
        raise ValueError(LOST) from None


def external(store: Objects, root: Path) -> bool:
    if isinstance(store, Local):
        return False
    # Synthetic transport exercises are local only. No live endpoint accepts samples.
    isolated = isinstance(getattr(store, "transport", None), httpx.MockTransport)
    return not isolated or load(root / "initial.json")["mode"] != "SYNTHETIC"


def isolated_fixture(store: Objects) -> bool:
    """Only the in-process test adapters may archive the reserved fixture feed."""
    from investor_core.shadow_github import GitHubArchive

    if isinstance(store, GitHubArchive):
        return False
    return not isinstance(store, PrivateObject) or isinstance(store.transport, httpx.MockTransport)


def seed(store: Objects, source: Path, pin: str | None = None) -> None:
    if pin and validate(source) != pin:
        raise ValueError(LOST)
    body = pack(
        source,
        public_only=external(store, source),
        allow_fixture=isolated_fixture(store),
        migrating=True,
    )
    if store.read() is not None:
        raise ValueError(CONFLICT)
    store.put(body, None)
    saved = store.read()
    if not saved or saved[0] != body:
        raise ValueError(LOST)


@contextmanager
def checkout(store: Objects, pin: str | None = None) -> Iterator[Path]:
    """Discard partial working copies. A lost PUT reply is resolved by the next GET."""
    saved = store.read()
    if saved is None:
        raise ValueError(LOST)
    body, tag = saved
    with TemporaryDirectory() as folder:
        root = Path(folder) / "s03"
        restore(body, root, pin)
        public_only = external(store, root)
        allow_fixture = isolated_fixture(store)
        updated_before = pack(root, public_only=public_only, allow_fixture=allow_fixture)
        yield root
        updated = pack(root, public_only=public_only, allow_fixture=allow_fixture)
        if updated != updated_before:
            store.put(updated, tag)
            verified = store.read()
            if not verified or verified[0] != updated:
                raise ValueError(CONFLICT)
