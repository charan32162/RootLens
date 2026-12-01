"""Alembic environment.

The URL comes from ROOTLENS_DATABASE_URL only: no credentials live in alembic.ini.

    alembic upgrade head                                  # fresh database
    python scripts/migrate.py                             # adopt an existing dev database, then upgrade

`scripts/migrate.py` stamps `0001_baseline` on a database whose tables were created by
`Base.metadata.create_all` (ROOTLENS_CREATE_SCHEMA=1) instead of re-creating them.
"""
import os

from alembic import context
from sqlalchemy import create_engine, pool

from rootlens.integrations.sqlalchemy_models import Base, UTCDateTime

config = context.config
url = os.environ.get("ROOTLENS_DATABASE_URL")
if not url:
    raise RuntimeError("ROOTLENS_DATABASE_URL must be set to run migrations")
target_metadata = Base.metadata


def render_item(type_, obj, autogen_context):
    """Keep custom types out of the revision files.

    `UTCDateTime` is a TypeDecorator over `DateTime(timezone=True)`; autogenerate would otherwise
    emit its fully qualified Python name and every revision would need to import application code.
    """
    if type_ == "type" and isinstance(obj, UTCDateTime):
        autogen_context.imports.add("import sqlalchemy as sa")
        return "sa.DateTime(timezone=True)"
    return False


def run_migrations_offline() -> None:
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        render_item=render_item,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # NullPool: a migration run is short-lived and must not keep a connection open afterwards.
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=False,
            render_item=render_item,
            version_table="alembic_version",
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
