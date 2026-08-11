from __future__ import annotations

from logging.config import fileConfig
import os

from alembic import context
from sqlalchemy import engine_from_config, pool

from backend.catti_api.models import Base


config = context.config
if config.config_file_name:
    fileConfig(config.config_file_name)
database_url = os.getenv("DATABASE_URL")
if database_url:
    # SQLAlchemy's bare PostgreSQL URL defaults to psycopg2, while the service installs psycopg v3.
    if database_url.startswith("postgresql://"):
        database_url = "postgresql+psycopg://" + database_url.removeprefix(
            "postgresql://"
        )
    elif database_url.startswith("postgres://"):
        database_url = "postgresql+psycopg://" + database_url.removeprefix(
            "postgres://"
        )
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
target_metadata = Base.metadata
POSTGRES_MIGRATION_ADVISORY_LOCK_ID = 0x43415454495F494E


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    # The session advisory lock starts PostgreSQL's implicit transaction. Keep
    # the full migration lifecycle inside an engine-managed transaction so the
    # Alembic version row and DDL are committed before the connection closes.
    with connectable.begin() as connection:
        is_postgresql = connection.dialect.name == "postgresql"
        if is_postgresql:
            connection.exec_driver_sql(
                "SELECT pg_advisory_lock(%s)",
                (POSTGRES_MIGRATION_ADVISORY_LOCK_ID,),
            )
        try:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=True,
            )
            with context.begin_transaction():
                context.run_migrations()
        finally:
            if is_postgresql:
                connection.exec_driver_sql(
                    "SELECT pg_advisory_unlock(%s)",
                    (POSTGRES_MIGRATION_ADVISORY_LOCK_ID,),
                )


run_migrations_offline() if context.is_offline_mode() else run_migrations_online()
