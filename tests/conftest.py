from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def migrate_database(database_path: Path) -> None:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite+pysqlite:///{database_path}")
    command.upgrade(config, "head")


def assert_optional_plan_dump(before: list[str], after: list[str]) -> None:
    """Compare complete dumps across 0047, allowing precisely its two nullable columns."""
    changes = {
        "external_subscriptions": "weekly_plan_id TEXT",
        "subscription_confirmation_transaction_links": "plan_linked_amount_minor INTEGER",
    }

    def canonical(lines: list[str], *, upgraded: bool) -> list[str]:
        result = []
        indexes = []
        seen = set()
        for sql in lines:
            if sql.startswith(("CREATE INDEX ", "CREATE UNIQUE INDEX ")):
                indexes.append(sql)
                continue
            header, *body = sql.splitlines()
            table = header.removeprefix("CREATE TABLE ").removesuffix(" (").strip('"')
            if not header.startswith("CREATE TABLE ") or table not in changes:
                result.append(sql)
                continue
            assert body[-1] == ");"
            column = changes[table]
            fields = [line.strip().removesuffix(",") for line in body[:-1]]
            expected = column if upgraded else column + " NOT NULL"
            assert fields.count(expected) == 1
            fields[fields.index(expected)] = column
            # SQLite recreation may reorder table constraints, but never the columns or rows.
            constraints = ("PRIMARY KEY", "FOREIGN KEY", "CONSTRAINT ", "UNIQUE ")
            columns = [f for f in fields if not f.startswith(constraints)]
            rules = sorted(f for f in fields if f.startswith(constraints))
            result.append("\n".join([table, *columns, *rules]))
            seen.add(table)
        assert seen == changes.keys()
        # A rebuilt table recreates its indexes later in sqlite_master.
        return [*result, *sorted(indexes)]

    assert canonical(before, upgraded=False) == canonical(after, upgraded=True)
