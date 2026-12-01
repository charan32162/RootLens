#!/usr/bin/env python3
"""Adopt an existing RootLens database and migrate it to the current schema.

A database created before Alembic was wired in (`ROOTLENS_CREATE_SCHEMA=1`, i.e.
`Base.metadata.create_all`) already has the pre-Stage-4 tables but no `alembic_version`.
Running `alembic upgrade head` on it would try to create tables that already exist, so this
script first stamps `0001_baseline` -- a stamp writes a single row into `alembic_version` and
never touches application data -- and then runs `upgrade head`, which applies only what is
genuinely missing (the `outbox_events` table).

    python scripts/migrate.py                 # adopt when needed, then upgrade to head
    python scripts/migrate.py --check         # show the plan; change nothing
    python scripts/migrate.py --stamp-only    # adopt only (no upgrade)

An empty database needs no adoption: `alembic upgrade head` creates everything from scratch.
The connection string comes from ROOTLENS_DATABASE_URL and is never printed (no password
leak into shell history, CI logs or this script's output).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parent.parent
BASELINE = "0001_baseline"
HEAD = "head"


def _config():
    from alembic.config import Config

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    return config


def _head_revision(config) -> str:
    from alembic.script import ScriptDirectory

    head = ScriptDirectory.from_config(config).get_current_head()
    if head is None:
        raise RuntimeError("no revisions found in alembic/versions")
    return head


def _baseline_tables() -> set[str]:
    from rootlens.integrations.sqlalchemy_models import Base

    return set(Base.metadata.tables) - {"outbox_events"}


def _head_tables() -> set[str]:
    from rootlens.integrations.sqlalchemy_models import Base

    return set(Base.metadata.tables)


def _safe_target(url: str) -> str:
    """driver://host/database -- never the credentials."""
    parsed = make_url(url)
    return f"{parsed.get_backend_name()}://{parsed.host or 'local'}/{parsed.database or ''}"


def _current_revision(engine) -> str | None:
    with engine.connect() as connection:
        return connection.execute(text("select version_num from alembic_version")).scalar()


def main(argv: list[str]) -> int:
    check = "--check" in argv
    stamp_only = "--stamp-only" in argv
    url = os.environ.get("ROOTLENS_DATABASE_URL", "").strip()
    if not url:
        print("ROOTLENS_DATABASE_URL is not set", file=sys.stderr)
        return 2

    config = _config()
    head = _head_revision(config)
    engine = create_engine(url)
    try:
        tables = set(inspect(engine).get_table_names())
        baseline = _baseline_tables()
        head_tables = _head_tables()
        managed = tables & baseline
        revision = _current_revision(engine) if "alembic_version" in tables else None

        print(f"database: {_safe_target(url)}")
        print(f"tables: {len(tables)}, alembic revision: {revision or 'none'}")

        adopt: str | None = None
        if revision is None and tables:
            if not managed:
                print(
                    "refusing to stamp: the database has tables but none of the RootLens "
                    f"schema ({', '.join(sorted(baseline))})",
                    file=sys.stderr,
                )
                return 1
            if managed != baseline:
                missing = sorted(baseline - managed)
                print(
                    f"refusing to stamp: schema is incomplete ({len(missing)} table(s) missing, "
                    f"e.g. {missing[0]}); restore it or migrate a fresh database instead",
                    file=sys.stderr,
                )
                return 1
            # A database created by the current models (`create_all`) already has every head table,
            # outbox included. Stamping the baseline would make the upgrade try to CREATE TABLE
            # outbox_events a second time, so adopt such a database at head directly.
            adopt = head if head_tables <= tables else BASELINE

        if adopt is not None:
            plan = f"stamp {adopt} (adopt existing schema)"
            if adopt != head:
                plan += f", then upgrade {head}"
        elif revision == head:
            plan = "nothing to do"
        else:
            plan = f"upgrade {head}"
        print(f"plan: {plan}")
        if check or plan == "nothing to do":
            return 0

        from alembic import command

        if adopt is not None:
            # Stamp == write the version row. Existing data and tables are not touched.
            command.stamp(config, adopt)
            print(f"stamped {adopt}")
        if stamp_only or adopt == head:
            return 0
        command.upgrade(config, head)
        print(f"now at revision: {_current_revision(engine)}")
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
