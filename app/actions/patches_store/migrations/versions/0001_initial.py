"""Initial patch store schema.

Revision ID: 0001
Revises:
"""
from app.actions.patches_store.db import schema_sql
from app.actions.patches_store.migrate import run_sql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql(schema_sql("0001_initial.sql"))


def downgrade() -> None:
    raise NotImplementedError("Patch store migrations are forward-only.")
