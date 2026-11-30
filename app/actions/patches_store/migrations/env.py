"""Alembic environment for the patch store.

Run through `app.actions.patches_store.migrate`, which supplies the database
connection; there is no alembic.ini.

- Migrations are hand-written SQL. There are no SQLAlchemy models, so
  autogenerate is not available.
- Alembic's version table lives in the `gnw_patches` schema, beside the
  tables it describes.
- Each migration runs in its own transaction, so one that fails part-way
  leaves nothing behind.
- A session advisory lock makes a second, simultaneous run wait for the
  first and then find nothing left to do. The lock belongs to the server
  connection, so the runner needs a direct connection to PostgreSQL (or the
  Cloud SQL Auth Proxy). Behind a pooler in transaction mode the lock would
  not hold.
- Once it has that lock, a migration waits only a short time for any other
  lock. An `ALTER TABLE` queued behind an open transaction would otherwise
  hold up every query on that table for as long as it waited; failing lets
  the job be retried.
"""
from alembic import context
from sqlalchemy import text

from app import settings
from app.actions.patches_store.migrate import LOCK_KEY

SCHEMA = "gnw_patches"

if context.is_offline_mode():
    raise RuntimeError("Patch store migrations run against a live database only.")

connection = context.config.attributes["connection"]
connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": LOCK_KEY})
connection.execute(
    text("SELECT set_config('lock_timeout', :limit, false)"),
    {"limit": f"{int(settings.GNW_PATCHES_DB_MIGRATION_LOCK_TIMEOUT)}s"},
)
# Not CREATE SCHEMA IF NOT EXISTS: that needs CREATE on the database even
# when the schema is already there, so it would fail for a role that was
# handed a ready-made schema.
exists = connection.execute(
    text("SELECT 1 FROM pg_namespace WHERE nspname = :name"), {"name": SCHEMA}
).scalar()
if not exists:
    connection.execute(text(f"CREATE SCHEMA {SCHEMA}"))
connection.commit()

context.configure(
    connection=connection,
    target_metadata=None,
    version_table_schema=SCHEMA,
    transaction_per_migration=True,
)
with context.begin_transaction():
    context.run_migrations()
